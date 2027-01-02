import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from time import monotonic, sleep

import pytest

CHURN = Path(__file__).resolve().parents[1] / "scripts/container-churn.py"
MARKED = "label=launchplane-container-churn"


def docker(*arguments: str) -> str:
    return subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True, timeout=60).stdout.strip()  # noqa: S603, S607


def left() -> str:
    return docker("ps", "--all", "--quiet", "--filter", MARKED) + docker("network", "ls", "--quiet", "--filter", MARKED)


@pytest.fixture
def server() -> str:
    address = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    assert address.startswith("unix://"), "These tests only use the Docker on this computer."
    docker("pull", "--quiet", "busybox:1.37")
    return address


@pytest.fixture
def someone_elses() -> Generator[str]:
    container = docker("create", "--label", "launchplane-other", "busybox:1.37")
    yield container
    docker("rm", container)


def stop(server: str) -> None:
    subprocess.run([sys.executable, CHURN, "stop", server], check=True, timeout=60)  # noqa: S603


@pytest.fixture
def running(server: str, tmp_path: Path) -> Generator[subprocess.Popen[bytes]]:
    lines = tmp_path / "lines"
    with subprocess.Popen([sys.executable, CHURN, "start", server, lines, "--minutes", "1"]) as run:  # noqa: S603
        try:
            deadline = monotonic() + 30
            while not (lines.exists() and "remove container" in lines.read_text()):
                assert run.poll() is None, "The run ended before it ran a container."
                assert monotonic() < deadline, "The run never ran a container."
                sleep(0.02)
            yield run
        finally:
            run.kill()
            stop(server)


def test_stop_clears_a_killed_run_and_nothing_else(server: str, someone_elses: str, running: subprocess.Popen[bytes]) -> None:
    running.kill()
    running.wait()
    assert left()
    stop(server)
    assert not left()
    assert docker("ps", "--all", "--quiet", "--no-trunc", "--filter", f"id={someone_elses}") == someone_elses


def test_stop_ends_a_run_that_is_still_going(server: str, running: subprocess.Popen[bytes]) -> None:
    stop(server)
    assert running.wait(timeout=30) == 0
    assert not left()


def test_a_new_run_ends_the_one_before_and_keeps_its_own(server: str, running: subprocess.Popen[bytes], tmp_path: Path) -> None:
    seconds = 6
    began = monotonic()
    again = [sys.executable, CHURN, "start", server, tmp_path / "second", "--minutes", str(seconds / 60)]
    subprocess.run(again, check=True, timeout=60)  # noqa: S603
    assert monotonic() - began > seconds, "The new run ended before its time."
    assert running.wait(timeout=30) == 0
    assert not left()
