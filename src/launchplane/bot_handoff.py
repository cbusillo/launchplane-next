import hashlib
import io
import re
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from stat import S_ISDIR
from uuid import NAMESPACE_URL, uuid5

from launchplane.act import OutsideWriterWaiting, RefreshWaiting, Stopped
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import BOT_CHECKPOINT, ContainerHost
from launchplane.docker_answers import ContainerHostError, attempting
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestSnapshotPending
from launchplane.instance import BOT_STATE, LaneBuild
from launchplane.steps import MoveResult, Outcome
from launchplane.telling import OUTSIDE_PLACED, OUTSIDE_READY, Witness


def bot_state(chunks: Iterator[bytes]) -> bytes:
    content = io.BytesIO()
    for chunk in chunks:
        if content.tell() + len(chunk) > 32 * 1024 * 1024:
            raise Stopped("The bot state is too large to check in memory. Nothing was started.")
        content.write(chunk)
    content.seek(0)
    with tarfile.open(fileobj=content, mode="r:") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                raise Stopped("The bot state contains a link or unsupported entry. Nothing was started.")
    return content.getvalue()


def contents(archive: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        result: dict[str, bytes] = {}
        for member in members:
            if member.isfile() and (data := members.extractfile(member)):
                result[str(PurePosixPath(member.name))] = data.read()
        return result


# The operator stops the outside writer only after the ready notice, then renames a complete `stopped` folder into place:
# `state.tar` from the stopped writer and `SHA256SUMS` read from its snapshot. What this request already announced and
# placed is read from its own record. Files an earlier attempt left are kept only when they equal that new snapshot.
def take_outside_state(
    folder: Path, host: ContainerHost, target: LaneBuild, by: Witness, *, keep: Callable[[], None] = lambda: None
) -> None:
    if by.outside_placed:
        return
    try:
        with attempting("Placing the outside writer's state", host.address):
            private = host.bot_inputs(target)
            volume = host.bot_volume(target.product, private, production=target.lane == "production")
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
    keep()
    by.tell(OUTSIDE_PLACED, None)


# The moved state's own copies follow the order for moving off the old Launchplane: a checked snapshot of the new guest
# before the bot starts, then, once it serves, a PBS backup that PBS has verified. The release's own checks came before
# the files did.
def moved_state(target: LaneBuild, registration: int, generation: str) -> BackupFacts:
    return BackupFacts(
        product=target.product,
        lane=target.lane,
        data_set="",
        generation=generation,
        build=target.build,
        settings_revision=target.settings_revision or "",
        files=False,
        registration=registration,
        release_build=target.build,
        release_settings=target.settings_revision,
        capture=str(uuid5(NAMESPACE_URL, f"moved-state:{generation}")),
    )


def keep_moved_state(host: ContainerHost, facts: BackupFacts) -> None:
    name = facts.snapshot_name
    try:
        guest = moved_state_guest(host)
        guest.check_snapshot(name, facts, guest.snapshot(name, facts))
    except (GuestBackupError, GuestSnapshotPending, ContainerHostError, OSError) as error:
        raise RefreshWaiting(
            f"The snapshot of the moved bot state is not confirmed: {error} Nothing was started.", "Storage operator"
        ) from error


# An archive counts once PBS has verified it. One still being verified is waited for, never backed up again.
def back_up_moved_state(host: ContainerHost, facts: BackupFacts | None, result: MoveResult) -> None:
    if facts is None or result.outcome not in (Outcome.SWITCHED, Outcome.UNCHANGED, Outcome.SERVING, Outcome.REPAIRED):
        return
    try:
        guest = moved_state_guest(host)
        if any(archive.facts == facts for archive in guest.checked_archives(facts.registration or 0)):
            return
        backed_up = guest.start_backup(facts)
    except (GuestBackupError, ContainerHostError, OSError) as error:
        raise RefreshWaiting(
            f"The bot serves its moved state. Its PBS backup could not be read: {error}", "Storage operator"
        ) from error
    waiting = "its verification" if isinstance(backed_up, Snapshot) else "the new guest's PBS backup of it"
    raise RefreshWaiting(f"The bot serves its moved state. Launchplane is waiting for {waiting}.", "Launchplane")


def moved_state_guest(host: ContainerHost) -> GuestBackup:
    guest = host.open_guest_backup()
    if guest is None:
        raise GuestBackupError("The moved bot state's backup requires the Proxmox connection in the executor.")
    return guest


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
        return contents(bot_state(chunks))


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
        archive = bot_state(iter([(stopped / "state.tar").read_bytes()]))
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
