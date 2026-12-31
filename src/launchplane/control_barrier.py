from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_NB, flock
from http.client import HTTPConnection
from pathlib import Path
from typing import Final, Literal

from docker.models.containers import Container
from pydantic import BaseModel, TypeAdapter, ValidationError

from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT, save_control_file
from launchplane.data_set import Ask
from launchplane.docker_answers import ContainerHostError
from launchplane.down_alert import TIMEOUT, Door, read_release_status
from launchplane.instance import InstanceState
from launchplane.proxy import PRODUCT_HTTPS_PORT, PROXY_NAME, TraefikProxy

TCP_PORTS: Final = range(1, 2**16)
# An opened door that needs a moment, as after a restart of the server, calls no person.
OPEN_ASKS: Final = 20
SECONDS_BETWEEN_ASKS: Final = 2
LOOPBACK_PORT_REQUIRED: Final = "The control proxy and its release probe must use the same loopback-only HTTPS port."
FENCE: Final = Ask(
    "SET synchronous_commit = on; ALTER DATABASE app WITH ALLOW_CONNECTIONS false;",
    database="postgres",
)
UNFENCE: Final = Ask(
    "SET synchronous_commit = on; ALTER DATABASE app WITH ALLOW_CONNECTIONS true;",
    database="postgres",
)
DRAIN: Final = Ask(
    "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE datname = 'app' AND backend_type = 'client backend';",
    database="postgres",
)
ALLOWS_CONNECTIONS: Final = Ask("SELECT datallowconn FROM pg_database WHERE datname = 'app';", database="postgres")
PROOF: Final = Ask(
    """
    SELECT json_build_array(
        d.datallowconn, json_build_array(d.oid, pg_postmaster_start_time(), s.stats_reset, s.sessions),
        json_build_object(
            'cluster', (SELECT system_identifier::text FROM pg_control_system()),
            'timeline', left(pg_walfile_name(w.position), 8),
            'wal_bytes', pg_wal_lsn_diff(w.position, '0/0'),
            'catalog_xid', d.xmin::text::bigint,
            'next_xid', pg_snapshot_xmax(pg_current_snapshot())::text::bigint
        )
    )
    FROM pg_database d JOIN pg_stat_database s ON s.datid = d.oid
    CROSS JOIN (SELECT pg_current_wal_flush_lsn() AS position) w
    WHERE NOT pg_is_in_recovery() AND d.datname = 'app' AND current_setting('track_counts') = 'on' AND s.sessions IS NOT NULL
      AND NOT EXISTS (
          SELECT FROM pg_stat_activity
          WHERE datid = d.oid AND backend_type <> 'autovacuum worker'
      )
      AND NOT EXISTS (SELECT FROM pg_subscription WHERE subdbid = d.oid AND subenabled)
      AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = 'app');
    """,
    database="postgres",
)
# PostgreSQL renders the database's oid and the timestamps as JSON strings and the session count as a number.
type Proof = tuple[str, str, str | None, int]
XID_CYCLE: Final = 1 << 32


class FencePosition(BaseModel, extra="forbid", frozen=True):
    cluster: str
    timeline: str
    wal_bytes: int
    catalog_xid: int
    next_xid: int

    def still_fenced_since(self, saved: FencePosition) -> bool:
        xid_age = (saved.next_xid - saved.catalog_xid) % XID_CYCLE
        first_reused_xid = saved.next_xid + XID_CYCLE - xid_age
        return (
            (self.cluster, self.timeline, self.catalog_xid) == (saved.cluster, saved.timeline, saved.catalog_xid)
            and self.wal_bytes >= saved.wal_bytes
            and saved.next_xid <= self.next_xid < first_reused_xid
        )


PROOF_ROW: Final = TypeAdapter(tuple[bool, Proof, FencePosition])


class BarrierUnproven(Exception):
    pass


class BarrierBusy(BarrierUnproven):
    pass


# The door was opened and the release is finished, so nothing may close the site again.
class DoorNotOpen(Exception):
    pass


def nginx_door(hostname: str, port: int = 8780) -> Door:
    return read_release_status(HTTPConnection("127.0.0.1", port, timeout=TIMEOUT), hostname)


class BarrierReceipt(BaseModel, extra="forbid", frozen=True):
    generation: str
    database: str
    proof: Proof | None = None
    position: FencePosition | None = None
    phase: Literal["arming", "fenced", "checked", "returning"] = "arming"
    attempt: int | None = None


