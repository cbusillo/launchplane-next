import shlex
import socket
import subprocess
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager

import pytest

from launchplane.running import RunningAnswer
from tests.bed import (
    CONTROL_SHELL,
    SCRATCH_ADDRESS,
    SCRATCH_DOCKER_PORT,
    ask,
    needs_test_bed,
    odoo_pid,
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
    pid = odoo_pid("odoo")
    assert pid > 1
    address = socket.gethostbyname(SCRATCH_ADDRESS)
    table = "launchplane_outage_watch"
    # The kernel removes an owner table when nft closes its socket, including on EOF from a killed watch.
    command = [*CONTROL_SHELL, f"exec nsenter -t {pid} -n timeout 30 stdbuf -oL nft -i -e"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:  # noqa: S603
        assert owner.stdin is not None and owner.stdout is not None
        owner.stdin.write(
            f"create table ip {table} {{ flags owner; chain output {{ type filter hook output priority filter; "
            f"ip daddr {address} tcp dport {SCRATCH_DOCKER_PORT} drop; }}; }}\n"
        )
        owner.stdin.flush()
        assert table in owner.stdout.readline(), "Could not start the watch's connection cut"
        yield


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
