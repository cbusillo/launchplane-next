import json
import shlex
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from launchplane.proxy import LOADED_ROUTES_URL, PROXY_NAME, LoadedRoutes, lane_routes_by_web_address
from tests.bed import (
    ask,
    kill_launchplane,
    move_lane,
    needs_test_bed,
    on_scratch,
    on_scratch_with_bytes,
    read_running,
    register_bed_website,
    request_ended,
    retire,
    scratch_connection,
    wait_for,
)
from tests.pretend_product.held_response import HOLD_SOCKET, READY

pytestmark = needs_test_bed

PRODUCT = "test-bed-site"
LANE = "retiring"
NAME = f"{LANE}.{PRODUCT}.test"
BUILD = "launchplane-test-held-response:1"
SERVER = Path(__file__).parent / "pretend_product" / "held_response.py"


@dataclass(frozen=True)
class LaneSeen:
    routed: bool
    copies: int


@dataclass
class HeldRequest:
    status: int | None = None
    body: dict[str, Any] = field(default_factory=dict[str, Any])
    failure: str | None = None

    def send(self) -> None:
        connection = scratch_connection(timeout=120)
        try:
            connection.request("GET", "/held", headers={"Host": NAME})
            response = connection.getresponse()
            self.status, self.body = response.status, json.loads(response.read())
        except (OSError, ValueError) as error:
            self.failure = repr(error)
        finally:
            connection.close()


@contextmanager
def request_in_flight() -> Generator[HeldRequest]:
    [container] = on_scratch(
        f"docker ps -q --filter label=launchplane.product={PRODUCT} --filter label=launchplane.lane={LANE}"
    ).split()
    request = HeldRequest()
    thread = threading.Thread(target=request.send)
    thread.start()
    try:
        wait_for(lambda: bool(on_scratch(f"docker exec {container} test -f {READY} && echo ready || true").strip()), 30)
        yield request
    finally:
        try:
            release = f"import socket; s = socket.socket(socket.AF_UNIX); s.connect({str(HOLD_SOCKET)!r}); s.close()"
            on_scratch(shlex.join(["docker", "exec", container, "python", "-c", release]))
        finally:
            thread.join()


def lane_seen(running: dict[str, Any]) -> LaneSeen:
    routed = any(entry["web_address"] == NAME and entry["sends_to_container"] for entry in running["web_addresses"])
    copies = sum(1 for copy in running["instances"] if (copy["product"], copy["lane"]) == (PRODUCT, LANE))
    return LaneSeen(routed=routed, copies=copies)


def other_lanes(running: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    names = [entry for entry in running["web_addresses"] if entry["web_address"] != NAME]
    copies = [copy for copy in running["instances"] if (copy["product"], copy["lane"]) != (PRODUCT, LANE)]
    return names, copies


def name_is_gone_and_copy_remains() -> bool:
    routes = on_scratch(f"docker exec {PROXY_NAME} wget -qO- {LOADED_ROUTES_URL}")
    if NAME in lane_routes_by_web_address(LoadedRoutes.model_validate_json(routes)):
        return False
    copies = on_scratch(f"docker ps -aq --filter label=launchplane.product={PRODUCT} --filter label=launchplane.lane={LANE}")
    return len(copies.splitlines()) == 1


def ask_to_retire() -> int:
    status, asked = ask(f"/lanes/{PRODUCT}/{LANE}/retire", {})
    assert status == 202, asked
    return asked["id"]


@pytest.fixture(scope="module", autouse=True)
def website() -> None:
    register_bed_website(PRODUCT)
    source = SERVER.read_bytes()
    on_scratch_with_bytes(
        f"docker build --quiet --tag {BUILD} -",
        b"FROM python:3.15-slim\nCOPY <<'PY' /serve.py\n" + source + b'PY\nCMD ["python", "/serve.py"]\n',
    )


@pytest.fixture
def lane_serving_slow_build() -> Iterator[None]:
    status, body = move_lane(PRODUCT, LANE, BUILD)
    assert status == 200, body
    yield
    status, body = retire(PRODUCT, LANE)
    assert status == 200, body


@pytest.mark.usefixtures("lane_serving_slow_build")
def test_retiring_takes_the_name_away_first_then_the_copies_and_no_other_lane_changes() -> None:
    before = other_lanes(read_running())
    with request_in_flight() as held:
        request = ask_to_retire()
        wait_for(name_is_gone_and_copy_remains, seconds=30)
        assert held.status is None and held.failure is None
    assert (held.status, held.failure) == (200, None)
    assert request_ended(request)["stands"] == "done"
    assert lane_seen(read_running()) == LaneSeen(routed=False, copies=0)
    assert other_lanes(read_running()) == before


@pytest.mark.usefixtures("lane_serving_slow_build")
def test_a_request_in_flight_when_the_lane_is_retired_gets_its_answer() -> None:
    with request_in_flight() as held:
        request = ask_to_retire()
        wait_for(name_is_gone_and_copy_remains, seconds=30)
    ended = request_ended(request)
    assert (ended["stands"], ended["answer"]["outcome"]) == ("done", "retired"), ended
    assert (held.failure, held.status) == (None, 200)
    assert held.body["headers"]["Host"] == NAME


@pytest.mark.usefixtures("lane_serving_slow_build")
def test_retiring_a_retired_lane_changes_nothing_and_says_so() -> None:
    retire(PRODUCT, LANE)
    status, body = retire(PRODUCT, LANE)
    assert (status, body["outcome"], body["route_removed_to_container"], body["retired_containers"]) == (200, "unchanged", None, [])


@pytest.mark.usefixtures("lane_serving_slow_build")
def test_a_retire_interrupted_after_removing_the_route_finishes_and_preserves_the_held_response() -> None:
    with request_in_flight() as held:
        request = ask_to_retire()
        wait_for(name_is_gone_and_copy_remains, seconds=30)
        kill_launchplane()
    ended = request_ended(request)
    assert (ended["stands"], ended["answer"]["outcome"]) == ("done", "retired"), ended
    assert [attempt["ended"] for attempt in ended["attempts"]] == ["interrupted", "done"]
    assert (held.failure, held.status, held.body["headers"]["Host"]) == (None, 200, NAME)
    assert lane_seen(read_running()) == LaneSeen(routed=False, copies=0)
    assert retire(PRODUCT, LANE)[1]["outcome"] == "unchanged"


@pytest.mark.usefixtures("lane_serving_slow_build")
def test_retire_requests_for_different_data_sets_keep_their_own_inputs_and_replay_keys() -> None:
    path = f"/lanes/{PRODUCT}/{LANE}/retire"
    key = {"Idempotency-Key": uuid4().hex}
    first, second = {"delete_data_set": "absent-pair"}, {"delete_data_set": "different-pair"}
    with request_in_flight():
        status, draining = ask(path, first, headers=key)
        assert status == 202, draining
        wait_for(name_is_gone_and_copy_remains, seconds=30)
        assert ask(path, second, headers=key)[0] == 409
        status, waiting = ask(path, second)
        assert status == 202 and waiting["id"] != draining["id"], waiting
    for request, named in ((draining, first), (waiting, second)):
        ended = request_ended(request["id"])
        assert (ended["delete_data_set"], ended["stands"], ended["release_verdict"]) == (named["delete_data_set"], "failed", None)
    assert ask(path, first, headers=key)[1]["id"] == draining["id"]
