import logging
import os
import signal
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from types import FrameType
from typing import TYPE_CHECKING, cast

from odoo.cli import Command
from odoo.orm.registry import Registry
from odoo.service.server import load_server_wide_modules
from odoo.sql_db import db_connect
from odoo.tools import config
from psycopg2 import OperationalError
from psycopg2.errors import UndefinedTable

log = logging.getLogger(__name__)


def requests_left_working(database: str) -> tuple[int, ...] | None:
    try:
        with db_connect(database).cursor() as cr:
            cr.execute(  # pyright: ignore[reportUnknownMemberType]
                "SELECT DISTINCT a.request_id FROM launchplane_attempt a JOIN launchplane_request r ON r.id = a.request_id "
                "WHERE a.saved_ended IS NULL AND r.stands = 'working' ORDER BY a.request_id"
            )
            return tuple(row[0] for row in cr.fetchall())
    except OperationalError, UndefinedTable:
        return None


def stopping_requested() -> Event:
    stopped = Event()

    def stop(_signal: int, _frame: FrameType | None) -> None:
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return stopped


def credential_stamp(path: Path) -> tuple[int, int, int, int] | None:
    try:
        current = path.stat()
    except OSError:
        return None
    return current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns


def start_processors(processors: tuple[Thread, ...], stopped: Event, shutdown: ExitStack) -> None:
    try:
        for processor in processors:
            processor.start()
            shutdown.callback(processor.join)
    finally:
        shutdown.callback(stopped.set)


class LaneWorker(Command):
    name = "lane_worker"

    @staticmethod
    def run(args: list[str]) -> None:
        host_operations = "--host-operations" in args
        args = [option for option in args if option != "--host-operations"]
        config.parse_config(args, setup_logging=True)
        if TYPE_CHECKING:
            from ..executor import restart_window
        else:
            from odoo.addons.launchplane.executor import restart_window

        # noinspection PyUnnecessaryCast
        [database] = cast(list[str], config["db_name"])
        if host_operations:
            if TYPE_CHECKING:
                from ..operations import serve_operations
            else:
                from odoo.addons.launchplane.operations import serve_operations

            load_server_wide_modules()
            serve_operations(Registry(database))  # pyright: ignore[reportUnknownArgumentType]
            return
        with restart_window(lambda: requests_left_working(database)) as window:
            if window.stopped:
                candidates = window.candidates()
                if not candidates:
                    raise SystemExit("The lane worker reached its crash limit with no recurring request. Restarting.")
                log.error("The lane worker stopped at its crash limit with recurring requests %s.", sorted(candidates))
                return
            load_server_wide_modules()
            cancelled = stopping_requested()
            while not cancelled.is_set() and LaneWorker.serve(database, cancelled):
                log.info("Host connection settings changed. Reopening lane worker connections.")

    @staticmethod
    def serve(database: str, cancelled: Event | None = None) -> bool:
        if TYPE_CHECKING:
            from ..assistant_waits import run_assistant_looks
            from ..boundary import process_secrets
            from ..event_intake import run_housekeeping, run_testing_updates, run_wakes
            from ..executor import running_executor
            from ..home import run_public_checks
            from ..hosts import discover_hosts
            from ..production_secrets import serve_private_settings
            from ..self_move import BedLanes
            from ..store import RequestStore
        else:
            from odoo.addons.launchplane.assistant_waits import run_assistant_looks
            from odoo.addons.launchplane.boundary import process_secrets
            from odoo.addons.launchplane.event_intake import run_housekeeping, run_testing_updates, run_wakes
            from odoo.addons.launchplane.executor import running_executor
            from odoo.addons.launchplane.home import run_public_checks
            from odoo.addons.launchplane.hosts import discover_hosts
            from odoo.addons.launchplane.production_secrets import serve_private_settings
            from odoo.addons.launchplane.self_move import BedLanes
            from odoo.addons.launchplane.store import RequestStore

        from launchplane.docker_answers import ContainerHostError
        from launchplane.proxy import TraefikProxy
        from launchplane.record import Gate
        from launchplane.worker import SECONDS_BETWEEN_LOOKS, Worker

        # noinspection PyUnnecessaryCast
        registry = cast(Registry, Registry(database))
        cancelled = cancelled or stopping_requested()
        with running_executor(), ExitStack() as shutdown, ExitStack() as stop_workers:
            stopped = Event()
            processors: tuple[Thread, ...] = (
                Thread(target=run_wakes, args=(registry, stopped), name="source-events", daemon=True),
                Thread(target=run_housekeeping, args=(registry, stopped), name="housekeeping", daemon=True),
            )
            background = processors
            if os.getenv("LAUNCHPLANE_PRIVATE_WORKER_CHECK") != "1":
                public_checks = Thread(target=run_public_checks, args=(registry, stopped), name="public-checks", daemon=True)
                private_settings = Thread(
                    target=serve_private_settings, args=(registry, stopped), name="private-settings", daemon=True
                )
                testing_updates = Thread(target=run_testing_updates, args=(registry, stopped), name="testing-updates", daemon=True)
                assistant_looks = Thread(target=run_assistant_looks, args=(registry, stopped), name="assistant-looks", daemon=True)
                processors = (*processors, testing_updates)
                background = (*processors, public_checks, private_settings, assistant_looks)
            start_processors(background, stopped, shutdown)
            workers: dict[int | None, list[Thread]] = {}
            credentials: dict[tuple[int | None, Path], tuple[int, int, int, int] | None] = {}
            unreachable: set[int] = set()
            while not stopped.is_set():
                if failed := next((processor for processor in processors if not processor.is_alive()), None):
                    raise SystemExit(f"The {failed.name} worker stopped unexpectedly. Check the worker log.")
                if cancelled.is_set() or any(credential_stamp(path) != stamp for (_, path), stamp in credentials.items()):
                    break

                hosts = discover_hosts(registry, set(workers), unreachable)
                for target in hosts:
                    try:
                        installed = {(target.id, path): credential_stamp(path) for path in target.credential_files}
                        host = target.connect(process_secrets)
                    except ContainerHostError:
                        continue
                    shutdown.callback(host.close)
                    store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
                    proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
                    lanes = BedLanes(host, proxy, store)
                    worker = Worker(store, lanes, host)
                    threads = worker.start()
                    for thread in threads:
                        shutdown.callback(thread.join)
                    stop_workers.callback(worker.stop)
                    workers[target.id] = threads
                    credentials.update(installed)
                if any(not thread.is_alive() for threads in workers.values() for thread in threads):
                    raise SystemExit("An executor thread stopped unexpectedly. Check the worker log.")
                cancelled.wait(SECONDS_BETWEEN_LOOKS)
        return not cancelled.is_set()
