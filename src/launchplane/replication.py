import logging
import re
import time
from collections.abc import Generator, Iterator, Set
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from io import RawIOBase
from os import dup
from socket import SHUT_RDWR, socket
from threading import Event, Timer
from typing import Final, cast

from docker import DockerClient
from docker.errors import DockerException, NotFound
from docker.models.containers import Container
from docker.utils.socket import frames_iter  # pyright: ignore[reportUnknownVariableType]
from requests import Response
from requests.exceptions import RequestException

from launchplane.backup import Snapshot
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting, command_result
from launchplane.storage import HELPER_IMAGE, Storage, storage_helper
from launchplane.zfs_clone import BACKUP, COPY_OWNER, OWNER, RESUME_GUID

TRANSFER_SECONDS: Final = 3600
RECEIVE_CLOSE_CHECKS: Final = 150
TRANSFER_LABEL: Final = "launchplane.replication"
TRANSFER_PRODUCT: Final = "launchplane.replication-product"
ERROR_LIMIT: Final = 4096
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BackupHost:
    client: DockerClient
    address: str
    storage: Storage


@dataclass(frozen=True)
class ReplicaBase:
    source: Snapshot
    replica: Snapshot


class BackupSpaceRefused(ContainerHostRefused):
    pass


@dataclass(frozen=True)
class ReceivedBackup:
    snapshot: Snapshot
    bytes_sent: int


@dataclass(frozen=True)
class TransferHost:
    client: DockerClient
    address: str
    storage: Storage
    container: str


def stop_transfer(host: BackupHost, name: str, label: str) -> None:
    with attempting("Fencing an earlier backup transfer", host.address), suppress(NotFound):
        found = host.client.containers.get(name)
        if found.labels.get(TRANSFER_LABEL) != label or found.attrs["Config"]["Image"] != HELPER_IMAGE:
            raise ContainerHostRefused("A different storage helper has the backup transfer name.")
        found.remove(force=True)


type Frames = Iterator[tuple[int, bytes]]


def frames(connection: socket) -> Frames:
    return frames_iter(connection, tty=False)  # pyright: ignore[reportUnknownVariableType]


def copy_stream(source: Frames, destination: socket) -> tuple[int, str]:
    size, error = 0, b""
    for stream, data in source:
        if stream == 1:
            destination.sendall(data)
            size += len(data)
        else:
            error = (error + data)[-ERROR_LIMIT:]
    return size, error.decode(errors="replace").strip()


def transfer_output(connection: socket) -> str:
    output = b""
    for _, data in frames(connection):
        output = (output + data)[-ERROR_LIMIT:]
    return output.decode(errors="replace").strip()


def stop_streams(*connections: socket) -> None:
    for connection in connections:
        with suppress(OSError):
            connection.shutdown(SHUT_RDWR)


@contextmanager
def exec_socket(connection: socket | RawIOBase) -> Generator[socket]:
    response = getattr(connection, "_response", None)
    with closing(response if isinstance(response, Response) else connection):
        if isinstance(connection, socket):
            yield connection
        else:
            with socket(fileno=dup(connection.fileno())) as stream:
                yield stream


