import asyncio
import logging
import re
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256

from aiodocker import DockerError
from aiodocker.containers import DockerContainer
from aiodocker.stream import Stream
from aiohttp import ClientError
from docker import DockerClient
from docker.errors import NotFound
from docker.models.containers import Container

from launchplane.backup import Snapshot
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting, command_result
from launchplane.host_images import async_client
from launchplane.storage import HELPER_IMAGE, Storage, storage_helper
from launchplane.zfs_clone import BACKUP, OWNER, RESUME_GUID

TRANSFER_SECONDS = 3600
RECEIVE_CLOSE_CHECKS = 150
TRANSFER_LABEL = "launchplane.replication"
ERROR_LIMIT = 4096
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


async def transfer_output(stream: Stream) -> str:
    output = b""
    while (message := await stream.read_out()) is not None:
        output = (output + message.data)[-ERROR_LIMIT:]
    return output.decode(errors="replace").strip()


async def copy_stream(source: Stream, destination: Stream) -> tuple[int, str]:
    size, error = 0, b""
    while (message := await source.read_out()) is not None:
        if message.stream == 1:
            await destination.write_in(message.data)
            size += len(message.data)
        else:
            error = (error + message.data)[-ERROR_LIMIT:]
    return size, error.decode(errors="replace").strip()


async def send_stream(
    sender: DockerContainer, receiver: DockerContainer, send: list[str], receive: list[str], seconds: float
) -> int:
    sending, receiving = await asyncio.gather(
        sender.exec(send, stdout=True, stderr=True), receiver.exec(receive, stdin=True, stdout=True, stderr=True)
    )
    try:
        async with asyncio.timeout(seconds), receiving.start() as stream_in, sending.start() as stream_out:
            report = asyncio.create_task(transfer_output(stream_in))
            try:
                size, send_error = await copy_stream(stream_out, stream_in)
                if (await sending.inspect())["ExitCode"] != 0:
                    raise ContainerHostRefused(f"ZFS could not send the backup: {send_error}")
                receive_error = await report
                if (await receiving.inspect())["ExitCode"] != 0:
                    raise ContainerHostRefused(f"ZFS could not receive the backup: {receive_error}")
                return size
            finally:
                if not report.done():
                    report.cancel()
                    with suppress(asyncio.CancelledError):
                        await report
    except ClientError, DockerError, OSError, ContainerHostRefused:
        with suppress(ClientError, DockerError, OSError):
            for _ in range(RECEIVE_CLOSE_CHECKS):
                if not (await receiving.inspect())["Running"]:
                    break
                await asyncio.sleep(0.1)
        raise


async def transfer_between(source: TransferHost, target: TransferHost, send: list[str], receive: list[str], seconds: float) -> int:
    async with async_client(source.client) as sending, async_client(target.client) as receiving:
        source_helper = sending.containers.container(source.container)  # pyright: ignore[reportUnknownMemberType]
        target_helper = receiving.containers.container(target.container)  # pyright: ignore[reportUnknownMemberType]
        return await send_stream(source_helper, target_helper, send, receive, seconds)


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


def abandoned_full_receives(source: Storage, target: Storage, product: str, registration: int | None) -> None:
    inventory = target.inventory()
    complete = {name.partition("@")[0] for name in inventory if "@" in name}
    prefix = f"{target.root}/replica-{registration}-"
    incomplete = [
        item
        for item in inventory.values()
        if item.name.startswith(prefix)
        and "@" not in item.name
        and item.name not in complete
        and item.owner == f"{product}/production"
        and item.mounted == "no"
    ]
    if not incomplete:
        return
    known = {snapshot.guid for snapshot in source.backups(product)}
    for item in incomplete:
        token = receive_token(target, item.name)
        guid = resume_guid(target, token)
        if guid is not None and guid not in known:
            target.run("zfs", "receive", "-A", item.name)


def completed_replica(target: Storage, name: str, snapshot: Snapshot) -> Snapshot | None:
    target.require_readable_replica(name)
    copies = target.read_backups(name)
    if not copies:
        values = target.run("zfs", "get", "-Hp", "-o", "value", f"guid,creation,{RESUME_GUID}", name).splitlines()
        if values != [snapshot.guid, str(int(snapshot.created.timestamp())), snapshot.guid]:
            return None
        target.run("zfs", "set", f"{BACKUP}={snapshot.facts.model_dump_json()}", name)
        copies = target.read_backups(name)
    return copies[0] if len(copies) == 1 and copies[0].received and snapshot.matches(copies[0]) else None


def transfer_label(source: BackupHost, target: BackupHost, snapshot: Snapshot, destination: str) -> str:
    return sha256(f"{source.address}\n{snapshot.guid}\n{target.address}\n{destination}".encode()).hexdigest()


def run_in_helper(helper: Container, address: str, *args: str) -> str:
    with attempting(f"Running {args[0]} on the backup storage", address):
        result = command_result(helper, list(args))
        if not result.succeeded:
            raise ContainerHostRefused(f"Backup storage could not complete {args[0]}: {result.output}")
        return result.output.strip()


@contextmanager
def prepare_host(host: BackupHost, name: str, label: str) -> Generator[TransferHost]:
    stop_transfer(host, name, label)
    with (
        attempting("Preparing a backup transfer", host.address),
        storage_helper(
            host.client,
            ["sleep", str(TRANSFER_SECONDS)],
            reading=False,
            name=name,
            labels={TRANSFER_LABEL: label},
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
        sender = pair.submit(sending.enter_context, prepare_host(source, f"lp-send-{label[:24]}", label))
        receiver = pair.submit(receiving.enter_context, prepare_host(target, f"lp-receive-{label[:24]}", label))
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
        destination,
    ]
    try:
        return asyncio.run(transfer_between(source, target, send, receive, seconds))
    except (ClientError, DockerError, OSError) as error:
        raise ContainerHostError(f"Backup transfer to {target.address} did not complete: {error}") from error


def verify_source(storage: Storage, snapshot: Snapshot, base: ReplicaBase | None) -> None:
    names = (snapshot.name, base.source.name) if base else (snapshot.name,)
    generations = {name: storage.backup_generation(name) for name in names}
    actual = {each.name: each for each in storage.read_backups(*names) if each.facts.generation == generations.get(each.name)}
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
    if name in inventory:
        if inventory[destination].mounted == "no" and (completed := completed_replica(target.storage, name, snapshot)):
            return ReceivedBackup(completed, 0)
        raise ContainerHostRefused("The replica already has a different snapshot under this name.")
    resume = None
    if destination in inventory and base is None:
        if inventory[destination].mounted != "no":
            raise ContainerHostRefused("The interrupted backup destination is not private.")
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
