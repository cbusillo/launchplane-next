import os
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial, wraps
from importlib import import_module
from socket import socket
from typing import Any

from githubkit import GitHub

from launchplane import git_host, replication, worker
from launchplane.backup import Snapshot
from launchplane.docker_answers import ContainerHostError
from launchplane.host_logins import HostLogins
from launchplane.instance import BACK_SOON
from launchplane.record import Asked
from launchplane.replication import Frames
from launchplane.steps import Action, EditRoute

from .holds import HOLDS, Holds, consume, pause, replace

lifecycle = Holds(HOLDS / "lifecycle")
admitting = ContextVar("admitting", default="")
working = ContextVar("working", default="")
delayed = ContextVar("delayed", default=False)
backup_product = ContextVar("backup_product", default="")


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


SNAPSHOT_HELD = "Waiting immediately before zfs snapshot"
SNAPSHOT_GATE = "/run/launchplane-snapshot-proof"
PAUSE_SNAPSHOT = f"""\
import os, sys, time
def stop_before_snapshot(event, args):
    if event == "subprocess.Popen" and list(args[1][:2]) == ["zfs", "snapshot"]:
        print({SNAPSHOT_HELD!r}, flush=True)
        while not os.path.exists("{SNAPSHOT_GATE}/release"):
            time.sleep(0.05)
sys.addaudithook(stop_before_snapshot)
"""


def hold_snapshot(create: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(create)
    def held(collection: Any, image: object, command: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
        if isinstance(command, list) and command[3:4] == ["clone-data"] and consume("inside-snapshot", working.get()):
            kwargs["labels"] = (kwargs.get("labels") or {}) | {"launchplane.test-snapshot": working.get()}
            kwargs["tmpfs"] = {SNAPSHOT_GATE: "size=4k,mode=0700"}
            command = [*command[:2], PAUSE_SNAPSHOT + command[2], *command[3:]]
        return create(collection, image, command, **kwargs)

    return held


def lose_inventory(inventory: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(inventory)
    def read(storage: Any) -> Any:  # noqa: ANN401
        if consume("lose-inventory", working.get()):
            raise ContainerHostError("The bed lost the storage inventory reply.")
        pause("reread-inventory", working.get())
        return inventory(storage)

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
    def open_reader(repository: str, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            url = (HOLDS / "publisher" / "url").read_text()
        except FileNotFoundError:
            return reader(repository, **kwargs)
        return GitHub(base_url=url, timeout=20, http_cache=False, auto_retry=False)

    return open_reader


def hold_backup_send(send: Callable[..., Snapshot]) -> Callable[..., Snapshot]:
    @wraps(send)
    def held(connection: object, host: object, captured: Snapshot, *args: object, **kwargs: object) -> Snapshot:
        with backup_product.set(captured.facts.product):
            return send(connection, host, captured, *args, **kwargs)

    return held


def hold_backup_stream(
    copy: Callable[[Frames, socket], tuple[int, str]],
) -> Callable[[Frames, socket], tuple[int, str]]:
    @wraps(copy)
    def held(source: Frames, target: socket) -> tuple[int, str]:
        product = backup_product.get()
        if product:
            lifecycle.pause(f"backup-send-{product}", product)
        return copy(source, target)

    return held


def install() -> None:
    running_worker = "lane_worker" in sys.argv and "--host-operations" not in sys.argv
    if running_worker and (HOLDS / "crash-worker").exists():
        raise SystemExit(71)
    git_host.reader = use_recorded_publisher(git_host.reader)
    HostLogins.read_logins = refuse_login_read(HostLogins.read_logins)  # pyright: ignore[reportAttributeAccessIssue]
    store = import_module("odoo.addons.launchplane.store").RequestStore
    proxy = import_module("launchplane.proxy").TraefikProxy
    store.admit = track_lane(store.admit, admitting)
    store.transaction = hold_transaction(store.transaction)
    proxy.switch = hold_switch(proxy.switch)
    host = import_module("launchplane.container_host").ContainerHost
    host.run_in = delay_delivery(host.run_in)
    containers = import_module("docker.models.containers").ContainerCollection
    containers.create = hold_snapshot(containers.create)
    storage = import_module("launchplane.storage").Storage
    storage.inventory = lose_inventory(storage.inventory)
    worker.carried_out = track_lane(worker.carried_out, working)
    lanes = import_module("launchplane.act").Lanes
    lanes.take = hold_step(lanes.take)
    if os.getenv("LAUNCHPLANE_CONTROL_BUILD"):
        from . import self_release

        self_release.install()
    if os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
        from .host_holds import HeldHost

        host.connect = HeldHost.connect

    watch_method(lanes, "abandon", "lanes.abandon")
    watch_method(store, "cancel", "record.cancel")
    if running_worker:
        backups = import_module("odoo.addons.launchplane.backup_work")
        replace(backups, "send_backup", hold_backup_send(backups.send_backup))
        replace(replication, "copy_stream", hold_backup_stream(replication.copy_stream))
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
                "stop_part stop_database "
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