def send_stream(source: TransferHost, target: TransferHost, send: list[str], receive: list[str], seconds: float) -> int:
    sender, receiver = source.client.api, target.client.api
    sending: str = sender.exec_create(source.container, send)["Id"]  # pyright: ignore[reportUnknownMemberType]
    receiving: str = receiver.exec_create(target.container, receive, stdin=True)["Id"]  # pyright: ignore[reportUnknownMemberType]
    expired = Event()
    try:
        with (
            exec_socket(cast(socket | RawIOBase, receiver.exec_start(receiving, socket=True))) as stream_in,  # pyright: ignore[reportUnknownMemberType]
            exec_socket(cast(socket | RawIOBase, sender.exec_start(sending, socket=True))) as stream_out,  # pyright: ignore[reportUnknownMemberType]
        ):

            def expire() -> None:
                expired.set()
                stop_streams(stream_out, stream_in)

            watchdog = Timer(seconds, expire)
            watchdog.start()
            try:
                size, send_error = copy_stream(frames(stream_out), stream_in)
                if expired.is_set():
                    raise TimeoutError("The backup transfer deadline expired.")
                if sender.exec_inspect(sending)["ExitCode"] != 0:  # pyright: ignore[reportUnknownMemberType]
                    raise ContainerHostRefused(f"ZFS could not send the backup: {send_error}")
                receive_error = transfer_output(stream_in)
                if expired.is_set():
                    raise TimeoutError("The backup transfer deadline expired.")
                if receiver.exec_inspect(receiving)["ExitCode"] != 0:  # pyright: ignore[reportUnknownMemberType]
                    raise ContainerHostRefused(f"ZFS could not receive the backup: {receive_error}")
                return size
            finally:
                watchdog.cancel()
                stop_streams(stream_out, stream_in)
    except DockerException, RequestException, OSError, ContainerHostRefused:
        with suppress(DockerException, RequestException, OSError):
            for _ in range(RECEIVE_CLOSE_CHECKS):
                if not receiver.exec_inspect(receiving)["Running"]:  # pyright: ignore[reportUnknownMemberType]
                    break
                time.sleep(0.1)
        raise


def resume_guid(target: Storage, token: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]+(?:-[0-9a-f]+)+", token):
        return None
    fields = target.run("zstream", "token", token)
    guid = re.search(r"^\s*toguid\s*[:=]\s*(0x[0-9a-f]+|[0-9]+)\s*$", fields, re.MULTILINE)
    return str(int(guid[1], 0)) if guid is not None else None


def receive_token(target: Storage, destination: str) -> str:
    return target.run("zfs", "get", "-H", "-o", "value", "receive_resume_token", destination).strip()


def resume_full(target: Storage, destination: str, snapshot: Snapshot) -> str:
    token = receive_token(target, destination)
    if resume_guid(target, token) != snapshot.guid:
        raise ContainerHostRefused("The interrupted receive belongs to a different backup snapshot.")
    target.run("zfs", "set", f"{RESUME_GUID}={snapshot.guid}", destination)
    return token


def abandoned_full_receives(source: Storage, target: Storage, product: str, registration: int, abandoned: Set[str]) -> None:
    inventory = target.inventory()
    complete = {name.partition("@")[0] for name in inventory if "@" in name}
    prefix = f"{target.root}/replica-{registration}-"
    incomplete = [
        item
        for item in inventory.values()
        if item.name.startswith(prefix)
        and item.name.removeprefix(prefix) in abandoned
        and "@" not in item.name
        and item.name not in complete
        and item.is_private_staging(f"{product}/production")
    ]
    if not incomplete:
        return
    known = {
        snapshot.guid
        for snapshot in source.backups(product)
        if not snapshot.received and snapshot.facts.lane == "production" and snapshot.facts.registration == registration
    }
    for item in incomplete:
        token = receive_token(target, item.name)
        guid = resume_guid(target, token)
        if guid is not None and guid not in known:
            try:
                target.run("zfs", "receive", "-A", item.name)
            except ContainerHostError:
                if item.name in target.inventory() and receive_token(target, item.name) == token:
                    raise


def completed_replica(target: Storage, name: str, snapshot: Snapshot) -> Snapshot | None:
    target.require_readable_replica(name)
    copies = target.read_backups(name)
    if not copies:
        values = target.run("zfs", "get", "-Hp", "-o", "value", f"guid,creation,{RESUME_GUID}", name).splitlines()
        if values != [snapshot.guid, str(int(snapshot.created.timestamp())), snapshot.guid]:
            return None
        target.run("zfs", "set", f"{BACKUP}={snapshot.facts.model_dump_json()}", name)
        copies = target.read_backups(name)
    if len(copies) != 1 or not snapshot.matches(copies[0]) or not target.is_private_replica(copies[0], target.inventory()):
        return None
    if copies[0].copy_owner is not None:
        return copies[0]
    target.run("zfs", "set", f"{COPY_OWNER}={snapshot.facts.product}/testing", name)
    copies = target.read_backups(name)
    return (
        copies[0]
        if len(copies) == 1
        and copies[0].copy_owner == f"{snapshot.facts.product}/testing"
        and snapshot.matches(copies[0])
        and target.is_private_replica(copies[0], target.inventory())
        else None
    )


