import argparse
import os
import shlex
import signal
import subprocess
from collections.abc import Generator
from contextlib import contextmanager, suppress

LOCK = "/run/lock/lp-throwaway-beds.lock"


@contextmanager
def book_beds(ssh: str, host: str) -> Generator[subprocess.Popen[str]]:
    command = shlex.join(["flock", "-n", LOCK, "sh", "-c", "printf 'booked\\n'; cat >/dev/null"])
    with subprocess.Popen(  # noqa: S603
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
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as lock:
        assert lock.stdin is not None and lock.stdout is not None
        try:
            if lock.stdout.readline().strip() != "booked":
                raise RuntimeError(f"Could not book the throwaway beds on {host}. Check the host connection and active booking.")
            yield lock
        finally:
            lock.stdin.close()
            try:
                lock.wait(timeout=15)
            except subprocess.TimeoutExpired:
                lock.kill()


def run_booked(host: str, command: list[str]) -> int:
    with book_beds("ssh", host) as lock:
        assert lock.stdin is not None
        with subprocess.Popen(command, start_new_session=True, pass_fds=(lock.stdin.fileno(),)) as run:  # noqa: S603
            try:
                while lock.poll() is None:
                    try:
                        return run.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        continue
                raise RuntimeError(f"Lost the throwaway bed booking on {host}.")
            finally:
                if run.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(run.pid, signal.SIGKILL)


def main() -> int:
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
