import hashlib
import io
import re
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from stat import S_ISDIR
from typing import Protocol, override

from docker.errors import DockerException, NotFound
from pydantic import TypeAdapter

from launchplane.act import Decide, InstanceHost, Lanes, OutsideWriterWaiting, ProductReader, Proxy, Stopped, Take, fresh_names
from launchplane.container_host import BOT_CHECKPOINT, BOT_STATE_ARCHIVE, ContainerHost
from launchplane.docker_answers import ContainerHostError, attempting, tar_of
from launchplane.guest_backup import GuestBinding
from launchplane.instance import BOT_STATE, InstanceState, LaneBuild, RunningInstance, rehearsal_volume
from launchplane.product import Product
from launchplane.steps import FreshNames, MoveResult
from launchplane.telling import OUTSIDE_PLACED, OUTSIDE_READY, STATE_RETURNED, STATE_SENT, Witness


class Transfer(Protocol):
    def __call__(self, source: InstanceHost, target: InstanceHost, /, *, returning: bool = False) -> None: ...


class Rehearsal(Lanes):
    def __init__(
        self,
        host: InstanceHost,
        proxy: Proxy,
        read_product: ProductReader,
        peer: Lanes,
        transfer: Transfer,
        *,
        name_fresh: Callable[[LaneBuild], FreshNames] = fresh_names,
    ) -> None:
        super().__init__(host, proxy, read_product, name_fresh=name_fresh)
        self.peer = peer
        self.transfer = transfer
        self.displaced: RunningInstance | None = None
        self.sent = False

    @staticmethod
    @override
    def shares_bot_state(source: str | None, target: str) -> bool:
        return True

    @override
    def settle_move(
        self, target: LaneBuild, product: Product, decide: Decide[MoveResult], take: Take, witness: Witness
    ) -> MoveResult:
        if self.peer.writer(target.product) and self.writer(target.product):
            raise Stopped("Both rehearsal guests report a writer. Check the two lanes before continuing.")
        return super().settle_move(target, product, decide, take, witness)

    @override
    def previous_writer(self, name: str, by: Witness) -> RunningInstance | None:
        self.displaced = self.peer.previous_writer(name, by)
        self.sent = by.state_sent
        return self.displaced or super().previous_writer(name, by)

    @override
    def pause_writer(self, name: str, lane: str, by: Witness) -> RunningInstance | None:
        active = self.peer.writer(name)
        if not active and self.sent:
            return super().pause_writer(name, lane, by)
        remote = active or self.displaced
        if remote is None:
            current = super().pause_writer(name, lane, by)
            if not current:
                by.hold()
                check_idle_state(name, self.peer.host, self.host)
            return current
        if (
            remote.lane == "production"
            and lane != "production"
            and not (isinstance(self.peer.host, ContainerHost) and self.peer.host.rehearsal_release == name)
        ):
            raise Stopped("Testing cannot interrupt a production writer outside its verified throwaway guest.")
        if self.writer(name):
            raise Stopped("Both rehearsal guests report a writer. Check the two lanes before continuing.")
        by.hold()
        if remote.state != InstanceState.STOPPED:
            self.peer.host.stop_part(remote.container, by)
        if self.peer.writer(name) or self.writer(name):
            raise Stopped("The earlier bot did not stop. The next guest was left alone.")
        by.tell(f"Confirmed {remote.container} stopped on the other rehearsal guest", None)
        by.hold()
        try:
            self.transfer(self.peer.host, self.host)
        except Stopped, ContainerHostError:
            self.displaced = None
            self.peer.resume_writer(remote, self.read_product(name), by)
            raise
        # After a start the peer is stale, even if the new writer has already exited.
        by.tell(STATE_SENT, None)
        self.sent = True
        self.displaced = remote
        by.hold()
        if self.peer.writer(name) or self.writer(name):
            raise Stopped("A bot started during the rehearsal handoff. Check the active lane.")
        return remote

    @override
    def resume_writer(self, previous: RunningInstance, product: Product, by: Witness) -> None:
        if self.peer.writer(previous.product):
            raise Stopped("Another guest is already serving. Recovery cannot start another writer.")
        if previous != self.displaced:
            super().resume_writer(previous, product, by)
            return
        by.hold()
        if self.writer(previous.product):
            raise Stopped("A rehearsal bot is still running. Recovery cannot start another writer.")
        stopped = previous.model_copy(update={"state": InstanceState.STOPPED})
        if stopped not in self.peer.host.read_for_move(previous.product, storage=False).instances:
            raise Stopped("The previous bot changed before recovery. Check its identity.")
        if self.sent:
            self.transfer(self.host, self.peer.host, returning=True)
            by.tell(STATE_RETURNED, None)
            self.sent = False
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
    scratch = first.get("Name")
    match = re.fullmatch(r"lp-tb(3[0-9][02468])-host", scratch) if isinstance(scratch, str) else None
    if not match:
        raise Stopped("Testing is not on the paired scratch guest.")
    guest = release.open_guest_backup()
    if not guest or guest.vmid != binding.vmid:
        raise Stopped("The rehearsal needs the attached release guest's checked backup binding.")
    for number, host in ((int(match[1]) + 1, first), (binding.vmid, second)):
        config = TypeAdapter(dict[str, object]).validate_python(guest.ask("GET", f"{guest.node}/lxc/{number}/config"))
        tags = config.get("tags")
        if config.get("hostname") != host["Name"] or not isinstance(tags, str) or "lp-throwaway" not in tags.split(";"):
            raise Stopped("Confirm the throwaway tag and identity of both guests.")
    release.rehearsal_release = product


