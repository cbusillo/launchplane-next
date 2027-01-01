import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from time import monotonic, sleep

import pytest

CHURN = Path(__file__).resolve().parents[1] / "scripts/container-churn.py"
MARKED = "label=launchplane-container-churn"


def docker(*arguments: str) -> str:
    return subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607


def left() -> str:
    return docker("ps", "--all", "--quiet", "--filter", MARKED) + docker("network", "ls", "--quiet", "--filter", MARKED)


@pytest.fixture
def server() -> str:
    return docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")


@pytest.fixture
def someone_elses() -> Generator[str]:
    docker("pull", "--quiet", "busybox:1.37")
    container = docker("create", "--label", "launchplane-other", "busybox:1.37")
    yield container
    docker("rm", container)


@pytest.fixture
def running(server: str, tmp_path: Path) -> Generator[subprocess.Popen[bytes]]:
    lines = tmp_path / "lines"
    with subprocess.Popen([sys.executable, CHURN, "start", server, lines, "--minutes", "1"]) as run:  # noqa: S603
        deadline = monotonic() + 30
        while not (lines.exists() and "start container" in lines.read_text()):
            assert run.poll() is None and monotonic() < deadline, "The run never started a container."
            sleep(0.02)
        yield run
        run.kill()


def stop(server: str) -> None:
    subprocess.run([sys.executable, CHURN, "stop", server], check=True)  # noqa: S603


def test_stop_clears_a_killed_run_and_nothing_else(server: str, someone_elses: str, running: subprocess.Popen[bytes]) -> None:
    running.kill()
    running.wait()
    assert left()
    stop(server)
    assert not left()
    assert docker("ps", "--all", "--quiet", "--no-trunc", "--filter", f"id={someone_elses}") == someone_elses
    assert docker("images", "--quiet", "busybox:1.37")


def test_stop_ends_a_run_that_is_still_going(server: str, running: subprocess.Popen[bytes]) -> None:
    stop(server)
    running.wait(timeout=30)
    assert not left()
