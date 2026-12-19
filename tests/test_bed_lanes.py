import os
import sys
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
    kill_launchplane,
    launchplane_held,
    let_go,
    move_lane,
    needs_test_bed,
    odoo_pid,
    read_running,
    register_bed_website,
    request_ended,
    request_loop,
    server_answering,
    wait_for,
    wait_until_stopped_at,
)
from tests.test_bed_gate import ScratchHost
from tests.test_bed_odoo_executor import armed, reached
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

REQUIRES_WORKER_PROBE = pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="requires the Odoo worker probe")
PRODUCT = "executor-proof"
LANES = ("matrix-left", "matrix-right")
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
        assert move_lane(PRODUCT, lane, BUILD_A)[0] == 200


def builds_of(lane: str) -> list[str]:
    return [each["build"] for each in read_running()["instances"] if (each["product"], each["lane"]) == (PRODUCT, lane)]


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
@pytest.mark.parametrize(
    "point",
    [
        None,
        pytest.param("before-switch", marks=REQUIRES_WORKER_PROBE),
        pytest.param("after-switch-reply", marks=REQUIRES_WORKER_PROBE),
    ],
)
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
@pytest.mark.parametrize("point", [None, pytest.param("before-switch", marks=REQUIRES_WORKER_PROBE)])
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


@pytest.mark.usefixtures("lanes_on_a")
@REQUIRES_WORKER_PROBE
def test_killing_the_worker_during_cancel_cleanup_preserves_the_serving_web_role() -> None:
    web = odoo_pid("odoo")
    with launchplane_held():
        with at_switch("before-switch") as request:
            hold("before.host.retire_instance")
            assert cancel_at_gate(request) == Verdict.ABANDONED
        wait_until_stopped_at("before.host.retire_instance")
        kill_launchplane()
        let_go()
    ended = request_ended(request["id"])
    assert ended["stands"] == "cancelled" and ended["release_verdict"] == "abandoned"
    assert [attempt["ended"] for attempt in ended["attempts"]] == ["interrupted", "cancelled"]
    assert builds_of(LANE) == [BUILD_A] and odoo_pid("odoo") == web