def transfer_label(source: BackupHost, target: BackupHost, snapshot: Snapshot, destination: str) -> str:
    return sha256(f"{source.address}\n{snapshot.guid}\n{target.address}\n{destination}".encode()).hexdigest()


def run_in_helper(helper: Container, address: str, *args: str) -> str:
    with attempting(f"Running {args[0]} on the backup storage", address):
        result = command_result(helper, list(args))
        if not result.succeeded:
            raise ContainerHostRefused(f"Backup storage could not complete {args[0]}: {result.output}")
        return result.output.strip()


@contextmanager
def prepare_host(host: BackupHost, name: str, label: str, product: str) -> Generator[TransferHost]:
    stop_transfer(host, name, label)
    with (
        attempting("Preparing a backup transfer", host.address),
        storage_helper(
            host.client,
            ["sleep", str(TRANSFER_SECONDS)],
            reading=False,
            name=name,
            labels={TRANSFER_LABEL: label, TRANSFER_PRODUCT: product},
            read_only_mount=True,
        ) as helper,
    ):
        helper.start()
        container = helper.id
        if container is None:
            raise ContainerHostError("Docker did not identify the backup transfer helper.")
        storage = replace(host.storage, run=partial(run_in_helper, helper, host.address))
        yield TransferHost(host.client, host.address, storage, container)


@contextmanager
def transfer_hosts(
    source: BackupHost, target: BackupHost, snapshot: Snapshot, destination: str
) -> Generator[tuple[TransferHost, TransferHost]]:
    label = transfer_label(source, target, snapshot, destination)
    with ThreadPoolExecutor(max_workers=2) as pair, ExitStack() as sending, ExitStack() as receiving:
        sender = pair.submit(sending.enter_context, prepare_host(source, f"lp-send-{label[:24]}", label, snapshot.facts.product))
        receiver = pair.submit(
            receiving.enter_context, prepare_host(target, f"lp-receive-{label[:24]}", label, snapshot.facts.product)
        )
        wait((sender, receiver))
        try:
            yield sender.result(), receiver.result()
        finally:
            closed = (pair.submit(sending.close), pair.submit(receiving.close))
            wait(closed)
            for helper in closed:
                helper.result()


def transfer(
    source: TransferHost,
    target: TransferHost,
    snapshot: Snapshot,
    destination: str,
    base: ReplicaBase | None,
    seconds: float,
    *,
    resume: str | None = None,
) -> int:
    if base and (
        not base.source.matches(base.replica)
        or base.replica.facts.product != snapshot.facts.product
        or base.replica.name.partition("@")[0] != destination
        or not base.replica.matches(target.storage.read_backup(base.replica.name))
    ):
        raise ContainerHostRefused("The incremental backup base could not be verified on both hosts.")
    if base:
        target.storage.require_readable_replica(base.replica.name)
    send = (
        ["zfs", "send", "-t", resume]
        if resume
        else ["zfs", "send", "-p", *(["-i", base.source.name] if base else []), snapshot.name]
    )
    require_transfer_room(source.storage, target.storage, send, destination)
    owner = f"{snapshot.facts.product}/{snapshot.facts.lane}"
    receive = [
        "zfs",
        "receive",
        "-u",
        *(["-s"] if base is None else []),
        "-o",
        "canmount=off",
        "-o",
        "mountpoint=none",
        "-o",
        f"{OWNER}={owner}",
        "-o",
        f"{COPY_OWNER}={snapshot.facts.product}/testing",
        destination,
    ]
    try:
        return send_stream(source, target, send, receive, seconds)
    except (DockerException, RequestException, OSError) as error:
        raise ContainerHostError(f"Backup transfer to {target.address} did not complete: {error}") from error


