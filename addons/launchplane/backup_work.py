import logging
import os
from collections.abc import Callable, Generator
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit, urlunsplit

from docker.errors import DockerException

from launchplane.act import ROUTES_ONLY, Lanes, NeedsOperator, RefreshWaiting, Scope, Stopped
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import Conflicting, LaneReading, Unread, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.product import ProductError
from launchplane.proxy import TraefikProxy
from launchplane.record import ENDED, Held, Interrupted, RecordError, Refused, Request, Stands
from launchplane.replication import (
    TRANSFER_LABEL,
    TRANSFER_PRODUCT,
    BackupHost,
    BackupSpaceRefused,
    ReplicaBase,
    abandoned_full_receives,
    replicate,
    stop_transfer,
)
from launchplane.steps import MaintenanceOutcome, VerifyReleaseBackup
from launchplane.storage import RefreshPins, Storage
from launchplane.telling import Witness

from .store import RequestStore

_logger = logging.getLogger(__name__)
TRANSFER_TURN = "testing-backup"
SWEEP_ERRORS = (ContainerHostError, DockerException, OSError, ProductError, RecordError, Refused)


@dataclass(frozen=True)
class ProductionStorage:
    address: str
    root: str
    credentials: Path
    role: str = ""

    @classmethod
    def configured(cls) -> ProductionStorage | None:
        address = os.getenv("LAUNCHPLANE_BACKUP_SOURCE")
        root = os.getenv("LAUNCHPLANE_BACKUP_SOURCE_DATASET")
        credentials = os.getenv("LAUNCHPLANE_BACKUP_SOURCE_CREDENTIALS")
        return cls(address, root, Path(credentials)) if address and root and credentials else None

    @classmethod
    def for_product(cls, store: RequestStore, product: str) -> ProductionStorage | None:
        from .hosts import host_connection, lane_host

        with store.transaction() as env:
            registration = env["launchplane.lane.registration"].search(
                [("product_id", "=", store.registration(env, product).id), ("name", "=", "production")], limit=1
            )
            if assigned := registration["host_id"]:
                host = host_connection(assigned)
                testing = lane_host(env, product, "testing")
                if testing is None or host.id != testing.id or cls.configured() is None:
                    return cls(host.address, host.storage_root, host.credentials, "executor")
        return cls.configured()

    @contextmanager
    def open(self, target: ContainerHost, *, maintenance: bool = False) -> Generator[ContainerHost]:
        if self.address == target.address:
            if not maintenance:
                raise ContainerHostRefused("Production and the backup replica must use separate hosts.")
            yield target
            return
        try:
            host = ContainerHost.connect(
                self.address, self.credentials, secrets=target.secrets, storage_root=self.root, role=self.role
            )
        except (DockerException, OSError) as error:
            raise ContainerHostError("Could not open the production host. Check its mounted credential.") from error
        with closing(host.client):
            yield host

    def proxy(self, host: ContainerHost) -> TraefikProxy:
        address = urlsplit(self.address).hostname
        if address is None:
            raise ContainerHostRefused("The production backup source has no host name.")
        return TraefikProxy(host, public_origin=urlunsplit(("http", address, "", "", "")))


def release_snapshot(lanes: Lanes, source: ContainerHost, store: RequestStore, request: Request, witness: Witness) -> Snapshot:
    product, generation = request.product, request.generation
    lane = "production"
    storage = source.lane_storage()
    reading = lanes.read(Scope(lane=(product, lane))).lane(product, lane)
    owner = reading.route.installed_by.partition(" ")[0]
    if reading.route.in_maintenance and owner != generation:
        raise RefreshWaiting("Production is already in maintenance. Its data was left alone.", "Production operator")
    existing = next(
        (
            entry
            for entry in storage.backups(product)
            if entry.facts.generation == generation
            and entry.facts.registration == request.product_id
            and entry.facts.lane == lane
            and not entry.received
            and not entry.facts.release_build
        ),
        None,
    )
    serving = reading.active if not reading.route.in_maintenance else next(iter(reading.instances), None)
    if existing is not None and not reading.route.in_maintenance:
        if serving is None or not existing.is_from_production(serving):
            raise Stopped("Production changed while this refresh was interrupted. Request a new testing refresh.")
        return existing
    pair = reading.data_set(serving.data_set) if serving else None
    if serving is None or serving.build is None or pair is None or not source.inspect_data(pair).storage_ready:
        raise RefreshWaiting("Production has no verified paired data set to back up.", "Production operator")
    store.released_product(serving, request.product_id)
    if not serving.settings_revision:
        raise RefreshWaiting("Production does not report which settings it applied.", "Production operator")
    facts = BackupFacts(
        product=product,
        lane=lane,
        data_set=pair.data_set,
        generation=generation,
        build=serving.build,
        settings_revision=serving.settings_revision,
        files=bool(pair.files),
        registration=request.product_id,
    )
    maintain = replace(witness, cancel_asked=lambda: False)
    try:
        begun = lanes.begin_maintenance(product, lane, maintain)
        if begun.outcome != MaintenanceOutcome.IN_MAINTENANCE:
            raise Stopped(begun.error or "Production did not enter maintenance for the backup.")
        witness.hold()
        source.require_idle_storage(pair.data_set, (*pair.volumes, *pair.files))
        if existing is not None and not existing.is_from_production(serving):
            raise Stopped("Production changed while this refresh was interrupted. Request a new testing refresh.")
        return existing or storage.capture(facts)
    finally:
        reopen(lanes, product, generation, maintain)


