import os
import stat
import time
from pathlib import Path
from unittest.mock import patch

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