@dataclass(frozen=True)
class ControlDoor:
    deployment: Path
    hostname: str
    port: int = 8780
    # Runs while the door still shows Back soon and the new version is already proven.
    update_proxy: Callable[[], None] | None = None

    @property
    def closed(self) -> Path:
        return self.deployment / "private/release-status/closed"

    def barrier(self, host: ContainerHost, proxy: TraefikProxy, generation: str) -> ControlWriteBarrier:
        identity = loopback_proxy(host, proxy)

        def protected_door() -> Door:
            return nginx_door(self.hostname, self.port) if loopback_proxy(host, proxy) == identity else Door.FAILED

        return ControlWriteBarrier(host, self.closed, generation, protected_door)


def loopback_port(container: Container) -> int:
    try:
        ports = TypeAdapter(dict[str, list[dict[str, str]]]).validate_python(container.attrs["HostConfig"]["PortBindings"])
        [binding] = ports[f"{PRODUCT_HTTPS_PORT}/tcp"]
        port = int(binding["HostPort"])
    except (KeyError, TypeError, ValueError) as error:
        raise BarrierUnproven("The control proxy did not report its listening ports.") from error
    if len(ports) != 1:
        raise BarrierUnproven("The control proxy must publish only its private HTTPS listener.")
    if binding.get("HostIp") != "127.0.0.1" or binding["HostPort"] != str(port) or port not in TCP_PORTS:
        raise BarrierUnproven(LOOPBACK_PORT_REQUIRED)
    return port


def loopback_proxy(host: ContainerHost, proxy: TraefikProxy, *, require_running: bool = True) -> str:
    container = host.find_container(PROXY_NAME)
    identity = container.id if container is not None else None
    if proxy.host is not host or container is None or not identity or (require_running and container.status != "running"):
        raise BarrierUnproven("The local proxy for the control site's private route could not be identified.")
    port = loopback_port(container)
    if proxy.control_port != port or proxy.direct_origin != f"https://127.0.0.1:{port}":
        raise BarrierUnproven(LOOPBACK_PORT_REQUIRED)
    return identity


