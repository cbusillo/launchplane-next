import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Any

from launchplane.record import Asked

HOLDS = Path("/run/launchplane-proof")
admitting = ContextVar("admitting", default="")
delayed = ContextVar("delayed", default=False)


def consume(point: str, target: str) -> bool:
    armed = HOLDS / point
    reached = armed.with_suffix(".reached")
    try:
        if armed.read_text() != target:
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


def track_admission(admit: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(admit)
    def tracked(store: Any, asked: Asked, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        with admitting.set(f"{asked.lane}.{asked.product}.test"):
            return admit(store, asked, *args, **kwargs)

    return tracked


def hold_transaction(transaction: Callable[..., Any]) -> Callable[..., Any]:
    @contextmanager
    def held(store: Any) -> Generator[Any]:  # noqa: ANN401
        target = admitting.get()
        with transaction(store) as env:
            yield env
            if target:
                pause("before-commit", target)
        if target:
            pause("after-commit", target)
            if pause("retry", target):
                request = import_module("odoo.http").request
                request.env.cr.execute("DO $$ BEGIN RAISE serialization_failure; END $$")

    return held


def hold_switch(switch: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(switch)
    def held(proxy: Any, web_address: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        pause("before-switch", web_address)
        with delayed.set(consume("delay-switch", web_address)):
            answer = switch(proxy, web_address, *args, **kwargs)
        pause("after-switch", web_address)
        return answer

    return held


def delay_delivery(run: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(run)
    def deliver(host: Any, container: str, command: list[str]) -> Any:  # noqa: ANN401
        if delayed.get() and command[0] == "flock":
            hold = (
                "touch /tmp/launchplane-proof-arrived; "
                "while test -f /tmp/launchplane-proof-delay; do sleep 0.05; done; "
                '"$@"; status=$?; touch /tmp/launchplane-proof-returned; exit "$status"'
            )
            command = ["sh", "-c", hold, "proof", *command]
        return run(host, container, command)

    return deliver


def install() -> None:
    store = import_module("odoo.addons.launchplane.store").RequestStore
    proxy = import_module("launchplane.proxy").TraefikProxy
    store.admit = track_admission(store.admit)
    store.transaction = hold_transaction(store.transaction)
    proxy.switch = hold_switch(proxy.switch)
    host = import_module("launchplane.container_host").ContainerHost
    host.run_in = delay_delivery(host.run_in)