def reopen(lanes: Lanes, product: str, generation: str, witness: Witness) -> None:
    with keep_reopening():
        route = lanes.read(ROUTES_ONLY).proxy.route_of(web_address_of(product, "production"))
        if isinstance(route.file, Unread) or isinstance(route.loaded, Conflicting):
            raise NeedsOperator("Production's route could not be confirmed after taking its backup.")
        if route.installed_by.partition(" ")[0] != generation:
            return
        if not route.in_maintenance and is_loaded_as_written(route):
            return
        opened = lanes.end_maintenance(product, "production", witness)
        if opened.outcome not in (MaintenanceOutcome.ENDED, MaintenanceOutcome.NOT_IN_MAINTENANCE):
            raise NeedsOperator(opened.error or "Production could not be reopened after taking its backup.")


@contextmanager
def keep_reopening() -> Generator[None]:
    try:
        yield
    except Interrupted, NeedsOperator:
        raise
    except Exception as error:
        _logger.warning("Production reopen will be retried after %s.", type(error).__name__)
        raise NeedsOperator("Production could not be confirmed open after its backup. Reopening it is next.") from error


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


def send_backup(
    source: ProductionStorage,
    target: ContainerHost,
    captured: Snapshot,
    possible_base: Snapshot | None,
) -> Snapshot:
    with source.open(target) as host:
        from_storage, to_storage = host.lane_storage(), target.lane_storage()
        sender = BackupHost(host.client, host.address, from_storage)
        receiver = BackupHost(target.client, target.address, to_storage)
        source_base = matching_source_base(from_storage, captured, possible_base) if possible_base else None
        if (
            possible_base
            and source_base
            and to_storage.staging_points(possible_base.name.partition("@")[0])[-1:] == [possible_base.name]
        ):
            base = ReplicaBase(source_base, possible_base)
            name = possible_base.name.partition("@")[0].rsplit("/", 1)[-1]
        else:
            base = None
            name = f"replica-{captured.facts.registration}-{captured.facts.generation}"
        return replicate(sender, receiver, captured, name, base=base).snapshot


def matching_source_base(storage: Storage, captured: Snapshot, replica: Snapshot) -> Snapshot | None:
    name = f"{captured.name.partition('@')[0]}@{replica.facts.generation}"
    try:
        adjacent = storage.read_backup(name)
    except ContainerHostRefused:
        return None
    return adjacent if not adjacent.received and replica.matches(adjacent) else None


def transferring(host: ContainerHost, product: str, *, cancelled: bool = False) -> bool:
    if cancelled:
        fence_cancelled_transfer(host, product)
    helpers = host.client.containers.list(filters={"label": TRANSFER_LABEL})
    return any(helper.labels.get(TRANSFER_PRODUCT) in (None, product) for helper in helpers)


def fence_cancelled_transfer(host: ContainerHost, product: str) -> None:
    helpers = host.client.containers.list(all=True, filters={"label": [TRANSFER_LABEL, f"{TRANSFER_PRODUCT}={product}"]})
    for helper in helpers:
        label = helper.labels.get(TRANSFER_LABEL)
        if (
            label
            and helper.labels.get(TRANSFER_PRODUCT) == product
            and helper.name in (f"lp-send-{label[:24]}", f"lp-receive-{label[:24]}")
        ):
            stop_transfer(BackupHost(host.client, host.address, host.lane_storage()), helper.name, label)


