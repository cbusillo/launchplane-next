import signal
from contextlib import closing
from threading import Event
from types import FrameType
from typing import TYPE_CHECKING, cast

from odoo.cli import Command
from odoo.orm.registry import Registry
from odoo.tools import config


class LaneWorker(Command):
    name = "lane_worker"

    @staticmethod
    def run(args: list[str]) -> None:
        config.parse_config(args, setup_logging=True)
        if TYPE_CHECKING:
            from ..executor import running_executor
            from ..self_move import BedLanes
            from ..store import RequestStore
        else:
            from odoo.addons.launchplane.executor import running_executor
            from odoo.addons.launchplane.self_move import BedLanes
            from odoo.addons.launchplane.store import RequestStore

        from launchplane.container_host import ContainerHost
        from launchplane.proxy import TraefikProxy
        from launchplane.record import Gate
        from launchplane.worker import SECONDS_BETWEEN_LOOKS, Worker

        # noinspection PyUnnecessaryCast
        [database] = cast(list[str], config["db_name"])
        # noinspection PyUnnecessaryCast
        registry = cast(Registry, Registry(database))
        host = ContainerHost.from_environment()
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
