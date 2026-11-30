import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib import import_module
from typing import Any

from launchplane import worker
from launchplane.instance import BACK_SOON
from launchplane.record import Asked
from launchplane.steps import Action, EditRoute

from .holds import consume, pause

admitting = ContextVar("admitting", default="")
working = ContextVar("working", default="")
delayed = ContextVar("delayed", default=False)


def track_lane(admit: Callable[..., Any], scope: ContextVar[str]) -> Callable[..., Any]:
    @wraps(admit)
    def tracked(store: Any, asked: Asked, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        with scope.set(f"{asked.lane}.{asked.product}.test"):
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
        pause("after-switch-reply", web_address)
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


def hold_step(take: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(take)
    def held(lanes: Any, action: Action, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        address = working.get()
        if address:
            pause(f"before-{type(action).__name__}", address)
        result = take(lanes, action, *args, **kwargs)
        if address:
            point = (
                "after-resume"
                if isinstance(action, EditRoute) and action.to and action.to != BACK_SOON
                else f"after-{type(action).__name__}"
            )
            pause(point, address)
        return result

    return held


def install() -> None:
    store = import_module("odoo.addons.launchplane.store").RequestStore
    proxy = import_module("launchplane.proxy").TraefikProxy
    store.admit = track_lane(store.admit, admitting)
    store.transaction = hold_transaction(store.transaction)
    proxy.switch = hold_switch(proxy.switch)
    host = import_module("launchplane.container_host").ContainerHost
    host.run_in = delay_delivery(host.run_in)
    worker.carried_out = track_lane(worker.carried_out, working)
    lanes = import_module("launchplane.act").Lanes
    lanes.take = hold_step(lanes.take)
    if os.getenv("LAUNCHPLANE_CONTROL_BUILD"):
        from . import self_release

        self_release.install()