def sweep_refresh(
    target: ContainerHost, store: RequestStore, request: Request, *, discard: bool = False, failed_restore: bool = False
) -> bool:
    product, registration = request.product, request.product_id
    if registration is None:
        return True
    try:
        with store.turn(product, TRANSFER_TURN) as transfer, store.refresh_pins(product, registration) as pins:
            if transfer is None or not transfer():
                return False
            if discard:
                pins = replace(pins, active=pins.active - {request.generation})
            return sweep_refresh_sides(
                target, store, request, pins, discard=request.generation if discard or failed_restore else None
            )
    except SWEEP_ERRORS as error:
        _logger.info("Testing backup cleanup for %s will retry after %s.", product, type(error).__name__)
        return False


def sweep_refresh_sides(
    target: ContainerHost, store: RequestStore, request: Request, pins: RefreshPins, *, discard: str | None
) -> bool:
    product, registration = request.product, request.product_id
    if registration is None:
        return True
    now = datetime.now(UTC)
    bases: frozenset[tuple[str, BackupFacts]] = frozenset()
    testing_clean = False
    try:
        if not transferring(target, product, cancelled=request.stands == Stands.CANCELLED):
            bases = target.lane_storage().prune_refresh_copies(
                product, registration, now, pins, received=True, discard=discard, reuse=partial(store.eligible_replica, registration)
            )
            testing_clean = True
    except SWEEP_ERRORS as error:
        _logger.info("Testing staging cleanup for %s will retry after %s.", product, type(error).__name__)
    try:
        source = ProductionStorage.for_product(store, product)
        with store.turn(product, "production") as production:
            if source is None:
                return testing_clean
            if production is None or not production():
                return False
            with source.open(target) as host:
                if transferring(host, product, cancelled=request.stands == Stands.CANCELLED):
                    return False
                storage = host.lane_storage()
                source_pins = replace(pins, active=pins.active - {discard}, sources=pins.sources | bases)
                storage.prune_refresh_copies(product, registration, now, source_pins, received=False, discard=discard)
                if not transferring(target, product):
                    abandoned_full_receives(storage, target.lane_storage(), product, registration, pins.generations - pins.active)
                return testing_clean
    except SWEEP_ERRORS as error:
        _logger.info("Production capture cleanup for %s will retry after %s.", product, type(error).__name__)
        return False


def verify_release(storage: Storage, action: VerifyReleaseBackup, expected_guid: str | None) -> str:
    facts = action.facts
    name = f"{storage.name(facts.data_set)}@{facts.generation}"
    captured = storage.read_backup(name)
    inventory = storage.inventory()
    origin = inventory.get(name)
    clone = inventory.get(storage.name(action.copy))
    owner = f"{facts.product}/{facts.lane}"
    if (
        captured.facts != facts
        or captured.received
        or (expected_guid is not None and captured.guid != expected_guid)
        or not captured.guid.isdecimal()
        or int(captured.guid) == 0
        or origin is None
        or origin.owner != owner
        or origin.birth != facts.generation
        or clone is None
        or clone.origin != name
        or clone.birth != facts.generation
        or not storage.mounted(inventory, owner, facts.data_set)
        or not storage.mounted(inventory, owner, action.copy)
    ):
        raise Stopped("The stopped-data snapshot does not match the accepted release.")
    return captured.guid


def clear_unpublished_copy(host: ContainerHost, lane: LaneReading, original: str, registration: int, generation: str) -> None:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or serving.container != original or not serving.data_set:
        raise NeedsOperator("Confirm the original production instance is serving before clearing the unused release copy.")
    copies = [pair for pair in lane.data_sets if pair.generation == generation]
    if any(not pair.release_copy or pair.copy_of != serving.data_set or pair.data_set == serving.data_set for pair in copies):
        raise NeedsOperator("Could not identify the unused release copy on production.")
    for pair in copies:
        host.delete_data_set(pair, automatic=True)
    storage = host.lane_storage()
    name = f"{storage.name(serving.data_set)}@{generation}"
    if origin := storage.inventory().get(name):
        snapshot = storage.read_backup(name)
        if (
            origin.owner != f"{lane.product}/{lane.lane}"
            or origin.birth != generation
            or snapshot.facts.registration != registration
            or snapshot.facts.data_set != serving.data_set
            or snapshot.facts.product != lane.product
            or snapshot.facts.lane != lane.lane
            or not snapshot.facts.release_build
            or snapshot.received
        ):
            raise NeedsOperator("Could not verify the unused release snapshot before clearing it.")
        storage.run("zfs", "destroy", name)


