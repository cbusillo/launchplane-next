from __future__ import annotations

from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from launchplane.act import NeedsOperator, RefreshWaiting
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import LaneReading, RunningInstance
from launchplane.judge import is_loaded_as_written
from launchplane.proxy import TraefikProxy

if TYPE_CHECKING:
    from .hosts import Host, HostRecord
    from .reports import Product
    from .store import RequestStore


def production_backup_host(product: Product) -> HostRecord:
    from .store import RequestStore

    registration = product.env["launchplane.lane.registration"].search(
        [("product_id", "=", product.id), ("name", "=", "production")], limit=1
    )
    shared = not registration and RequestStore.is_bot(product)
    return product["host_id"] if shared else registration["host_id"]


@dataclass(frozen=True)
class ProductionStorage:
    attached: Host

    @property
    def address(self) -> str:
        return self.attached.address

    @classmethod
    def for_product(cls, store: RequestStore, product: str) -> ProductionStorage | None:
        with store.transaction() as env:
            return cls.for_registration(store.registration(env, product))

    @classmethod
    def for_registration(cls, product: Product) -> ProductionStorage | None:
        from .hosts import host_connection

        assigned = production_backup_host(product)
        return cls(host_connection(assigned)) if assigned else None

    @contextmanager
    def open(self, target: ContainerHost, *, reading: bool = False) -> Generator[ContainerHost]:
        if self.address == target.address:
            yield target
            return
        with closing(self.attached.connect(target.secrets, reading=reading)) as host:
            yield host

    def proxy(self, host: ContainerHost) -> TraefikProxy:
        address = urlsplit(self.address).hostname
        if address is None:
            raise ContainerHostRefused("The production backup source has no host name.")
        return TraefikProxy(host, direct_origin=urlunsplit(("https", address, "", "", "")))


def current_production(lane: LaneReading) -> RunningInstance:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or not serving.build or serving.other_image:
        raise RefreshWaiting("The production data source could not be confirmed.", "Production operator")
    return serving


def clear_unpublished_copy(host: ContainerHost, lane: LaneReading, original: str, generation: str) -> None:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or serving.container != original or not serving.data_set:
        raise NeedsOperator("Confirm the original production instance is serving before clearing the unused release copy.")
    copies = [pair for pair in lane.data_sets if pair.generation == generation]
    if any(not pair.release_copy or pair.copy_of != serving.data_set or pair.data_set == serving.data_set for pair in copies):
        raise NeedsOperator("Could not identify the unused release copy on production.")
    for pair in copies:
        host.delete_data_set(pair, automatic=True)