def require_transfer_room(source: Storage, target: Storage, send: list[str], destination: str) -> None:
    estimate = source.run(*send[:2], "-nP", *send[2:])
    sizes = [line.split()[-1] for line in estimate.splitlines() if line.startswith("size\t")]
    if not sizes:
        raise ContainerHostRefused("Storage could not estimate how much data the backup send needs.")
    target_data = destination if destination in target.inventory() else target.root
    available = target.run("zfs", "get", "-Hp", "-o", "value", "available", target_data)
    if not sizes[-1].isdecimal() or not available.isdecimal():
        raise ContainerHostRefused("Storage could not verify the free space for the backup send.")
    if int(sizes[-1]) > int(available):
        raise BackupSpaceRefused("Testing storage does not have enough free space to receive this backup.")


def verify_source(storage: Storage, snapshot: Snapshot, base: ReplicaBase | None) -> None:
    names = (snapshot.name, base.source.name) if base else (snapshot.name,)
    generations = {name: storage.backup_generation(name) for name in names}
    actual = {
        each.name: each
        for each in storage.read_backups(*names)
        if not each.received and each.facts.generation == generations.get(each.name)
    }
    if snapshot.name not in actual or not snapshot.matches(actual[snapshot.name]):
        raise ContainerHostRefused("The source no longer has the requested backup snapshot.")
    if base and (base.source.name not in actual or not base.source.matches(actual[base.source.name])):
        raise ContainerHostRefused("The incremental backup base could not be verified on both hosts.")


def replicate(
    source: BackupHost,
    target: BackupHost,
    snapshot: Snapshot,
    replica: str,
    *,
    base: ReplicaBase | None = None,
    seconds: float = TRANSFER_SECONDS,
) -> ReceivedBackup:
    if source.address == target.address:
        raise ContainerHostRefused("A backup replica must be on a different host.")
    destination = target.storage.name(replica)
    started = time.monotonic()
    with transfer_hosts(source, target, snapshot, destination) as (sender, receiver):
        received = receive_backup(sender, receiver, snapshot, destination, base, seconds)
    _logger.info(
        "Verified %s backup %s after transferring %d bytes in %.2f seconds.",
        "incremental" if base else "full",
        snapshot.facts.generation,
        received.bytes_sent,
        time.monotonic() - started,
    )
    return received


def receive_backup(
    source: TransferHost, target: TransferHost, snapshot: Snapshot, destination: str, base: ReplicaBase | None, seconds: float
) -> ReceivedBackup:
    verify_replication_source(source.storage, target.storage, snapshot, destination, base)
    name = f"{destination}@{snapshot.facts.generation}"
    inventory = target.storage.inventory()
    if destination in inventory and not inventory[destination].is_private_staging(f"{snapshot.facts.product}/production"):
        raise ContainerHostRefused("The backup destination is not private staging.")
    if name in inventory:
        if completed := completed_replica(target.storage, name, snapshot):
            return ReceivedBackup(completed, 0)
        raise ContainerHostRefused("The replica already has a different snapshot under this name.")
    resume = None
    if destination in inventory and base is None:
        resume = resume_full(target.storage, destination, snapshot)
    if destination not in inventory and base is not None:
        raise ContainerHostRefused("The destination does not match the requested incremental or full backup.")
    size = transfer(source, target, snapshot, destination, base, seconds, resume=resume)
    completed = completed_replica(target.storage, name, snapshot)
    if completed is None:
        raise ContainerHostRefused("The completed replica does not match the source snapshot.")
    return ReceivedBackup(completed, size)


def verify_replication_source(
    source: Storage, target: Storage, snapshot: Snapshot, destination: str, base: ReplicaBase | None
) -> None:
    try:
        verify_source(source, snapshot, base)
    except ContainerHostRefused:
        if base is None and not any(entry.guid == snapshot.guid for entry in source.backups(snapshot.facts.product)):
            item = target.inventory().get(destination)
            if (
                item
                and item.mounted == "no"
                and item.owner == f"{snapshot.facts.product}/{snapshot.facts.lane}"
                and (resume_guid(target, receive_token(target, destination)) == snapshot.guid)
            ):
                target.run("zfs", "receive", "-A", destination)
        raise