def bot_state(chunks: Iterator[bytes], *, require_checkpoint: bool = True) -> bytes:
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
                raise Stopped("The bot state contains a link or unsupported entry. The original was kept.")
            if path == PurePosixPath(BOT_CHECKPOINT.name) and member.isfile():
                checkpoint = member.size > 0
    if require_checkpoint and not checkpoint:
        raise Stopped("The stopped bot did not save a session. No other guest was started.")
    return content.getvalue()


def contents(archive: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        result: dict[str, bytes] = {}
        for member in members:
            if member.isfile() and (data := members.extractfile(member)):
                result[str(PurePosixPath(member.name))] = data.read()
        return result


def read_state(product: str, host: ContainerHost, *, require_checkpoint: bool = True) -> bytes:
    volume = host.bot_volume(product, host.rehearsal_inputs(product))
    with host.bot_files(volume) as reader:
        chunks, _ = reader.get_archive(f"{BOT_STATE}/.")  # pyright: ignore[reportUnknownMemberType]
        return bot_state(chunks, require_checkpoint=require_checkpoint)


def check_idle_state(product: str, peer: InstanceHost, target: InstanceHost) -> None:
    if not isinstance(peer, ContainerHost) or not isinstance(target, ContainerHost):
        raise Stopped("Confirm both Docker hosts before restarting a rehearsal.")
    try:
        try:
            peer.client.volumes.get(rehearsal_volume(product))
        except NotFound:
            return
        files = contents(read_state(product, peer, require_checkpoint=False))
        if files and files != contents(read_state(product, target, require_checkpoint=False)):
            raise Stopped("Both bots stopped with different state. Keep both volumes and use a fresh rehearsal bed.")
    except DockerException, tarfile.TarError, OSError:
        raise Stopped("Cannot compare the stopped bots. Both copies were left alone.") from None


def transfer_state(product: str, source: InstanceHost, target: InstanceHost, *, returning: bool = False) -> None:
    if not isinstance(source, ContainerHost) or not isinstance(target, ContainerHost):
        raise Stopped("Both Docker hosts must be available before moving a bot.")
    try:
        saved = read_state(product, source, require_checkpoint=not returning)
        destination = target.bot_volume(product, target.rehearsal_inputs(product))
        with target.bot_files(destination, writing=True, replacing=returning) as writer:
            before, _ = writer.get_archive(f"{BOT_STATE}/.")  # pyright: ignore[reportUnknownMemberType]
            files = contents(saved)
            previous = contents(bot_state(before, require_checkpoint=False))
            if returning:
                staged = tar_of(BOT_STATE_ARCHIVE.name, saved, mode=0o600)
                if not writer.put_archive(str(BOT_STATE_ARCHIVE.parent), staged):  # pyright: ignore[reportUnknownMemberType]
                    raise Stopped("Docker refused to stage the current rehearsal state. Both copies were kept.")
                writer.start()
                if writer.wait(timeout=30)["StatusCode"]:  # pyright: ignore[reportUnknownMemberType]
                    raise Stopped("Docker could not replace the earlier rehearsal copy. The current state was kept.")
            elif previous.keys() - files.keys():
                raise Stopped("The destination has additional files. Both copies were kept unchanged.")
            elif not writer.put_archive(BOT_STATE, saved):  # pyright: ignore[reportUnknownMemberType]
                raise Stopped("Docker refused the saved bot state. The original was kept.")
            after, _ = writer.get_archive(f"{BOT_STATE}/.")  # pyright: ignore[reportUnknownMemberType]
            if files != contents(bot_state(after, require_checkpoint=not returning)):
                raise Stopped("The destination has different bot files. The original was kept.")
    except DockerException, tarfile.TarError, OSError:
        raise Stopped("The saved bot state could not be transferred. The original was kept.") from None


# The operator stops the outside writer only after the ready notice, then renames a complete `stopped` folder into place:
# `state.tar` from the stopped writer and `SHA256SUMS` read from its snapshot. What this request already announced and
# placed is read from its own record. Files an earlier attempt left are kept only when they equal that new snapshot.
def take_outside_state(folder: Path, host: ContainerHost, target: LaneBuild, by: Witness) -> None:
    if by.outside_placed:
        return
    try:
        with attempting("Placing the outside writer's state", host.address):
            private = host.bot_inputs(target)
            volume = host.bot_volume(target.product, private, production=host.uses_production_inputs(target.product, target.lane))
            earlier = volume_files(host, volume)
            archive, manifest = stopped_files(folder / "stopped", by, earlier=bool(earlier))
            if not earlier:
                place_outside_state(archive, manifest, host, volume)
            elif digests(earlier) != manifest:
                raise OutsideWriterWaiting(
                    f"The production bot state volume {volume} holds files that differ from the stopped folder. "
                    "Nothing was started. Remove that volume on the host to continue."
                )
    except tarfile.TarError:
        raise Stopped("The production bot state volume could not be read as an archive. Nothing was started.") from None
    except OSError:
        raise ContainerHostError("Could not read the outside writer's state from scratch. Launchplane will retry.") from None
    if by.cancel_asked():
        raise Stopped("The release was cancelled after the outside writer's files were checked. Nothing was started.")
    by.tell(OUTSIDE_PLACED, None)


def stopped_files(stopped: Path, by: Witness, *, earlier: bool) -> tuple[bytes, dict[str, str]]:
    if by.cancel_asked():
        raise Stopped("The release was cancelled while waiting for the outside writer. Nothing was started.")
    found = folder_state(stopped)
    if not by.outside_ready:
        if found is not None:
            raise OutsideWriterWaiting(
                "The stopped folder was there before Launchplane was ready. Remove only that folder and keep outside-writer. "
                "After the ready notice, stop the writer and make a new stopped folder from its final state."
            )
        by.tell(OUTSIDE_READY, None)
    if not found:
        if found is not None:
            raise slip("stopped must be a folder the worker can open.")
        by.hold()
        if earlier:
            raise OutsideWriterWaiting(
                "Waiting for the outside writer to stop and for the host operator to place its files. The production bot "
                "state already holds files. They are kept only if they match the new stopped folder exactly."
            )
        raise OutsideWriterWaiting()
    return outside_files(stopped)


# Path.exists and Path.is_dir read a folder the worker cannot open as empty, which would give the notice and wait silently.
# A link is not the operator's folder: its target may exist only on the host.
def folder_state(path: Path) -> bool | None:
    try:
        return S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise OutsideWriterWaiting(
            f"The worker cannot open the {path.parent.name} folder ({error.strerror}). Let the worker read and open it. "
            "Nothing was started."
        ) from None


def place_outside_state(archive: bytes, manifest: dict[str, str], host: ContainerHost, volume: str) -> None:
    with host.bot_files(volume, writing=True) as writer:
        if not writer.put_archive(BOT_STATE, archive):  # pyright: ignore[reportUnknownMemberType]
            raise Stopped("Docker refused the outside writer's files. Nothing was started.")
    if digests(volume_files(host, volume)) != manifest:
        raise Stopped("The production bot's files do not match the outside writer's snapshot. Nothing was started.")


def volume_files(host: ContainerHost, volume: str) -> dict[str, bytes]:
    with host.bot_files(volume) as reader:
        chunks, _ = reader.get_archive(f"{BOT_STATE}/.")  # pyright: ignore[reportUnknownMemberType]
        return contents(bot_state(chunks, require_checkpoint=False))


# Nothing is placed while the stopped folder is wrong, so each slip waits for the operator to fix the folder in place.
def outside_files(stopped: Path) -> tuple[bytes, dict[str, str]]:
    archive, lines = stopped_contents(stopped)
    manifest = manifest_of(lines)
    files = contents(archive)
    require_saved_session(files)
    if digests(files) != manifest:
        raise slip("state.tar does not match SHA256SUMS from the writer's snapshot. Make both from the same stopped state.")
    return archive, manifest


def stopped_contents(stopped: Path) -> tuple[bytes, list[str]]:
    try:
        archive = bot_state(iter([(stopped / "state.tar").read_bytes()]), require_checkpoint=False)
        return archive, (stopped / "SHA256SUMS").read_text().splitlines()
    except FileNotFoundError:
        raise slip("The stopped folder needs state.tar and SHA256SUMS.") from None
    except UnicodeError:
        raise slip("SHA256SUMS is not plain text.") from None
    except OSError as error:
        raise slip(f"The worker cannot read the stopped folder's files ({error.strerror}). Make them readable files.") from None
    except tarfile.ReadError:
        raise slip("state.tar is not an uncompressed tar archive. Make it with tar -cf.") from None
    except Stopped as error:
        raise slip(str(error)) from None


def manifest_of(lines: list[str]) -> dict[str, str]:
    manifest: dict[str, str] = {}
    for line in filter(None, lines):
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match:
            raise slip("SHA256SUMS has a line that is not a digest and a path.")
        path = str(PurePosixPath(match[2]))
        if path in manifest:
            raise slip("SHA256SUMS lists a file twice.")
        manifest[path] = match[1]
    return manifest


def require_saved_session(files: dict[str, bytes]) -> None:
    if files.get(BOT_CHECKPOINT.name):
        return
    nested = any(name != BOT_CHECKPOINT.name and PurePosixPath(name).name == BOT_CHECKPOINT.name for name in files)
    raise slip(
        "state.tar keeps its files inside a folder. Make it from inside the stopped state folder."
        if nested
        else "state.tar has no saved session. Check that the writer stopped cleanly and saved one."
    )


def slip(why: str) -> OutsideWriterWaiting:
    return OutsideWriterWaiting(f"{why} Nothing was started. Fix the stopped folder in place.")


def digests(files: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
