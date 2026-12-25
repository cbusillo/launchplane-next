import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event
from uuid import uuid4

HOST_SHELL = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=8",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=2",
    "--",
)


class JobLost(RuntimeError):
    pass


def host_program(*arguments: str) -> list[str]:
    return ["python3", "-u", "-c", Path(__file__).with_name("bed_host.py").read_text(), *arguments]


@contextmanager
def host_job(host: str) -> Generator[subprocess.Popen[str]]:
    with subprocess.Popen(  # noqa: S603
        [*HOST_SHELL, host, shlex.join(host_program("serve", str(uuid4())))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as connection:
        assert connection.stdin is not None and connection.stdout is not None
        try:
            if connection.stdout.readline().strip() != "ready":
                raise RuntimeError(f"Could not start a test server job on {host}. Check the host connection.")
            yield connection
        finally:
            connection.stdin.close()
            try:
                connection.wait(timeout=180)
            except subprocess.TimeoutExpired:
                connection.kill()
    if connection.returncode != 0:
        raise RuntimeError("The test server job did not finish cleanly on the host.")


def run_during_job(
    connection: subprocess.Popen[str],
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    output: int | None = None,
    timeout: float | None = None,
    cancelled: Event | None = None,
) -> int:
    assert connection.stdin is not None
    if connection.poll() is not None:
        raise JobLost("Lost the test server job on the host before running the command.")
    descriptor = connection.stdin.fileno()
    deadline = time.monotonic() + timeout if timeout is not None else None
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "tests.bed_job", str(descriptor), *command],
        env=env,
        stdout=output,
        stderr=subprocess.STDOUT if output is not None else None,
        start_new_session=True,
        pass_fds=(descriptor,),
    ) as run:
        try:
            while connection.poll() is None:
                if cancelled is not None and cancelled.is_set():
                    raise JobLost("The bed run stopped while this command was running.")
                try:
                    result = run.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise
                    continue
                if connection.poll() is None:
                    return result
            raise JobLost("Lost the test server job on the host.")
        finally:
            if run.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(run.pid, signal.SIGKILL)


def keep_job_alive_during(command: list[str], descriptor: int) -> int:
    if os.getpgrp() != os.getpid():
        raise RuntimeError("The bed command must run in its own process group.")
    with subprocess.Popen(command) as run:  # noqa: S603
        while True:
            try:
                os.write(descriptor, b"ping\n")
            except BrokenPipeError:
                os.killpg(os.getpgrp(), signal.SIGKILL)
                raise
            try:
                return run.wait(timeout=5)
            except subprocess.TimeoutExpired:
                continue


if __name__ == "__main__":
    raise SystemExit(keep_job_alive_during(sys.argv[2:], int(sys.argv[1])))
