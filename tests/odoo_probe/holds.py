import fcntl
import os
import stat
import time
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any
from unittest.mock import patch

from launchplane.docker_answers import ContainerHostError, ContainerHostRefused

HOLDS = Path(os.getenv("LAUNCHPLANE_PROOF_HOLDS", "/run/launchplane-proof"))


def consume(point: str, target: str) -> bool:
    armed = HOLDS / point
    reached = armed.with_suffix(".reached")
    try:
        with os.fdopen(os.open(armed, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode) or stream.read(len(target) + 1) != target:
                return False
        armed.rename(reached)
    except FileNotFoundError:
        return False
    return True


def pause(point: str, target: str) -> bool:
    if not consume(point, target):
        return False
    reached = (HOLDS / point).with_suffix(".reached")
    deadline = time.monotonic() + 120
    while reached.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"The bed watch did not release {point}.")
        time.sleep(0.03)
    return True


def replace(target: object, attribute: str, value: object) -> None:
    patch.object(target, attribute, value).start()


class Holds:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def matches(self, point: str, arguments: str) -> bool:
        try:
            return (self.folder / point).read_text() in arguments
        except FileNotFoundError:
            return False

    def consume(self, point: str, arguments: str) -> bool:
        if not self.matches(point, arguments):
            return False
        try:
            (self.folder / point).unlink()
        except FileNotFoundError:
            return False
        return True

    def pause(self, point: str, arguments: str) -> None:
        path = self.folder / point
        try:
            with path.open() as hold:
                if hold.read() not in arguments:
                    return
                fcntl.flock(hold, fcntl.LOCK_SH)
                inode = os.fstat(hold.fileno()).st_ino
                while path.stat().st_ino == inode:
                    time.sleep(0.02)
        except FileNotFoundError:
            return

    def around(self, point: str, call: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(call)
        def held(*args: object, **kwargs: object) -> object:
            given = repr((args, kwargs))
            self.pause(f"before.{point}", given)
            if self.matches(f"fail.{point}", given):
                raise ContainerHostError(f"The bed interrupted the connection before {point}.")
            if self.matches(f"refuse.{point}", given):
                raise ContainerHostRefused(f"The bed refused {point}.")
            reply = call(*args, **kwargs)
            if getattr(reply, "succeeded", True) and self.consume(f"lose.{point}", given):
                raise ContainerHostError(f"The bed lost the reply to {point}.")
            self.pause(f"after.{point}", given)
            return reply

        return held

    def stop_before_rename(self, command: list[str]) -> list[str]:
        if not self.consume("interrupt-switch", repr(command)):
            return command
        script = command[4]
        before, rename, after = script.partition('mv "$base.$candidate.next" "$route"')
        assert command[0] == "flock" and rename, "the proof could not locate the switch in the gate"
        return [*command[:4], before + "exit 1" + after, *command[5:]]
