import fcntl
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from odoo.tools import config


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
