from __future__ import annotations

from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from docker.errors import DockerException

from launchplane.act import Lanes, NeedsOperator, Scope
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import LaneReading
from launchplane.judge import is_loaded_as_written
from launchplane.proxy import TraefikProxy

if TYPE_CHECKING:
    from .hosts import Host
    from .store import RequestStore


@dataclass(frozen=True)
class ProductionStorage:
    address: str
    root: str
    credentials: Path
    role: str = ""
    attached: Host | None = None

    @classmethod
    def for_product(cls, store: RequestStore, product: str) -> ProductionStorage | None:
        from .hosts import host_connection

        with store.transaction() as env:
            registration = env["launchplane.lane.registration"].search(
                [("product_id", "=", store.registration(env, product).id), ("name", "=", "production")], limit=1
            )
            if assigned := registration["host_id"]:
                host = host_connection(assigned)
                return cls(host.address, host.storage_root, host.credentials, "executor", host)
        return None

    @contextmanager
    def open(self, target: ContainerHost, *, reading: bool = False) -> Generator[ContainerHost]:
        if self.address == target.address:
            yield target
            return
        try:
            host = (
                self.attached.connect(target.secrets, reading=reading)
                if self.attached is not None
                else ContainerHost.connect(
                    self.address,
                    self.credentials,
                    secrets=target.secrets,
                    storage_root=self.root,
                    role="inventory" if reading and self.role == "executor" else self.role,
                )
            )
        except (DockerException, OSError) as error:
            raise ContainerHostError("Could not open the production host. Check its mounted credential.") from error
        with closing(host.client):
            try:
                yield host
            finally:
                if host.guest_backup is not None:
                    host.guest_backup.session.close()

    def proxy(self, host: ContainerHost) -> TraefikProxy:
        address = urlsplit(self.address).hostname
        if address is None:
            raise ContainerHostRefused("The production backup source has no host name.")
        return TraefikProxy(host, direct_origin=urlunsplit(("https", address, "", "", "")))


def production_lanes(
    source: ProductionStorage, host: ContainerHost, store: RequestStore, product: str, registration: int | None = None
) -> Lanes:
    proxy = source.proxy(host)
    lane = (product, "production")
    observed = Lanes(host, proxy).read(Scope(lane=lane, storage=False)).lane(*lane)
    serving = observed.active
    if serving is None and observed.route.in_maintenance and len(observed.instances) == 1:
        [serving] = observed.instances
    if serving is None:
        raise NeedsOperator("The original instance could not be identified for its backup.")
    description = store.released_product(serving, registration)
    return Lanes(host, proxy, lambda _name: description)


def clear_unpublished_copy(host: ContainerHost, lane: LaneReading, original: str, generation: str) -> None:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or serving.container != original or not serving.data_set:
        raise NeedsOperator("Confirm the original production instance is serving before clearing the unused release copy.")
    copies = [pair for pair in lane.data_sets if pair.generation == generation]
    if any(not pair.release_copy or pair.copy_of != serving.data_set or pair.data_set == serving.data_set for pair in copies):
        raise NeedsOperator("Could not identify the unused release copy on production.")
    for pair in copies:
        host.delete_data_set(pair, automatic=True)
