import fcntl
import json
import os
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

from odoo.tools import config

CRASH_LIMIT = 10
CRASH_WINDOW_SECONDS = 300


@dataclass(frozen=True)
class Crash:
    at: float
    requests: tuple[int, ...] | None


@dataclass(frozen=True)
class CrashWindow:
    running: bool = False
    stopped: bool = False
    crashes: tuple[Crash, ...] = ()

    def restarting(self, now: float, open_requests: Callable[[], tuple[int, ...] | None]) -> CrashWindow:
        if self.stopped:
            return CrashWindow(running=True)
        recent = tuple(crash for crash in self.crashes if now - CRASH_WINDOW_SECONDS < crash.at <= now)
        if self.running:
            recent += (Crash(now, open_requests()),)
        exhausted = len(recent) >= CRASH_LIMIT
        return CrashWindow(running=not exhausted, stopped=exhausted, crashes=recent)

    def candidates(self) -> set[int]:
        if not self.stopped:
            return set()
        recorded = (set(crash.requests) for crash in self.crashes if crash.requests is not None)
        empty: set[int] = set()
        return next(recorded, empty).intersection(*recorded)

    def request(self) -> int | None:
        suspects = self.candidates()
        return next(iter(suspects)) if len(suspects) == 1 else None


def crash_file() -> Path:
    return presence_file().with_name("launchplane-executor-compose.json")


def read_window(path: Path) -> CrashWindow:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return CrashWindow()
    return CrashWindow(
        data["running"],
        data["stopped"],
        tuple(Crash(item["at"], None if item["requests"] is None else tuple(item["requests"])) for item in data["crashes"]),
    )


def write_window(path: Path, window: CrashWindow) -> None:
    temporary = path.with_suffix(".new")
    with temporary.open("w") as stream:
        json.dump(asdict(window), stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def executor_stop() -> CrashWindow | None:
    window = read_window(crash_file())
    return window if window.stopped else None


@contextmanager
def restart_window(open_requests: Callable[[], tuple[int, ...] | None]) -> Generator[CrashWindow]:
    path = crash_file()
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield CrashWindow(running=True)
            return
        started = read_window(path).restarting(time.time(), open_requests)
        write_window(path, started)
        yield started
        if started.running:
            write_window(path, CrashWindow(crashes=started.crashes))


def presence_file() -> Path:
    # noinspection PyUnnecessaryCast
    return Path(cast(str, config["data_dir"])) / "launchplane-worker.lock"


@contextmanager
def running_executor() -> Generator[None]:
    with presence_file().open("a") as marker:
        fcntl.flock(marker, fcntl.LOCK_SH)
        yield


def executor_running() -> bool:
    try:
        with presence_file().open("rb") as marker:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False
