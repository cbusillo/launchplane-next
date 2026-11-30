import os
import sys
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from functools import partial

import pytest

from tests.bed import (
    ask,
    hold,
    kill_held_launchplane,
    kill_launchplane,
    launchplane_held,
    let_go,
    move_lane,
    needs_test_bed,
    read_running,
    register_bed_website,
    request_ended,
    request_loop,
    retire,
    server_answering,
    wait_for,
    wait_until_stopped_at,
)
from tests.test_bed_odoo_executor import armed, reached

pytestmark = needs_test_bed

ODOO_BED = bool(os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"))
PRODUCT = "executor-proof" if ODOO_BED else "test-bed-site"
LANES = ("matrix-left", "matrix-right") if ODOO_BED else ("side-one", "side-two")
LANE = LANES[0]
BUILD_A = "nginx:1.30.6-alpine"
BUILD_B = "nginx:1.31.8-alpine"
ANSWER_A = "nginx/1.30.6"


@pytest.fixture(scope="module", autouse=True)
def website() -> None:
    register_bed_website(PRODUCT)


@pytest.fixture
def lanes_on_a() -> Iterator[None]:
    for lane in LANES:
        assert move_lane(PRODUCT, lane, BUILD_A)[0] == 200
    yield
    for lane in LANES:
        if ODOO_BED:
            assert move_lane(PRODUCT, lane, BUILD_A)[0] == 200
        else:
            assert retire(PRODUCT, lane)[0] == 200


def builds_of(lane: str) -> list[str]:
    return [each["build"] for each in read_running()["instances"] if (each["product"], each["lane"]) == (PRODUCT, lane)]


def lanes_being_moved() -> set[str]:
    return {each["lane"] for each in read_running()["lanes"] if each["product"] == PRODUCT and each["work"] == "moving"}


def both_lanes_are_being_moved() -> bool:
    return lanes_being_moved() == set(LANES)


def build_b_is_being_checked() -> bool:
    return BUILD_B in builds_of(LANE)


def asked_to_move(lane: str, build: str) -> int:
    status, request = ask(f"/lanes/{PRODUCT}/{lane}/move", {"build": build})
    assert status == 202, request
    return request["id"]


@contextmanager
def before_switch() -> Generator[int]:
    if ODOO_BED:
        if not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"):
            pytest.skip("needs the Odoo executor probe to hold the candidate before its route rename")
        with armed("before-switch", LANE):
            request = asked_to_move(LANE, BUILD_B)
            reached("before-switch")
            yield request
    else:
        request = asked_to_move(LANE, BUILD_B)
        wait_for(build_b_is_being_checked, seconds=30)
        yield request


@pytest.mark.usefixtures("lanes_on_a")
def test_two_lanes_asked_at_once_are_at_work_at_the_same_time_and_both_switch() -> None:
    began = time.monotonic()
    asked = [asked_to_move(lane, BUILD_B) for lane in LANES]
    wait_for(both_lanes_are_being_moved, seconds=10)
    ended = [request_ended(each) for each in asked]
    took = time.monotonic() - began
    assert [(each["stands"], each["answer"]["outcome"]) for each in ended] == [("done", "switched")] * 2, ended
    assert [builds_of(lane) for lane in LANES] == [[BUILD_B], [BUILD_B]]
    sys.stdout.write(f"Two lanes moved at once took {took:.1f} s.\n")


@pytest.mark.usefixtures("lanes_on_a")
def test_a_move_cancelled_by_hand_before_the_switch_leaves_the_lane_as_it_was() -> None:
    with request_loop(partial(server_answering, f"{LANE}.{PRODUCT}.test")) as loop:
        with before_switch() as request:
            status, marked = ask(f"/requests/{request}/cancel", {})
            assert status in (200, 202) and marked["id"] == request
        cancelled = request_ended(request)
    assert (cancelled["stands"], [each.split()[0] for each in cancelled["answer"]["put_back"]]) == (
        "cancelled",
        ["stop", "remove"],
    ), cancelled
    assert (loop.failures, loop.answers_in_order(), builds_of(LANE)) == ([], [ANSWER_A], [BUILD_A])
    judged = next(each for each in read_running()["lanes"] if (each["product"], each["lane"]) == (PRODUCT, LANE))
    assert (judged["condition"], ask(f"/requests/{request}/cancel", {})[0]) == ("good", 200), judged


def cancel_working_and_kill(request: int, kill: Callable[[], None]) -> None:
    status, marked = ask(f"/requests/{request}/cancel", {})
    assert status == 202, marked
    assert (marked["id"], marked["stands"]) == (request, "working"), marked
    kill()


def check_recovered_cancellation(request: int) -> None:
    ended = request_ended(request)
    assert (ended["stands"], [attempt["ended"] for attempt in ended["attempts"]]) == ("cancelled", ["interrupted", "cancelled"]), (
        ended
    )


@pytest.mark.usefixtures("lanes_on_a")
def test_a_request_being_cancelled_when_launchplane_is_killed_is_still_cancelled_and_put_back_after_the_restart() -> None:
    if ODOO_BED:
        with before_switch() as request:
            cancel_working_and_kill(request, kill_launchplane)
        check_recovered_cancellation(request)
    else:
        with launchplane_held():
            point = "after.proxy.request_instance"
            hold(f"{point}?only={PRODUCT}-{LANE}-")
            request = asked_to_move(LANE, BUILD_B)
            wait_until_stopped_at(point)
            cancel_working_and_kill(request, kill_held_launchplane)
            let_go(point)
            check_recovered_cancellation(request)
    assert builds_of(LANE) == [BUILD_A]
