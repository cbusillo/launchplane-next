import io
import re
import tarfile
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath
from typing import override

from docker.errors import DockerException
from pydantic import TypeAdapter

from launchplane.act import Decide, InstanceHost, Lanes, ProductReader, Proxy, Stopped, Take, fresh_names
from launchplane.container_host import BOT_CHECKPOINT, ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.guest_backup import GuestBinding
from launchplane.instance import BOT_STATE, LaneBuild, RunningInstance
from launchplane.product import Product
from launchplane.steps import FreshNames, MoveResult
from launchplane.telling import Witness


class Rehearsal(Lanes):
    def __init__(
        self,
        host: InstanceHost,
        proxy: Proxy,
        read_product: ProductReader,
        peer: Lanes,
        transfer: Callable[[InstanceHost, InstanceHost], None],
        *,
        name_fresh: Callable[[LaneBuild], FreshNames] = fresh_names,
    ) -> None:
        super().__init__(host, proxy, read_product, name_fresh=name_fresh)
        self.peer = peer
        self.transfer = transfer
        self.displaced: RunningInstance | None = None

    @override
    def settle_move(
        self, target: LaneBuild, product: Product, decide: Decide[MoveResult], take: Take, witness: Witness
    ) -> MoveResult:
        if self.peer.writer(target.product) and self.writer(target.product):
            raise Stopped("Both rehearsal guests report a writer. Check the two lanes before continuing.")
        return super().settle_move(target, product, decide, take, witness)

    @override
    def pause_writer(self, name: str, lane: str, by: Witness) -> RunningInstance | None:
        remote = self.peer.writer(name)
        if remote is None:
            return super().pause_writer(name, lane, by)
        if self.writer(name):
            raise Stopped("Both rehearsal guests report a writer. Check the two lanes before continuing.")
        by.hold()
        self.peer.host.stop_part(remote.container, by)
        if self.peer.writer(name) or self.writer(name):
            raise Stopped("The earlier bot did not stop. The next guest was left alone.")
        by.tell(f"Confirmed {remote.container} stopped on the other rehearsal guest", None)
        by.hold()
        try:
            self.transfer(self.peer.host, self.host)
        except Stopped, ContainerHostError:
            self.peer.resume_writer(remote, self.read_product(name), by)
            raise
        self.displaced = remote
        by.hold()
        if self.peer.writer(name) or self.writer(name):
            raise Stopped("A bot started during the rehearsal handoff. Check the active lane.")
        return remote

    @override
    def resume_writer(self, previous: RunningInstance, product: Product, by: Witness) -> None:
        if previous != self.displaced:
            super().resume_writer(previous, product, by)
            return
        by.hold()
        if self.writer(previous.product) or self.peer.writer(previous.product):
            raise Stopped("A rehearsal bot is still running. Recovery cannot start another writer.")
        self.transfer(self.host, self.peer.host)
        self.peer.resume_writer(previous, product, by)


def verify_pair(product: str, testing: ContainerHost, release: ContainerHost, binding: GuestBinding) -> None:
    if not re.fullmatch(r"lp-journey-[a-z0-9-]{8,19}", product) or not 300 <= binding.vmid < 400:
        raise Stopped("Use an isolated Journey product and its throwaway release guest.")
    expected = f"lp-tb{binding.vmid - 1}-{product}-host"
    if binding.hostname != expected:
        raise Stopped("The release guest name does not match this rehearsal.")
    hosts = [TypeAdapter(dict[str, object]).validate_python(host.system_information()) for host in (testing, release)]
    first, second = hosts
    if not (first.get("ID") and second.get("ID") and first["ID"] != second["ID"] and second.get("Name") == expected):
        raise Stopped("Confirm the separate Docker hosts for this rehearsal.")
    match = re.fullmatch(r"lp-tb(3[0-9][02468])-host", str(first.get("Name")))
    if not match:
        raise Stopped("Testing is not on the paired scratch guest.")
    guest = release.open_guest_backup()
    if not guest or guest.vmid != binding.vmid:
        raise Stopped("The rehearsal needs the attached release guest's checked backup binding.")
    for number, host in ((int(match[1]) + 1, first), (binding.vmid, second)):
        config = TypeAdapter(dict[str, object]).validate_python(guest.ask("GET", f"{guest.node}/lxc/{number}/config"))
        if config.get("hostname") != host["Name"] or "lp-throwaway" not in str(config.get("tags", "")).split(";"):
            raise Stopped("Confirm the throwaway tag and identity of both guests.")
    release.rehearsal_release = product


def bot_state(chunks: Iterator[bytes]) -> bytes:
    content = io.BytesIO()
    for chunk in chunks:
        if content.tell() + len(chunk) > 32 * 1024 * 1024:
            raise Stopped("The bot state is too large for an in-memory handoff. The original was kept.")
        content.write(chunk)
    content.seek(0)
    with tarfile.open(fileobj=content, mode="r:") as archive:
        checkpoint = False
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                raise Stopped("The rehearsal volume contains a link or unsupported entry. The original was kept.")
            if path == PurePosixPath(BOT_CHECKPOINT.name) and member.isfile():
                checkpoint = member.size > 0
    if not checkpoint:
        raise Stopped("The stopped bot did not save a session. No other guest was started.")
    return content.getvalue()


def transfer_state(product: str, source: InstanceHost, target: InstanceHost) -> None:
    if not isinstance(source, ContainerHost) or not isinstance(target, ContainerHost):
        raise Stopped("Both Docker hosts must be available before moving a bot.")
    try:
        previous = source.bot_volume(product, source.rehearsal_inputs(product))
        destination = target.bot_volume(product, target.rehearsal_inputs(product))
        with source.bot_files(previous) as reader:
            chunks, _ = reader.get_archive(f"{BOT_STATE}/.")  # pyright: ignore[reportUnknownMemberType]
            saved = bot_state(chunks)
        with target.bot_files(destination, writing=True) as writer:
            if not writer.put_archive(BOT_STATE, saved):  # pyright: ignore[reportUnknownMemberType]
                raise Stopped("Docker refused the saved bot state. The original was kept.")
    except DockerException, tarfile.TarError, OSError:
        raise Stopped("The saved bot state could not be transferred. The original was kept.") from None
