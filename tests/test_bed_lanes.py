import os
import sys
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any

import pytest

from launchplane.gate import Gate
from launchplane.instance import Verdict, web_address_of
from launchplane.proxy import PROXY_NAME, VOLUME_FOLDER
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
from tests.test_bed_gate import ScratchHost
from tests.test_bed_odoo_executor import armed, reached
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

ODOO_BED = bool(os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"))
PROBED = ODOO_BED and bool(os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"))
PRODUCT = "executor-proof" if ODOO_BED else "test-bed-site"
LANES = ("matrix-left", "matrix-right") if ODOO_BED else ("side-one", "side-two")
LANE = LANES[0]
BUILD_A = WEBSITE_A
BUILD_B = WEBSITE_B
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


def asked_to_move(lane: str, build: str) -> dict[str, Any]:
    status, request = ask(f"/lanes/{PRODUCT}/{lane}/move", {"build": build})
    assert status == 202, request
    return request


@contextmanager
def at_switch(point: str | None) -> Generator[dict[str, Any]]:
    if point is None:
        request = asked_to_move(LANE, BUILD_B)
        wait_for(lambda: bool(ask(f"/requests/{request['id']}")[1].get("attempts")), seconds=30)
        yield request
        return
    with armed(point, LANE):
        request = asked_to_move(LANE, BUILD_B)
        reached(point)
        yield request


def cancel_at_gate(request: dict[str, Any]) -> Verdict:
    status, answer = ask(f"/requests/{request['id']}/cancel", {})
    winner = Gate(ScratchHost(), PROXY_NAME, VOLUME_FOLDER).verdict(web_address_of(PRODUCT, LANE), request["generation"]).verdict
    if winner == Verdict.COMMITTED:
        assert status == 409, answer
    else:
        assert winner == Verdict.ABANDONED and status in (200, 202), (winner, status, answer)
        assert answer["id"] == request["id"]
    sys.stdout.write(f"Request {request['id']}: cancel HTTP {status}, scratch gate {winner.value}.\n")
    return winner


@pytest.mark.usefixtures("lanes_on_a")
def test_two_lanes_asked_at_once_are_at_work_at_the_same_time_and_both_switch() -> None:
    began = time.monotonic()
    asked = [asked_to_move(lane, BUILD_B) for lane in LANES]
    wait_for(both_lanes_are_being_moved, seconds=10)
    ended = [request_ended(each["id"]) for each in asked]
    took = time.monotonic() - began
    assert [(each["stands"], each["answer"]["outcome"]) for each in ended] == [("done", "switched")] * 2, ended
    assert [builds_of(lane) for lane in LANES] == [[BUILD_B], [BUILD_B]]
    sys.stdout.write(f"Two lanes moved at once took {took:.1f} s.\n")


@pytest.mark.usefixtures("lanes_on_a")
@pytest.mark.parametrize("point", [None, "before-switch", "after-switch-reply"] if PROBED else [None])
def test_cancel_at_the_switch_agrees_with_the_gate(point: str | None) -> None:
    with request_loop(partial(server_answering, web_address_of(PRODUCT, LANE))) as loop:
        with at_switch(point) as request:
            winner = cancel_at_gate(request)
        ended = request_ended(request["id"])
    if point is not None:
        assert winner == (Verdict.ABANDONED if point == "before-switch" else Verdict.COMMITTED)
    assert ended["release_verdict"] == winner and not loop.failures
    if winner == Verdict.ABANDONED:
        assert ended["stands"] == "cancelled" and builds_of(LANE) == [BUILD_A]
        if point == "before-switch":
            assert [step.split()[0] for step in ended["answer"]["put_back"]] == ["stop", "remove"]
        assert loop.answers_in_order() == [ANSWER_A]
        assert ask(f"/requests/{request['id']}/cancel", {})[0] == 200
    else:
        assert ended["stands"] == "done" and builds_of(LANE) == [BUILD_B]
        assert loop.answers_in_order() == [ANSWER_A, "nginx/1.31.8"]
    judged = next(each for each in read_running()["lanes"] if (each["product"], each["lane"]) == (PRODUCT, LANE))
    assert judged["condition"] == "good", judged


@pytest.mark.usefixtures("lanes_on_a")
@pytest.mark.parametrize("point", [None, "before-switch"] if PROBED else [None])
def test_a_worker_kill_preserves_the_gate_decision_during_cancellation(point: str | None) -> None:
    with at_switch(point) as request:
        winner = cancel_at_gate(request)
        kill_launchplane()
    ended = request_ended(request["id"])
    if point == "before-switch":
        assert winner == Verdict.ABANDONED
        assert [attempt["ended"] for attempt in ended["attempts"]] == ["interrupted", "cancelled"], ended
    stands, build = ("cancelled", BUILD_A) if winner == Verdict.ABANDONED else ("done", BUILD_B)
    assert (ended["stands"], ended["release_verdict"], builds_of(LANE)) == (stands, winner, [build])


@pytest.mark.skipif(ODOO_BED, reason="the Odoo restart uses its before-switch hold")
@pytest.mark.usefixtures("lanes_on_a")
def test_a_prototype_killed_during_cancellation_puts_the_lane_back_after_restart() -> None:
    with launchplane_held():
        point = "after.proxy.request_instance"
        hold(f"{point}?only={PRODUCT}-{LANE}-")
        request = asked_to_move(LANE, BUILD_B)
        wait_until_stopped_at(point)
        status, marked = ask(f"/requests/{request['id']}/cancel", {})
        assert (status, marked["id"], marked["stands"]) == (202, request["id"], "working"), marked
        kill_held_launchplane()
        let_go(point)
        ended = request_ended(request["id"])
    assert (ended["stands"], ended["release_verdict"], builds_of(LANE)) == ("cancelled", Verdict.ABANDONED, [BUILD_A])
    assert [attempt["ended"] for attempt in ended["attempts"]] == ["interrupted", "cancelled"]
