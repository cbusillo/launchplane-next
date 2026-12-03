import logging
import os
from collections.abc import Callable, Generator, Set
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

from docker.errors import DockerException

from launchplane.act import ROUTES_ONLY, Lanes, NeedsOperator, RefreshWaiting, Scope, Stopped
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import Conflicting, Unread, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.proxy import TraefikProxy
from launchplane.record import Held, Interrupted, Request
from launchplane.replication import BackupHost, ReplicaBase, abandoned_full_receives, replicate
from launchplane.steps import MaintenanceOutcome, VerifyReleaseBackup
from launchplane.storage import Storage
from launchplane.telling import Witness

from .store import RequestStore

RELEASE_SEND_SECONDS = 5.0
_logger = logging.getLogger(__name__)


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
            if entry.facts.generation == generation and entry.facts.registration == request.product_id
        ),
        None,
    )
    if existing is not None and not reading.route.in_maintenance:
        return existing
    serving = reading.active if not reading.route.in_maintenance else next(iter(reading.instances), None)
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
    *,
    prune: bool = True,
    restored: Set[str] = frozenset(),
) -> Snapshot:
    with source.open(target) as host:
        from_storage, to_storage = host.lane_storage(), target.lane_storage()
        sender = BackupHost(host.client, host.address, from_storage)
        receiver = BackupHost(target.client, target.address, to_storage)
        source_base = matching_source_base(from_storage, captured, possible_base) if possible_base else None
        if possible_base and source_base and from_storage.can_send_incremental(source_base, captured):
            base = ReplicaBase(source_base, possible_base)
            name = possible_base.name.partition("@")[0].rsplit("/", 1)[-1]
        else:
            base = None
            name = f"replica-{captured.facts.registration}-{captured.facts.generation}"
        received = replicate(sender, receiver, captured, name, base=base)
        if prune:
            prune_backups(from_storage, to_storage, captured.facts, restored)
        return received.snapshot


def matching_source_base(storage: Storage, captured: Snapshot, replica: Snapshot) -> Snapshot | None:
    name = f"{captured.name.partition('@')[0]}@{replica.facts.generation}"
    try:
        adjacent = storage.read_backup(name)
    except ContainerHostRefused:
        adjacent = None
    if adjacent is not None and replica.matches(adjacent):
        return adjacent
    return next((entry for entry in storage.backups(captured.facts.product) if replica.matches(entry)), None)


def prune_backups(source: Storage, target: Storage, facts: BackupFacts, restored: Set[str]) -> None:
    now = datetime.now(UTC)
    for storage in (source, target):
        storage.prune_backups(facts.product, facts.registration, now, restored)
    abandoned_full_receives(source, target, facts.product, facts.registration)


def prune_release(source: ProductionStorage, target: ContainerHost, store: RequestStore, facts: BackupFacts) -> None:
    try:
        with source.open(target) as host:
            if facts.registration is not None:
                prune_backups(host.lane_storage(), target.lane_storage(), facts, store.restorable_guids(facts.registration))
    except ContainerHostError:
        _logger.warning("Could not prune expired backups for %s. Check the backup hosts' storage.", facts.product)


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
        self._pruning = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backup-prune")
        self._jobs: dict[int, Future[Snapshot]] = {}
        self._release_jobs: dict[str, Future[Snapshot]] = {}
        self._lock = Lock()

    def verify_release(
        self,
        connection: ProductionStorage,
        source: ContainerHost,
        target: ContainerHost,
        store: RequestStore,
        action: VerifyReleaseBackup,
    ) -> None:
        facts = action.facts
        registration = facts.registration
        if registration is None:
            raise Stopped("The release backup has no product registration.")
        storage = source.lane_storage()
        captured = storage.read_backup(f"{storage.name(facts.data_set)}@{facts.generation}")
        if captured.facts != facts:
            raise Stopped("The stopped-data snapshot does not match the accepted release.")
        copies = target.lane_storage().replicas(facts.product, registration)
        if any(captured.matches(copy) and store.can_use_replica(registration, copy) for copy in copies):
            return
        if action.switching:
            raise Stopped("The verified release backup is no longer available on the replica host.")
        base = store.incremental_replica(registration, copies)
        with self._lock:
            job = self._release_jobs.get(captured.guid)
            if job is None or job.done():
                self._release_jobs = {guid: active for guid, active in self._release_jobs.items() if not active.done()}
                job = start_send(partial(self.publish_release, connection, target, store, captured, base, registration))
                job.add_done_callback(partial(self.schedule_release_pruning, connection, target, store))
                self._release_jobs[captured.guid] = job
        try:
            job.result(timeout=RELEASE_SEND_SECONDS)
        except TimeoutError as error:
            raise Stopped("The release backup is still being sent. The original will reopen while the send completes.") from error

    def schedule_release_pruning(
        self, connection: ProductionStorage, target: ContainerHost, store: RequestStore, job: Future[Snapshot]
    ) -> None:
        if not job.cancelled() and job.exception() is None:
            self._pruning.submit(prune_release, connection, target, store, job.result().facts)

    @staticmethod
    def publish_release(
        connection: ProductionStorage,
        target: ContainerHost,
        store: RequestStore,
        captured: Snapshot,
        base: Snapshot | None,
        registration: int,
    ) -> Snapshot:
        started = monotonic()
        result = send_backup(connection, target, captured, base, prune=False)
        store.record_replica(registration, result)
        _logger.info("Release backup %s published in %.2f seconds.", captured.facts.generation, monotonic() - started)
        return result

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
            job = self._jobs.get(registration)
        if job is not None:
            if not job.done():
                raise RefreshWaiting("The production backup is still being sent to testing.", "Lane worker")
            with self._lock:
                self._jobs.pop(registration, None)
            try:
                return job.result()
            except ContainerHostError as error:
                raise RefreshWaiting("The send did not complete. The same backup will be sent again.", "Storage operator") from error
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
        restored = store.restorable_guids(registration)
        with self._lock:
            self._jobs[registration] = start_send(partial(send_backup, source, target, captured, base, restored=restored))
        raise RefreshWaiting("The production backup is being sent to testing.", "Lane worker")


def require_turn(witness: Witness, held: Held | None) -> None:
    witness.hold()
    if held is None or not held():
        raise Interrupted("The production lane turn was lost while taking its backup.")
