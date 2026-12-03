import logging
import signal
from contextlib import closing
from threading import Event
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


def requests_left_working(database: str) -> tuple[int, ...]:
    try:
        with db_connect(database).cursor() as cr:
            cr.execute(  # pyright: ignore[reportUnknownMemberType]
                "SELECT DISTINCT a.request_id FROM launchplane_attempt a JOIN launchplane_request r ON r.id = a.request_id "
                "WHERE a.ended IS NULL AND r.stands = 'working' ORDER BY a.request_id"
            )
            return tuple(row[0] for row in cr.fetchall())
    except OperationalError, UndefinedTable:
        return ()


class LaneWorker(Command):
    name = "lane_worker"

    @staticmethod
    def run(args: list[str]) -> None:
        config.parse_config(args, setup_logging=True)
        if TYPE_CHECKING:
            from ..boundary import install
            from ..executor import restart_window
        else:
            from odoo.addons.launchplane.boundary import install
            from odoo.addons.launchplane.executor import restart_window

        # noinspection PyUnnecessaryCast
        [database] = cast(list[str], config["db_name"])
        with restart_window(lambda: requests_left_working(database)) as window:
            if window.stopped:
                number = window.request()
                if number is None:
                    log.error("The lane worker stopped at its crash limit. No single request could be identified.")
                else:
                    log.error("The lane worker stopped at its crash limit while handling request %s.", number)
                return
            load_server_wide_modules()
            install()
            LaneWorker.serve(database)

    @staticmethod
    def serve(database: str) -> None:
        if TYPE_CHECKING:
            from ..boundary import container_host
            from ..executor import running_executor
            from ..self_move import BedLanes
            from ..store import RequestStore
        else:
            from odoo.addons.launchplane.boundary import container_host
            from odoo.addons.launchplane.executor import running_executor
            from odoo.addons.launchplane.self_move import BedLanes
            from odoo.addons.launchplane.store import RequestStore

        from launchplane.proxy import TraefikProxy
        from launchplane.record import Gate
        from launchplane.worker import SECONDS_BETWEEN_LOOKS, Worker

        # noinspection PyUnnecessaryCast
        registry = cast(Registry, Registry(database))
        host = container_host()
        with closing(host.client), running_executor():
            store = RequestStore(registry, Gate(host))
            stopped = Event()
            lanes = BedLanes(host, TraefikProxy(host), store)
            lanes.stopping = stopped
            worker = Worker(store, lanes, host)

            def stop(_signal: int, _frame: FrameType | None) -> None:
                stopped.set()

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            threads = worker.start()
            while not stopped.wait(SECONDS_BETWEEN_LOOKS):
                if any(not thread.is_alive() for thread in threads):
                    raise SystemExit("An executor thread stopped unexpectedly. Check the worker log.")
            worker.stop()
            for thread in threads:
                thread.join()
