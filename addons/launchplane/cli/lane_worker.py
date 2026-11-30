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
            from ..self_move import BedLanes
            from ..store import RequestStore
        else:
            from odoo.addons.launchplane.self_move import BedLanes
            from odoo.addons.launchplane.store import RequestStore

        from launchplane.container_host import ContainerHost
        from launchplane.proxy import TraefikProxy
        from launchplane.record import Gate
        from launchplane.worker import Worker

        # noinspection PyUnnecessaryCast
        [database] = cast(list[str], config["db_name"])
        # noinspection PyUnnecessaryCast
        registry = cast(Registry, Registry(database))
        host = ContainerHost.from_environment()
        with closing(host.client):
            store = RequestStore(registry, Gate(host))
            stopped = Event()
            lanes = BedLanes(host, TraefikProxy(host), read_move_product=store.product_for_move)
            lanes.stopping = stopped
            worker = Worker(store, lanes, host)

            def stop(_signal: int, _frame: FrameType | None) -> None:
                stopped.set()

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            threads = worker.start()
            stopped.wait()
            worker.stop()
            for thread in threads:
                thread.join()
