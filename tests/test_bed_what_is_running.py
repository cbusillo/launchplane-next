import os
import shlex
import socket
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager

import pytest

from launchplane.running import RunningAnswer
from tests.bed import (
    CONTROL_ADDRESS,
    SCRATCH_ADDRESS,
    ask,
    needs_test_bed,
    on_control,
    on_scratch,
    read_running,
    remove_product_copies,
)

PRODUCT = "test-bed-placed"
AWKWARD_BUILD = 'build "1", with a comma'

pytestmark = needs_test_bed


def copies_by_lane() -> dict[str, dict[str, str]]:
    body = read_running()
    RunningAnswer.model_validate(body)
    return {copy["lane"]: copy for copy in body["instances"] if copy["product"] == PRODUCT}


def place_copy(lane: str, build: str) -> None:
    labels = f"--label launchplane.product={PRODUCT} --label launchplane.lane={lane} --label launchplane.build={shlex.quote(build)}"
    on_scratch(f"docker run --detach --name {PRODUCT}-{lane} {labels} busybox:1.37 sleep infinity")


@pytest.fixture
def clean_scratch() -> Iterator[None]:
    remove_product_copies(PRODUCT)
    yield
    remove_product_copies(PRODUCT)


@contextmanager
def control_cut_off_from_scratch() -> Generator[None]:
    if container := os.environ.get("LAUNCHPLANE_CONTROL_CONTAINER"):
        pid = int(on_control(f"docker inspect --format '{{{{.State.Pid}}}}' {shlex.quote(container)}"))
        command, run = f"nsenter -t {pid} -n iptables", on_control
        chain = f"OUTPUT --destination {socket.gethostbyname(SCRATCH_ADDRESS)}"
    else:
        command, run = "iptables", on_scratch
        chain = f"INPUT --source {socket.gethostbyname(CONTROL_ADDRESS)}"
    rule = f"{chain} --protocol tcp --dport 2376 --jump DROP"
    run(f"{command} --insert {rule}")
    try:
        yield
    finally:
        run(f"{command} --delete {rule}")


@pytest.mark.usefixtures("clean_scratch")
def test_the_running_call_follows_the_host_through_stop_start_and_a_second_lane() -> None:
    place_copy("testing", AWKWARD_BUILD)
    testing = copies_by_lane()["testing"]
    assert (testing["build"], testing["state"]) == (AWKWARD_BUILD, "running")

    on_scratch(f"docker stop --time 1 {PRODUCT}-testing")
    assert copies_by_lane()["testing"]["state"] == "stopped"

    on_scratch(f"docker start {PRODUCT}-testing")
    assert copies_by_lane()["testing"]["state"] == "running"

    place_copy("production", "build-2")
    assert {lane: copy["state"] for lane, copy in copies_by_lane().items()} == {"testing": "running", "production": "running"}


def test_an_unreachable_scratch_container_is_an_error_within_seconds_not_an_empty_answer() -> None:
    with control_cut_off_from_scratch():
        started = time.monotonic()
        status, body = ask("/running")
        seconds = time.monotonic() - started
    assert status == 503, body
    assert seconds < 8
    assert "instances" not in body
    assert "timed out" in body["error"]