def prune_release(storage: Storage, store: RequestStore, product: str, registration: int, generation: str, *, healthy: bool) -> None:
    try:
        owned = [
            snapshot
            for snapshot in storage.backups(product)
            if snapshot.facts.registration == registration and snapshot.facts.release_build and not snapshot.received
        ]
        eligible = None if healthy else store.ended_release_attempts(registration)
        storage.prune_snapshots(owned, datetime.now(UTC), keep_generation=generation, eligible=eligible)
    except ContainerHostError, RecordError:
        _logger.warning("Could not prune expired release snapshots for %s.", product)


def start_send(send: Callable[[], Snapshot]) -> Future[Snapshot]:
    job: Future[Snapshot] = Future()

    def run() -> None:
        if job.set_running_or_notify_cancel():
            try:
                result = send()
            except BaseException as error:  # noqa: BLE001
                job.set_exception(error)
            else:
                job.set_result(result)

    Thread(target=run, name="backup-send", daemon=True).start()
    return job


class BackupTransfers:
    def __init__(self) -> None:
        self._jobs: dict[int, tuple[str, Future[Snapshot]]] = {}
        self._lock = Lock()

    @staticmethod
    def recover_source(target: ContainerHost, store: RequestStore, request: Request, witness: Witness) -> None:
        if not store.backup_may_have_closed_production(request):
            return
        source = ProductionStorage.for_product(store, request.product)
        if source is None:
            raise NeedsOperator("Restore the backup source connection so production can be reopened.")
        with keep_reopening(), store.turn(request.product, "production") as held, source.open(target) as host:
            if held is None:
                raise NeedsOperator("Another operation is using production. Reopening it is next.")
            lanes = production_lanes(source, host, store, request.product, request.product_id)
            maintain = replace(witness, hold=lambda: require_turn(witness, held), cancel_asked=lambda: False)
            maintain.hold()
            lanes.fence(request.product, "production", request.generation, witness.attempt - 1, maintain)
            reopen(lanes, request.product, request.generation, maintain)

    def refresh_backup(
        self,
        target: ContainerHost,
        store: RequestStore,
        request: Request,
        witness: Witness,
        base: Snapshot | None,
    ) -> Snapshot:
        registration = request.product_id
        if registration is None:
            raise Stopped("The backup request has no product registration.")
        with self._lock:
            pending = self._jobs.get(registration)
        if pending is not None:
            generation, job = pending
            if not job.done():
                raise RefreshWaiting("The production backup is still being sent to testing.", "Lane worker")
            with self._lock:
                self._jobs.pop(registration, None)
            if generation == request.generation:
                try:
                    return job.result()
                except BackupSpaceRefused:
                    raise
                except ContainerHostError as error:
                    raise RefreshWaiting(
                        "The send did not complete. The same backup will be sent again.", "Storage operator"
                    ) from error
        source = ProductionStorage.for_product(store, request.product)
        if source is None:
            raise RefreshWaiting("No verified backup is available. Connect the production backup source.", "Storage operator")
        with store.turn(request.product, "production") as held, source.open(target) as host:
            if held is None:
                raise RefreshWaiting("Another operation is using production. A backup is next.", "Lane worker")
            lanes = production_lanes(source, host, store, request.product, registration)
            maintain = replace(witness, hold=lambda: require_turn(witness, held))
            captured = release_snapshot(lanes, host, store, request, maintain)
        witness.hold()
        with self._lock:
            job = start_send(partial(send_for_refresh, source, target, store, request, captured, base))
            self._jobs[registration] = (request.generation, job)
        raise RefreshWaiting("The production backup is being sent to testing.", "Lane worker")


def send_for_refresh(
    source: ProductionStorage,
    target: ContainerHost,
    store: RequestStore,
    request: Request,
    captured: Snapshot,
    base: Snapshot | None,
) -> Snapshot:
    try:
        with store.turn(request.product, TRANSFER_TURN) as held:
            if held is None:
                raise ContainerHostRefused("Another backup transfer is using this product's storage.")
            current = store.read(request.id)
            if current is None or current.stands in ENDED:
                raise ContainerHostRefused("The testing refresh was abandoned before its backup could be sent.")
            return send_backup(source, target, captured, base)
    finally:
        try:
            with store.turn(request.product, "testing") as testing:
                current = store.read(request.id)
                if testing is not None and current is not None and current.stands in ENDED:
                    sweep_refresh(target, store, current, discard=True)
        except SWEEP_ERRORS as error:
            _logger.info("Abandoned backup cleanup for %s will retry after %s.", request.product, type(error).__name__)


def require_turn(witness: Witness, held: Held | None) -> None:
    witness.hold()
    if held is None or not held():
        raise Interrupted("The production lane turn was lost while taking its backup.")
