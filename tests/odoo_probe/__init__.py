import logging
import os
import sys
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import partial, wraps
from importlib import import_module
from time import monotonic
from typing import Any, override

from githubkit import GitHub

from launchplane import git_host, worker
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.host_logins import HostLogins
from launchplane.instance import BACK_SOON, DataSet
from launchplane.overlay_copy import FolderRead
from launchplane.record import Asked
from launchplane.steps import Action, EditRoute

from .holds import HOLDS, Holds, consume, pause

lifecycle = Holds(HOLDS / "lifecycle")
steps_trace = Holds(HOLDS)
_logger = logging.getLogger(__name__)
admitting = ContextVar("admitting", default="")
working = ContextVar("working", default="")
delayed = ContextVar("delayed", default=False)
# The worker is its container's first process, and Linux ignores a kill that process sends itself.
CRASHED = 137


# A look reads storage in a thread of its own, and a hold must still know which lane that thread works for.
class LaneThreads(ThreadPoolExecutor):
    @override
    def submit[**P, T](self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Future[T]:
        return super().submit(copy_context().run, partial(fn, *args, **kwargs))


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
        return run(host, container, lifecycle.stop_before_rename(command))

    return deliver


def record_switch_port(response_socket: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(response_socket)
    def connected(client: Any, response: Any) -> Any:  # noqa: ANN401
        stream = response_socket(client, response)
        if delayed.get():
            port = HOLDS / "delay-switch.port"
            port.write_text(str(stream.getsockname()[1]))
            port.replace(HOLDS / "delay-switch.reached")
        return stream

    return connected


def hold_step(take: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(take)
    def held(lanes: Any, action: Action, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        address = working.get()
        step = type(action).__name__
        if address:
            pause(f"before-{step}", address)
        tracing = address and steps_trace.matches("trace-steps", address)
        started = monotonic()
        if tracing:
            _logger.info("%s starts %s", address, step)
        try:
            result = take(lanes, action, *args, **kwargs)
        finally:
            if tracing:
                _logger.info("%s left %s after %.2fs", address, step, monotonic() - started)
        if address:
            point = "after-resume" if isinstance(action, EditRoute) and action.to and action.to != BACK_SOON else f"after-{step}"
            pause(point, address)
        return result

    return held


def lose_inventory(
    inventory: Callable[[ContainerHost, DataSet, dict[str, dict[str, str] | None], FolderRead], DataSet],
) -> Callable[[ContainerHost, DataSet, dict[str, dict[str, str] | None], FolderRead], DataSet]:
    @wraps(inventory)
    def read(host: ContainerHost, data: DataSet, options: dict[str, dict[str, str] | None], observed: FolderRead) -> DataSet:
        target = f"{working.get()}/{data.data_set}"
        if consume("lose-inventory", target):
            observed = FolderRead("", None, "", error="The bed lost the storage inventory reply.")
        else:
            pause("reread-inventory", target)
        return inventory(host, data, options, observed)

    return read


def refuse_login_read(read: Callable[[HostLogins, str], list[str]]) -> Callable[[HostLogins, str], list[str]]:
    @wraps(read)
    def checked(logins: HostLogins, database: str) -> list[str]:
        try:
            selected = (HOLDS / "lifecycle" / "fail.logins.read_logins").read_text()
        except FileNotFoundError:
            selected = None
        if database == selected:
            raise ContainerHostError("The bed refused the login read.")
        return read(logins, database)

    return checked


def use_recorded_publisher(reader: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(reader)
    def open_reader(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            url = (HOLDS / "publisher" / "url").read_text()
        except FileNotFoundError:
            return reader(*args, **kwargs)
        return GitHub(base_url=url, timeout=20, http_cache=False, auto_retry=False)

    return open_reader


def crash_on_request(carry: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(carry)
    def carried(lanes: Any, request: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if (HOLDS / f"crash-on-{request.id}").exists():
            os._exit(CRASHED)
        return carry(lanes, request, *args, **kwargs)

    return carried


def install() -> None:
    running_worker = "lane_worker" in sys.argv and "--host-operations" not in sys.argv
    git_host.reader = use_recorded_publisher(git_host.reader)
    git_host.public_reader = use_recorded_publisher(git_host.public_reader)
    HostLogins.read_logins = refuse_login_read(HostLogins.read_logins)  # pyright: ignore[reportAttributeAccessIssue]
    store = import_module("odoo.addons.launchplane.store").RequestStore
    proxy = import_module("launchplane.proxy").TraefikProxy
    store.admit = track_lane(store.admit, admitting)
    store.transaction = hold_transaction(store.transaction)
    proxy.switch = hold_switch(proxy.switch)
    container_host = import_module("launchplane.container_host")
    container_host.ThreadPoolExecutor = LaneThreads  # pyright: ignore[reportAttributeAccessIssue]
    host = container_host.ContainerHost
    host.run_in = delay_delivery(host.run_in)
    api = import_module("docker").APIClient
    api._get_raw_response_socket = record_switch_port(api._get_raw_response_socket)
    host.read_folder_data = lose_inventory(host.read_folder_data)
    worker.carried_out = track_lane(crash_on_request(worker.carried_out), working)
    lanes = import_module("launchplane.act").Lanes
    lanes.take = hold_step(lanes.take)
    if os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
        from . import bed_notices, bed_proxmox
        from .host_holds import HeldHost

        host.connect = HeldHost.connect
        bed_proxmox.install()
        bed_notices.install()

    watch_method(lanes, "abandon", "lanes.abandon")
    watch_method(store, "cancel", "record.cancel")
    if running_worker:
        container = import_module("docker.models.containers").Container
        container.remove = lifecycle.around("container.remove", container.remove)
        logins = import_module("launchplane.host_logins").HostLogins
        for owner, prefix, methods in (
            (store, "record", "turn take_up end about_to checked_replica"),
            (lanes, "lanes", "end_maintenance"),
            (proxy, "proxy", "switch read_folder check_instance edit request_instance await_route why_web_address_fails"),
            (logins, "logins", "make"),
            (
                host,
                "host",
                "create start_instance start_background_service await_background_service retire_instance "
                "stop_part stop_parts stop_database "
                "create_data_set_network create_data_set_volume create_database delete_data_set restore_data_set scrub_odoo_files "
                "remove_unheld_logins run_in run_once start_database retire_container read read_for_move read_once",
            ),
        ):
            for name in methods.split():
                watch_method(owner, name, f"{prefix}.{name}")


def watch_method(owner: type, name: str, point: str) -> None:
    method = getattr(owner, name)

    @wraps(method)
    def held(instance: object, *args: object, **kwargs: object) -> object:
        if point == "lanes.end_maintenance" and lifecycle.consume(f"unknown.{point}", repr(args)):
            raise RuntimeError("The bed lost the production reopen in an unexpected way.")
        return lifecycle.around(point, partial(method, instance))(*args, **kwargs)

    setattr(owner, name, held)
