import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256

from aiodocker import DockerError
from aiodocker.containers import DockerContainer
from aiodocker.stream import Stream
from aiohttp import ClientError
from docker import DockerClient
from docker.errors import NotFound

from launchplane.backup import Snapshot
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting
from launchplane.host_images import async_client
from launchplane.storage import HELPER_IMAGE, Storage, storage_helper
from launchplane.zfs_clone import OWNER

TRANSFER_SECONDS = 3600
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
    async with asyncio.timeout(seconds):
        sending = await sender.exec(send, stdout=True, stderr=True)
        receiving = await receiver.exec(receive, stdin=True, stdout=True, stderr=True)
        async with receiving.start() as stream_in, sending.start() as stream_out:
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


async def transfer_between(
    source: BackupHost, target: BackupHost, sender: str, receiver: str, send: list[str], receive: list[str], seconds: float
) -> int:
    async with async_client(source.client) as sending, async_client(target.client) as receiving:
        source_helper = sending.containers.container(sender)  # pyright: ignore[reportUnknownMemberType]
        target_helper = receiving.containers.container(receiver)  # pyright: ignore[reportUnknownMemberType]
        return await send_stream(source_helper, target_helper, send, receive, seconds)


def transfer(
    source: BackupHost, target: BackupHost, snapshot: Snapshot, destination: str, base: ReplicaBase | None, seconds: float
) -> int:
    if base and (
        not base.source.matches(base.replica)
        or base.replica.facts.product != snapshot.facts.product
        or base.replica.name.partition("@")[0] != destination
        or not base.replica.matches(target.storage.read_backup(base.replica.name))
        or not base.source.matches(source.storage.read_backup(base.source.name))
    ):
        raise ContainerHostRefused("The incremental backup base could not be verified on both hosts.")
    send = ["zfs", "send", "-p", *(["-i", base.source.name] if base else []), snapshot.name]
    owner = f"{snapshot.facts.product}/{snapshot.facts.lane}"
    receive = ["zfs", "receive", "-u", "-o", "canmount=off", "-o", "mountpoint=none", "-o", f"{OWNER}={owner}", destination]
    label = sha256(f"{source.address}\n{snapshot.guid}\n{target.address}\n{destination}".encode()).hexdigest()
    sender, receiver = f"lp-send-{label[:24]}", f"lp-receive-{label[:24]}"
    labels = {TRANSFER_LABEL: label}
    stop_transfer(source, sender, label)
    stop_transfer(target, receiver, label)
    idle = ["sleep", str(TRANSFER_SECONDS)]
    with (
        attempting("Transferring a backup snapshot", target.address),
        storage_helper(source.client, idle, reading=False, name=sender, labels=labels, with_mount=False) as out,
        storage_helper(target.client, idle, reading=False, name=receiver, labels=labels, with_mount=False) as incoming,
    ):
        out.start()
        incoming.start()
        sender_id, receiver_id = out.id, incoming.id
        if sender_id is None or receiver_id is None:
            raise ContainerHostError("Docker did not identify both backup transfer helpers.")
        try:
            return asyncio.run(transfer_between(source, target, sender_id, receiver_id, send, receive, seconds))
        except (ClientError, DockerError, OSError) as error:
            raise ContainerHostError(f"Backup transfer to {target.address} did not complete: {error}") from error


def replicate(
    source: BackupHost,
    target: BackupHost,
    snapshot: Snapshot,
    replica: str,
    *,
    base: ReplicaBase | None = None,
    seconds: float = TRANSFER_SECONDS,
) -> int:
    if source.address == target.address:
        raise ContainerHostRefused("A backup replica must be on a different host.")
    if not snapshot.matches(source.storage.read_backup(snapshot.name)):
        raise ContainerHostRefused("The source no longer has the requested backup snapshot.")
    destination = target.storage.name(replica)
    name = f"{destination}@{snapshot.facts.generation}"
    inventory = target.storage.inventory()
    if name in inventory:
        if snapshot.matches(target.storage.read_backup(name)):
            return 0
        raise ContainerHostRefused("The replica already has a different snapshot under this name.")
    if (destination in inventory) != (base is not None):
        raise ContainerHostRefused("The destination does not match the requested incremental or full backup.")
    started = time.monotonic()
    size = transfer(source, target, snapshot, destination, base, seconds)
    if not snapshot.matches(target.storage.read_backup(name)):
        raise ContainerHostRefused("The completed replica does not match the source snapshot.")
    _logger.info(
        "Verified %s backup %s after transferring %d bytes in %.2f seconds.",
        "incremental" if base else "full",
        snapshot.facts.generation,
        size,
        time.monotonic() - started,
    )
    return size
