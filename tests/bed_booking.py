import argparse
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from threading import Event

LOCK = "/run/lock/lp-throwaway-beds.lock"


class BookingLost(RuntimeError):
    pass


@contextmanager
def book_beds(ssh: str, host: str) -> Generator[subprocess.Popen[str]]:
    command = shlex.join(["flock", "-n", LOCK, "sh", "-c", "printf 'booked\\n'; cat >/dev/null"])
    with hold_beds(
        [
            ssh,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "--",
            host,
            command,
        ],
        f"Could not book the throwaway beds on {host}. Check the host connection and active booking.",
        release=15,
    ) as lock:
        yield lock


@contextmanager
def hold_beds(command: list[str], problem: str, *, release: float) -> Generator[subprocess.Popen[str]]:
    with subprocess.Popen(  # noqa: S603
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as lock:
        assert lock.stdin is not None and lock.stdout is not None
        try:
            if lock.stdout.readline().strip() != "booked":
                raise RuntimeError(problem)
            yield lock
        finally:
            lock.stdin.close()
            try:
                lock.wait(timeout=release)
            except subprocess.TimeoutExpired:
                lock.kill()


def run_while_booked(
    lock: subprocess.Popen[str],
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    output: int | None = None,
    heartbeat: bool = False,
    timeout: float | None = None,
    cancelled: Event | None = None,
) -> int:
    assert lock.stdin is not None
    if lock.poll() is not None:
        raise BookingLost("Lost the throwaway bed booking before running the suite.")
    descriptor = lock.stdin.fileno()
    if heartbeat:
        command = [sys.executable, "-m", "tests.bed_booking", "--heartbeat", str(descriptor), *command]
    deadline = time.monotonic() + timeout if timeout is not None else None
    with subprocess.Popen(  # noqa: S603
        command,
        env=env,
        stdout=output,
        stderr=subprocess.STDOUT if output is not None else None,
        start_new_session=True,
        pass_fds=(descriptor,),
    ) as run:
        try:
            while lock.poll() is None:
                if cancelled is not None and cancelled.is_set():
                    raise BookingLost("The bed run stopped while this command was running.")
                try:
                    result = run.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise
                    continue
                if lock.poll() is None:
                    return result
            raise BookingLost("Lost the throwaway bed booking.")
        finally:
            if run.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(run.pid, signal.SIGKILL)


def run_booked(host: str, command: list[str]) -> int:
    with book_beds("ssh", host) as lock:
        return run_while_booked(lock, command)


def hold_booking_during(command: list[str], descriptor: int) -> int:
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


def main() -> int:
    if sys.argv[1:2] == ["--heartbeat"]:
        return hold_booking_during(sys.argv[3:], int(sys.argv[2]))
    parser = argparse.ArgumentParser(description="Run a local suite while holding the Proxmox throwaway bed lock.")
    parser.add_argument("host", help="Proxmox SSH host")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("Supply the suite command after the Proxmox host.")
    try:
        return run_booked(args.host, args.command)
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
