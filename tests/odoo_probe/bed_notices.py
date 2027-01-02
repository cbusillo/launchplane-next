from collections.abc import Callable
from functools import partial
from importlib import import_module
from typing import Any

from .holds import HOLDS

# A test that makes this file reads there what Discord would have received.
NOTICES = HOLDS / "discord-notices"
BED = "bed"


def read_webhook(read: Callable[..., str], *args: Any) -> str:  # noqa: ANN401
    return BED if NOTICES.is_file() else read(*args)


def deliver(post: Callable[..., bool], webhook: str, *args: Any, link: str, message: str = "") -> bool:  # noqa: ANN401
    if webhook != BED:
        return post(webhook, *args, link=link, message=message)
    with NOTICES.open("a") as notices:
        notices.write(f"{message or args[0]} {link}".strip() + "\n")
    return True


def install() -> None:
    for name in ("home", "failed_releases"):
        module: Any = import_module(f"odoo.addons.launchplane.{name}")
        module.read_alert_webhook = partial(read_webhook, module.read_alert_webhook)
        module.post_notice = partial(deliver, module.post_notice)