class ControlWriteBarrier:
    def __init__(self, host: ContainerHost, closed: Path, generation: str, door: Callable[[], Door]) -> None:
        self.host = host
        self.closed = closed
        self.generation = generation
        self.door = door

    def receipt(self) -> BarrierReceipt | None:
        try:
            found = BarrierReceipt.model_validate_json(self.closed.read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValidationError) as error:
            raise BarrierUnproven("The sign-in door has no readable write-barrier receipt.") from error
        if found.generation != self.generation:
            raise BarrierUnproven("The sign-in door is closed for another release.")
        return found

    def save(self, receipt: BarrierReceipt) -> None:
        try:
            save_control_file(self.closed, receipt.model_dump_json())
        except OSError as error:
            raise BarrierUnproven("The write-barrier receipt could not be saved.") from error

    def database_id(self, database: str) -> str:
        lane = self.host.read_for_move((PRODUCT, "production"))
        if not any(server.container == database for pair in lane.data_sets for server in pair.databases):
            raise BarrierUnproven("The database does not belong to the control site's production lane.")
        if any(part.state != InstanceState.STOPPED for part in lane.background_services):
            raise BarrierUnproven("A control background service is still running.")
        container = self.host.find_container(database)
        identity = container.id if container is not None else None
        if not identity:
            raise BarrierUnproven("The control database container could not be identified.")
        return identity

    def query(self, database: str, ask: Ask) -> str:
        try:
            return self.host.logins.answer(database, "Checking the control database write barrier", ask).strip()
        except ContainerHostError as error:
            raise BarrierUnproven("PostgreSQL did not confirm the control write barrier.") from error

    # The command's output also carries PostgreSQL's notices, so only one whole row counts as proof.
    def read_proof(self, database: str) -> tuple[bool, Proof, FencePosition] | None:
        try:
            return PROOF_ROW.validate_json(self.query(database, PROOF), strict=True)
        except ValidationError:
            return None

    def read_door(self) -> Door:
        try:
            return self.door()
        except OSError as error:
            raise BarrierUnproven("The NGINX sign-in door could not be checked.") from error

    def require_closed_door(self) -> None:
        if self.read_door() is not Door.RELEASE:
            raise BarrierUnproven("The NGINX sign-in door did not confirm maintenance.")

    # Only an answer that the door is open counts. A probe that cannot even find the proxy answers no.
    def is_door_open(self) -> bool:
        try:
            return self.read_door() is Door.ANSWERING
        except BarrierUnproven:
            return False

    def await_open(self, is_open: Callable[[], bool]) -> bool:
        for ask in range(OPEN_ASKS):
            if ask:
                self.host.sleep(SECONDS_BETWEEN_ASKS)
            if is_open():
                return True
        return False

    def is_open(self, database: str) -> bool:
        try:
            return self.is_door_open() and self.query(database, ALLOWS_CONNECTIONS) == "t"
        except BarrierUnproven:
            return False

    @contextmanager
    def transition(self) -> Generator[None]:
        try:
            lock = self.closed.with_name("write-barrier.lock").open("a")
        except OSError as error:
            raise BarrierUnproven("The control write barrier could not be locked.") from error
        with lock:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except OSError as error:
                raise BarrierBusy("Another operation is changing the control write barrier.") from error
            yield

    def arm(self, database: str, attempt: int | None = None) -> None:
        with self.transition():
            self._fence_database(database, attempt)

    def _fence_database(self, database: str, attempt: int | None) -> None:
        identity = self.database_id(database)
        receipt = self.receipt()
        if receipt is None:
            receipt = BarrierReceipt(generation=self.generation, database=identity)
            self.save(receipt)
        self.require_closed_door()
        if receipt.database != identity:
            raise BarrierUnproven("The control database changed while the write barrier was being set.")
        if receipt.phase == "fenced":
            self.verify(database, receipt)
            return
        if receipt.phase != "arming":
            raise BarrierUnproven("The recorded write barrier was already lifted.")
        self.query(database, FENCE)
        self.query(database, DRAIN)
        proof = self.read_proof(database)
        if proof is None or proof[0]:
            reason = "PostgreSQL did not prove a closed database without application connections, subscriptions or prepared writes."
            raise BarrierUnproven(reason)
        self.save(receipt.model_copy(update={"phase": "fenced", "proof": proof[1], "position": proof[2], "attempt": attempt}))

    def disarm(self, database: str, *, fenced_attempt: int | None = None) -> None:
        with self.transition():
            receipt = self.receipt()
            if receipt is None:
                if fenced_attempt is not None:
                    reason = "The interrupted control switch lost its write-barrier receipt."
                    raise BarrierUnproven(reason)
                return
            if fenced_attempt is not None:
                if receipt.attempt != fenced_attempt:
                    reason = "The write barrier belongs to another control release attempt."
                    raise BarrierUnproven(reason)
                self.verify(database, receipt)
                self.save(receipt.model_copy(update={"phase": "arming"}))
            elif receipt.phase != "arming" or receipt.database != self.database_id(database):
                raise BarrierUnproven("The write barrier to lift was not the unfinished one on this control database.")
            self.query(database, UNFENCE)
            try:
                self.closed.unlink()
            except OSError as error:
                raise BarrierUnproven("The unfinished write barrier could not be lifted from the sign-in door.") from error

    def verify(self, database: str, receipt: BarrierReceipt | None, *, allow_open: bool = False) -> tuple[BarrierReceipt, bool]:
        self.require_closed_door()
        reason = "The application database did not stay closed to writes after the switch."
        if receipt is None or receipt.phase != "fenced" or receipt.database != self.database_id(database) or receipt.proof is None:
            raise BarrierUnproven(reason)
        current = self.read_proof(database)
        if current is None or (current[0] and not allow_open):
            raise BarrierUnproven(reason)
        opened, proof, position = current
        if proof != receipt.proof:
            if not self.proves_restart(receipt, proof, position, opened=opened):
                raise BarrierUnproven(reason)
            receipt = receipt.model_copy(update={"proof": proof, "position": position})
        return receipt, opened

    @staticmethod
    def proves_restart(receipt: BarrierReceipt, proof: Proof, position: FencePosition, *, opened: bool) -> bool:
        saved = receipt.proof
        return (
            not opened
            and saved is not None
            and saved[1] != proof[1]
            and saved[0] == proof[0]
            and saved[2:] == proof[2:]
            and saved[3] > 0
            and receipt.position is not None
            and position.still_fenced_since(receipt.position)
        )

    def reopen_database(self, database: str, *, returning: bool) -> None:
        with self.transition():
            saved = self.receipt()
            receipt, already_open = self.verify(database, saved, allow_open=True)
            if receipt is not saved:
                self.save(receipt)
            if not already_open:
                try:
                    self.query(database, UNFENCE)
                except BarrierUnproven:
                    _, reopened = self.verify(database, receipt, allow_open=True)
                    if not reopened:
                        raise
            self.save(receipt.model_copy(update={"phase": "returning" if returning else "checked"}))

    def open_door(self, *, returned: bool) -> None:
        with self.transition():
            receipt = self.receipt()
            if receipt is None and self.is_door_open():
                return
            if receipt is None:
                raise DoorNotOpen("The sign-in door was already opened and NGINX does not answer that no release needs attention.")
            if receipt.phase != ("returning" if returned else "checked"):
                raise BarrierUnproven("The release did not finish with a verified write barrier.")
            self.require_closed_door()
            try:
                self.closed.unlink()
            except OSError as error:
                raise BarrierUnproven("The checked control site could not reopen the sign-in door.") from error
            if not self.await_open(self.is_door_open):
                raise DoorNotOpen("The sign-in door was opened and NGINX does not yet answer that no release needs attention.")
