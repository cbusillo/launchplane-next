import io
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import quote

import pytest

from launchplane.act import NeedsOperator, OutsideWriterWaiting, RefreshWaiting, Stopped
from launchplane.container_host import ContainerHost
from launchplane.guest_backup import GuestBackup
from launchplane.instance import LaneBuild
from launchplane.product import Product
from launchplane.steps import MoveResult, Outcome
from launchplane.telling import Witness
from tests.pretend_host import GENERATION

BOT = Product(single_instance=True, health_path="/health")
TESTING = LaneBuild(product="bot", lane="testing", build="image-a", run=BOT.run)
RELEASE = TESTING.model_copy(update={"lane": "production", "build": "image-b"})


def test_a_bridge_declared_on_a_product_that_is_not_a_bot_is_refused_instead_of_silently_staying_closed() -> None:
    with pytest.raises(ValueError, match="Only a single-instance product"):
        Product.model_validate({"bridge": ["192.0.2.7"]})
    assert Product.model_validate({**BOT.model_dump(), "bridge": ["192.0.2.7"]}).bridge_sources == ("192.0.2.7",)


@pytest.mark.parametrize("source", ["192.0.2.0/24", "2001:db8::7"])
def test_a_bridge_names_exact_ipv4_callers_because_docker_hands_ipv6_and_ranges_its_gateway(source: str) -> None:
    with pytest.raises(ValueError, match="bridge"):
        Product.model_validate({**BOT.model_dump(), "bridge": [source]})


def test_bot_state_rejects_files_that_escape_the_state_folder() -> None:
    from launchplane.bot_handoff import bot_state
    from launchplane.container_host import BOT_CHECKPOINT
    from launchplane.docker_answers import tar_of

    saved = tar_of(BOT_CHECKPOINT.name, b"session")
    assert bot_state(iter([saved])) == saved
    for other in (f"../{BOT_CHECKPOINT.name}", f"/{BOT_CHECKPOINT.name}"):
        with pytest.raises(Stopped):
            bot_state(iter([tar_of(other, b"session")]))


def test_a_second_archive_member_cannot_escape_even_beside_a_valid_checkpoint() -> None:
    from launchplane.bot_handoff import bot_state
    from launchplane.container_host import BOT_CHECKPOINT
    from launchplane.docker_answers import tar_of

    payload = io.BytesIO(tar_of(BOT_CHECKPOINT.name, b"valid"))
    with tarfile.open(fileobj=payload, mode="a") as archive:
        archive.addfile(tarfile.TarInfo("../escape"))
    with pytest.raises(Stopped):
        bot_state(iter([payload.getvalue()]))


OUTSIDE_FILES = {".discord-blue-handover.json": b"session", "guilds/1.json": b"state"}


# The writer's own owner, as `tar --numeric-owner` keeps it from inside its stopped state folder.
WRITER = 1000


def owned(name: str, *, folder: bool = False, owner: int = WRITER, mode: int | None = None) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    if folder:
        member.type = tarfile.DIRTYPE
    member.uid = member.gid = owner
    member.mode = mode if mode is not None else (0o700 if folder else 0o600)
    return member


def state_tar(
    files: dict[str, bytes],
    *,
    owners: Callable[[str], tarfile.TarInfo] | None = None,
    owner: int = WRITER,
    root: bool = True,
    folders: bool = True,
) -> bytes:
    payload = io.BytesIO()
    held = {str(parent) for name in files for parent in PurePosixPath(name).parents if str(parent) != "."}
    with tarfile.open(fileobj=payload, mode="w") as archive:
        if root:
            archive.addfile(owned("./", folder=True, owner=owner))
        for name in sorted(held) if folders else ():
            archive.addfile(owned(f"./{name}/", folder=True, owner=owner))
        for name, data in files.items():
            member = owners(f"./{name}") if owners else owned(f"./{name}", owner=owner)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return payload.getvalue()


def outside_bundle(
    folder: Path,
    files: dict[str, bytes],
    *,
    manifest: dict[str, bytes] | None = None,
    owners: Callable[[str], tarfile.TarInfo] | None = None,
    owner: int = WRITER,
    root: bool = True,
    folders: bool = True,
) -> None:
    import hashlib

    stopped = folder / "stopped"
    stopped.mkdir(parents=True)
    (stopped / "state.tar").write_bytes(state_tar(files, owners=owners, owner=owner, root=root, folders=folders))
    lines = (f"{hashlib.sha256(data).hexdigest()}  ./{name}\n" for name, data in (manifest or files).items())
    (stopped / "SHA256SUMS").write_text("".join(lines))


def tar_with(files: dict[str, bytes]) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return payload.getvalue()


def outside_host(volume: list[bytes]) -> tuple[ContainerHost, Mock]:
    from contextlib import nullcontext

    from launchplane.container_host import ContainerHost

    host: Mock = Mock(spec=ContainerHost, address="scratch")
    files = Mock()
    host.bot_files.return_value = nullcontext(files)

    def archived(_path: str) -> tuple[Iterator[bytes], dict[str, object]]:
        return iter([volume[0]]), {}

    files.get_archive.side_effect = archived

    def placed(_path: str, archive: bytes) -> bool:
        volume[0] = archive
        return True

    files.put_archive.side_effect = placed
    return host, files


def test_outside_files_are_awaited_after_the_ready_notice_and_placed_only_when_they_match_the_snapshot(
    tmp_path: Path,
) -> None:
    from launchplane.bot_handoff import contents, take_outside_state
    from launchplane.telling import OUTSIDE_PLACED, OUTSIDE_READY

    host, files = outside_host([tar_with({})])
    told: list[str] = []

    guard = Mock(side_effect=[None, AssertionError("The lane worker polled again inside the same attempt.")])
    witness = Witness(tell=lambda did, _error: told.append(did))
    with pytest.raises(OutsideWriterWaiting):
        take_outside_state(tmp_path, host, RELEASE, Witness(tell=witness.tell, hold=guard))
    assert told == [OUTSIDE_READY]
    files.put_archive.assert_not_called()

    outside_bundle(tmp_path, OUTSIDE_FILES)
    take_outside_state(tmp_path, host, RELEASE, Witness(tell=witness.tell, outside_ready=True))
    assert told == [OUTSIDE_READY, OUTSIDE_PLACED]
    assert contents(files.put_archive.call_args.args[1]) == OUTSIDE_FILES


def test_an_outside_bundle_can_be_read_again_after_the_docker_read_times_out(tmp_path: Path) -> None:
    from requests import ReadTimeout

    from launchplane.bot_handoff import take_outside_state
    from launchplane.docker_answers import ContainerHostError, ContainerHostRefused

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES)
    witness = Witness(outside_ready=True)
    archived = files.get_archive.side_effect
    files.get_archive.side_effect = ReadTimeout("scratch timed out")
    with pytest.raises(ContainerHostError) as failure:
        take_outside_state(tmp_path, host, RELEASE, witness)
    assert not isinstance(failure.value, ContainerHostRefused)
    files.put_archive.assert_not_called()
    files.get_archive.side_effect = archived
    take_outside_state(tmp_path, host, RELEASE, witness)
    files.put_archive.assert_called_once()


def test_outside_files_placed_before_launchplane_was_ready_wait_without_the_ready_notice(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES)
    told: list[str] = []
    with pytest.raises(OutsideWriterWaiting, match="before Launchplane was ready"):
        take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did)))
    assert not told
    files.put_archive.assert_not_called()


def gzipped(stopped: Path) -> None:
    import gzip

    archive = stopped / "state.tar"
    archive.write_bytes(gzip.compress(archive.read_bytes()))


def under_a_folder(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with({f"state/{name}": data for name, data in OUTSIDE_FILES.items()}))


def a_folder_for_state_tar(stopped: Path) -> None:
    (stopped / "state.tar").unlink()
    (stopped / "state.tar").mkdir()


def with_a_duplicate_line(stopped: Path) -> None:
    manifest = stopped / "SHA256SUMS"
    manifest.write_text(manifest.read_text() + f"{'0' * 64}  ./guilds/1.json\n")


def with_no_files(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with({}))


def with_a_stray_line(stopped: Path) -> None:
    manifest = stopped / "SHA256SUMS"
    manifest.write_text(manifest.read_text() + "sha256sum: guilds/2.json: No such file or directory\n")


def with_a_missing_file(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with({"guilds/1.json": b"state"}))


def with_only_the_saved_session(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with({".discord-blue-handover.json": b"session"}))


@pytest.mark.parametrize(
    ("slip", "reason"),
    [
        (gzipped, "uncompressed tar"),
        (under_a_folder, "does not match"),
        (a_folder_for_state_tar, "cannot read"),
        (with_a_duplicate_line, "twice"),
        (with_no_files, "no bot files"),
        (with_only_the_saved_session, "no bot files"),
        (with_a_stray_line, "not a digest and a path"),
        (with_a_missing_file, "does not match"),
    ],
)
def test_a_slip_in_the_stopped_folder_waits_with_its_reason_until_it_is_fixed_in_place(
    tmp_path: Path, slip: Callable[[Path], None], reason: str
) -> None:
    import shutil

    from launchplane.bot_handoff import contents, take_outside_state

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES)
    slip(tmp_path / "stopped")
    with pytest.raises(OutsideWriterWaiting, match=reason) as waiting:
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    assert waiting.value.actor == OutsideWriterWaiting.operator
    files.put_archive.assert_not_called()

    shutil.rmtree(tmp_path / "stopped")
    outside_bundle(tmp_path, OUTSIDE_FILES)
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    assert contents(files.put_archive.call_args.args[1]) == OUTSIDE_FILES


def test_a_stopped_file_instead_of_a_folder_waits_for_the_operator(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    (tmp_path / "stopped").write_text("not a folder")
    with pytest.raises(OutsideWriterWaiting, match="must be a folder"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()


def test_an_outside_writer_folder_the_worker_cannot_open_waits_with_its_reason_instead_of_reading_as_empty(
    tmp_path: Path,
) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    told: list[str] = []
    folder = tmp_path / "outside-writer"
    outside_bundle(folder, OUTSIDE_FILES)
    folder.chmod(0)
    try:
        with pytest.raises(OutsideWriterWaiting, match="cannot open the outside-writer folder"):
            take_outside_state(folder, host, RELEASE, Witness(tell=lambda did, _error: told.append(did)))
        with pytest.raises(OutsideWriterWaiting, match="cannot open the outside-writer folder"):
            take_outside_state(folder, host, RELEASE, Witness(outside_ready=True))
    finally:
        folder.chmod(0o700)
    assert not told
    files.put_archive.assert_not_called()


def test_a_stopped_link_is_never_taken_for_the_operators_folder(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    told: list[str] = []
    (tmp_path / "stopped").symlink_to("/run/host-only/stopped")
    with pytest.raises(OutsideWriterWaiting, match="before Launchplane was ready"):
        take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did)))
    with pytest.raises(OutsideWriterWaiting, match="must be a folder"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    assert not told
    files.put_archive.assert_not_called()


def test_a_blank_line_in_the_manifest_is_not_a_slip(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES)
    manifest = tmp_path / "stopped" / "SHA256SUMS"
    manifest.write_text(manifest.read_text() + "\n")
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_outside_files_that_differ_from_the_snapshot_manifest_are_never_placed(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    changed = OUTSIDE_FILES | {"guilds/1.json": b"written after the snapshot"}
    outside_bundle(tmp_path, changed, manifest=OUTSIDE_FILES)
    with pytest.raises(OutsideWriterWaiting, match="snapshot"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()


def test_a_new_request_never_takes_an_earlier_requests_leftover_files_and_bundle_as_its_own(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    outside_bundle(tmp_path, OUTSIDE_FILES)
    host, files = outside_host([tar_with(OUTSIDE_FILES)])
    told: list[str] = []
    with pytest.raises(OutsideWriterWaiting, match="before Launchplane was ready"):
        take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did)))
    assert not told
    files.put_archive.assert_not_called()


def test_a_new_request_keeps_an_earlier_attempts_files_only_when_they_match_the_files_placed_after_its_notice(
    tmp_path: Path,
) -> None:
    from launchplane.bot_handoff import take_outside_state
    from launchplane.telling import OUTSIDE_PLACED, OUTSIDE_READY

    host, files = outside_host([state_tar(OUTSIDE_FILES)])
    told: list[str] = []
    with pytest.raises(OutsideWriterWaiting, match="already holds"):
        take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did)))
    assert told == [OUTSIDE_READY]

    outside_bundle(tmp_path, OUTSIDE_FILES)
    take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), outside_ready=True))
    assert told == [OUTSIDE_READY, OUTSIDE_PLACED]
    files.put_archive.assert_not_called()


def test_a_retry_after_this_request_placed_the_files_keeps_what_its_bot_wrote_since(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({"guilds/1.json": b"the started bot wrote this"})])
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_placed=True))
    files.put_archive.assert_not_called()
    files.get_archive.assert_not_called()


def test_a_retry_after_the_ready_notice_accepts_files_placed_while_the_worker_was_away(tmp_path: Path) -> None:
    from launchplane.bot_handoff import contents, take_outside_state
    from launchplane.telling import OUTSIDE_PLACED

    outside_bundle(tmp_path, OUTSIDE_FILES)
    host, files = outside_host([tar_with({})])
    told: list[str] = []
    take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), outside_ready=True))
    assert told == [OUTSIDE_PLACED]
    assert contents(files.put_archive.call_args.args[1]) == OUTSIDE_FILES


def test_a_retry_after_placing_but_before_recording_it_continues_without_writing_again(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state
    from launchplane.telling import OUTSIDE_PLACED

    outside_bundle(tmp_path, OUTSIDE_FILES)
    host, files = outside_host([state_tar(OUTSIDE_FILES)])
    told: list[str] = []
    take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), outside_ready=True))
    assert told == [OUTSIDE_PLACED]
    files.put_archive.assert_not_called()


def test_a_manifest_that_is_not_text_starts_nothing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])

    outside_bundle(tmp_path, OUTSIDE_FILES)
    (tmp_path / "stopped" / "SHA256SUMS").write_bytes(b"\xff\xfe not text")
    with pytest.raises(OutsideWriterWaiting, match="plain text"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()


def test_the_worker_restores_the_outside_handoff_from_its_own_request_record() -> None:
    from launchplane.telling import OUTSIDE_PLACED, OUTSIDE_READY
    from launchplane.worker import outside_handoff

    def kept(*events: tuple[str, str | None]) -> Mock:
        return Mock(events=[Mock(did=did, error=error) for did, error in events])

    assert outside_handoff(None) == (False, False)
    assert outside_handoff(kept((OUTSIDE_READY, None))) == (True, False)
    assert outside_handoff(kept((OUTSIDE_READY, None), (OUTSIDE_PLACED, "refused"))) == (True, False)
    assert outside_handoff(kept((OUTSIDE_READY, None), (OUTSIDE_PLACED, None))) == (True, True)


def test_the_worker_restores_the_moved_backups_latest_task_from_its_own_request_record() -> None:
    from launchplane.telling import MOVED_BACKUP
    from launchplane.worker import moved_backup_task

    def kept(*events: tuple[str, str | None]) -> Mock:
        return Mock(events=[Mock(did=did, error=error) for did, error in events])

    assert moved_backup_task(None) is None
    assert moved_backup_task(kept((f"{MOVED_BACKUP}UPID:1", None), (f"{MOVED_BACKUP}UPID:2", None))) == "UPID:2"
    assert moved_backup_task(kept((f"{MOVED_BACKUP}UPID:1", None), (f"{MOVED_BACKUP}UPID:2", "refused"))) == "UPID:1"


def test_a_production_volume_holding_other_files_keeps_them_and_starts_nothing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    volume = [tar_with({"guilds/1.json": b"a bot already ran here"})]
    host, files = outside_host(volume)
    outside_bundle(tmp_path, OUTSIDE_FILES)
    with pytest.raises(OutsideWriterWaiting, match="Remove that volume"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()

    volume[0] = tar_with({})
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_a_cancel_that_arrives_while_the_files_are_checked_starts_nothing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, _ = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES)
    told: list[str] = []
    asked = Mock(side_effect=[False, True])
    with pytest.raises(Stopped, match="cancelled"):
        take_outside_state(
            tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), cancel_asked=asked, outside_ready=True)
        )
    assert not told


def test_a_cancel_while_waiting_for_the_outside_writer_starts_nothing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    with pytest.raises(Stopped, match="cancelled"):
        take_outside_state(tmp_path, host, RELEASE, Witness(cancel_asked=lambda: True))
    files.put_archive.assert_not_called()


def test_a_cancel_before_pickup_does_not_place_the_newly_arrived_bundle(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    outside_bundle(tmp_path, OUTSIDE_FILES)
    host, files = outside_host([tar_with({})])
    with pytest.raises(Stopped, match="cancelled"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True, cancel_asked=lambda: True))
    files.put_archive.assert_not_called()


def test_a_stopping_worker_records_the_outside_wait_without_starting_anything(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state
    from launchplane.judge import Work
    from launchplane.worker import Worker

    host, files = outside_host([tar_with({})])
    record, lanes = Mock(), Mock()
    record.cancel_asked.return_value = False
    worker = Worker(record, lanes, Mock())
    request = Mock(
        id=1, generation=GENERATION, product=RELEASE.product, lane=RELEASE.lane, work=Work.MOVE, build=RELEASE.build, run=None
    )
    witness = worker.witness_of(request, 1, lambda: True, again=False)

    def move(*_args: object, **_kwargs: object) -> None:
        worker.stop()
        take_outside_state(tmp_path, host, RELEASE, witness)

    lanes.move.side_effect = move
    assert worker.ended_or_left_open(request, 1, witness, again=False)
    assert record.leave_open.call_args.kwargs["waiting_for"] == "Host operator"
    record.end.assert_not_called()
    files.put_archive.assert_not_called()


def test_the_moved_state_is_kept_after_its_files_are_placed_and_before_the_placement_counts(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state
    from launchplane.telling import OUTSIDE_PLACED

    host, files = outside_host([tar_with({})])
    told: list[str] = []

    def keep() -> None:
        files.put_archive.assert_called_once()
        assert OUTSIDE_PLACED not in told
        raise RefreshWaiting("The snapshot is not confirmed.", "Storage operator")

    outside_bundle(tmp_path, OUTSIDE_FILES)
    with pytest.raises(RefreshWaiting):
        take_outside_state(
            tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), outside_ready=True), keep=keep
        )
    assert OUTSIDE_PLACED not in told
    take_outside_state(tmp_path, host, RELEASE, Witness(tell=lambda did, _error: told.append(did), outside_ready=True), keep=Mock())
    assert told == [OUTSIDE_PLACED]


def test_a_stopped_folder_that_still_waits_takes_no_snapshot(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, _ = outside_host([tar_with({})])
    keep = Mock()
    with pytest.raises(OutsideWriterWaiting):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True), keep=keep)
    keep.assert_not_called()


def test_the_moved_state_has_one_name_per_request_that_proxmox_and_retention_accept() -> None:
    from launchplane.bot_handoff import moved_state
    from launchplane.instance import is_generation

    facts = moved_state(RELEASE, 7, GENERATION)
    assert facts == moved_state(RELEASE, 7, GENERATION)
    assert facts.capture and is_generation(facts.capture) and facts.capture != GENERATION
    assert len(facts.snapshot_name) <= 40


def test_keeping_the_moved_state_takes_and_checks_its_snapshot_or_names_the_storage_operator() -> None:
    from launchplane.bot_handoff import keep_moved_state, moved_state
    from launchplane.guest_backup import GuestBackupError

    facts = moved_state(RELEASE, 7, GENERATION)
    host = Mock(spec=ContainerHost)
    guest = Mock(spec=GuestBackup)
    host.open_guest_backup.return_value = guest
    guest.snapshot.return_value = "UPID:snapshot"
    keep_moved_state(host, facts)
    guest.snapshot.assert_called_once_with(facts.snapshot_name, facts)
    guest.check_snapshot.assert_called_once_with(facts.snapshot_name, facts, "UPID:snapshot")
    guest.check_snapshot.side_effect = GuestBackupError("The snapshot's volumes do not match.")
    with pytest.raises(RefreshWaiting, match="not confirmed") as waiting:
        keep_moved_state(host, facts)
    assert waiting.value.actor == "Storage operator"


def test_the_moved_states_snapshot_and_backup_cover_dockers_data() -> None:
    from launchplane.bot_handoff import keep_moved_state, moved_state

    host = Mock(spec=ContainerHost, bot_state_folder=Mock(return_value="/var/lib/docker/volumes/state/_data"))
    guest = Mock(spec=GuestBackup)
    host.open_guest_backup.return_value = guest
    keep_moved_state(host, moved_state(RELEASE, 7, GENERATION))
    guest.bind_folder.assert_called_once_with("/var/lib/docker/volumes/state/_data")


def test_a_bot_serving_its_moved_state_keeps_its_request_open_until_its_pbs_backup_is_checked() -> None:
    from launchplane.backup import Snapshot
    from launchplane.bot_handoff import back_up_moved_state, moved_state
    from launchplane.steps import MoveResult, Outcome

    facts = moved_state(RELEASE, 7, GENERATION)
    host = Mock(spec=ContainerHost)
    guest = Mock(spec=GuestBackup)
    host.open_guest_backup.return_value = guest
    switched = MoveResult(
        product="bot",
        lane="production",
        build=RELEASE.build,
        web_address="production.bot.test",
        outcome=Outcome.SWITCHED,
        container_receiving_visitors="bot-production-0",
    )
    guest.failed_backups.return_value = []
    for waiting in ("UPID:vzdump", None):
        guest.start_backup.return_value = waiting
        with pytest.raises(RefreshWaiting, match="PBS backup") as wait:
            back_up_moved_state(host, facts, switched, Witness())
        assert wait.value.actor == "Launchplane"
    guest.check_backup.return_value = Mock(spec=Snapshot)
    by = Witness(moved_backup_task="UPID:vzdump")
    back_up_moved_state(host, facts, switched.model_copy(update={"outcome": Outcome.UNCHANGED}), by)
    guest.check_backup.assert_called_with("UPID:vzdump", facts)
    guest.check_backup.reset_mock()
    back_up_moved_state(host, facts, switched.model_copy(update={"outcome": Outcome.CHECK_FAILED}), by)
    guest.check_backup.assert_not_called()


def moved_lane(generation: str, build: str = RELEASE.build, state: str = "running", other_image: str | None = None) -> Mock:
    from launchplane.instance import InstanceState, RunningInstance

    switched = RunningInstance(
        product="bot",
        lane="production",
        build=build,
        container="bot-production-0",
        state=InstanceState(state),
        networks=(),
        generation=generation,
        other_image=other_image,
    )
    route = Mock(written="bot-production-0")
    return Mock(product="bot", lane="production", web_address="production.bot.test", instances=[switched], route=route)


def test_a_retry_after_the_moved_bot_serves_only_checks_its_backup_and_never_touches_the_bot() -> None:
    from launchplane.backup import Snapshot
    from launchplane.bot_handoff import await_moved_backup, moved_state
    from launchplane.steps import Outcome

    facts = moved_state(RELEASE, 7, GENERATION)
    host = Mock(spec=ContainerHost)
    guest = Mock(spec=GuestBackup)
    host.open_guest_backup.return_value = guest
    by = Witness(generation=GENERATION, outside_placed=True, moved_backup_task="UPID:vzdump")
    guest.check_backup.return_value = None
    with pytest.raises(RefreshWaiting, match="PBS backup"):
        await_moved_backup(host, facts, moved_lane(GENERATION), by)
    guest.check_backup.return_value = Mock(spec=Snapshot)
    result = await_moved_backup(host, facts, moved_lane(GENERATION), by)
    assert (result.outcome, result.container_receiving_visitors) == (Outcome.SWITCHED, "bot-production-0")
    changed = (
        moved_lane("another"),
        moved_lane(GENERATION, build="image-c"),
        moved_lane(GENERATION, state="stopped"),
        moved_lane(GENERATION, other_image="sha256:other"),
    )
    host.is_returned.return_value = False
    for lane in changed:
        with pytest.raises(NeedsOperator, match="does not run"):
            await_moved_backup(host, facts, lane, by)
    host.is_returned.return_value = True
    ended = await_moved_backup(host, facts, moved_lane(GENERATION, state="stopped"), by)
    assert (ended.outcome, ended.container_receiving_visitors) == (Outcome.PUBLIC_CHECK_FAILED, None)
    assert not [call for call in host.method_calls if call[0] not in ("open_guest_backup", "bot_state_folder", "is_returned")]


def test_a_storage_failure_while_opening_proxmox_waits_for_the_storage_operator() -> None:
    from launchplane.bot_handoff import back_up_moved_state, keep_moved_state, moved_state
    from launchplane.docker_answers import ContainerHostError
    from launchplane.steps import MoveResult, Outcome

    facts = moved_state(RELEASE, 7, GENERATION)
    host = Mock(spec=ContainerHost)
    host.open_guest_backup.side_effect = ContainerHostError("Proxmox did not answer.")
    switched = MoveResult(
        product="bot",
        lane="production",
        build=RELEASE.build,
        web_address="production.bot.test",
        outcome=Outcome.SWITCHED,
        container_receiving_visitors="bot-production-0",
    )
    for attempt in (lambda: keep_moved_state(host, facts), lambda: back_up_moved_state(host, facts, switched, Witness())):
        with pytest.raises(RefreshWaiting) as waiting:
            attempt()
        assert waiting.value.actor == "Storage operator"


def test_a_moved_state_snapshot_is_pruned_like_its_release_once_later_releases_are_healthy() -> None:
    from launchplane.bot_handoff import moved_state
    from launchplane.guest_backup import GuestBackup, ReleaseWindow

    facts = moved_state(RELEASE, 7, GENERATION)
    row: dict[str, object] = {"name": facts.snapshot_name, "description": facts.model_dump_json(exclude_unset=True), "snaptime": 100}
    window = ReleaseWindow(started=50, ended=150, build=RELEASE.build)
    assert GuestBackup.release_snapshot(row, RELEASE.product, 7, {GENERATION: window}) == facts


def without_a_folder_that_holds_a_file(folder: Path) -> None:
    outside_bundle(folder, OUTSIDE_FILES, folders=False)


def without_the_state_folder(folder: Path) -> None:
    outside_bundle(folder, OUTSIDE_FILES, root=False)


def owned_by_root(folder: Path) -> None:
    outside_bundle(folder, OUTSIDE_FILES, owner=0)


def another_owner_for_one_file(name: str) -> tarfile.TarInfo:
    return owned(name, owner=WRITER + 1 if "guilds" in name else WRITER)


def with_another_owner(folder: Path) -> None:
    outside_bundle(folder, OUTSIDE_FILES, owners=another_owner_for_one_file)


def read_only_file(name: str) -> tarfile.TarInfo:
    return owned(name, mode=0o444)


def read_only(folder: Path) -> None:
    outside_bundle(folder, OUTSIDE_FILES, owners=read_only_file)


@pytest.mark.parametrize(
    ("bundle", "reason"),
    [
        (without_the_state_folder, "folder itself"),
        (without_a_folder_that_holds_a_file, "every folder"),
        (owned_by_root, "cannot be root"),
        (with_another_owner, "belong to"),
        (read_only, "write"),
    ],
)
def test_outside_files_the_bot_could_not_write_wait_for_the_operator_before_anything_is_placed(
    tmp_path: Path, bundle: Callable[[Path], None], reason: str
) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    bundle(tmp_path)
    with pytest.raises(OutsideWriterWaiting, match=reason):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()


def test_outside_files_shifted_to_one_owner_by_an_unprivileged_guest_are_placed(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES, owner=101000)
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_a_group_other_than_the_folders_does_not_stop_the_owner_from_writing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    def another_group(name: str) -> tarfile.TarInfo:
        member = owned(name)
        member.gid = WRITER + 1
        return member

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES, owners=another_group)
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_the_placed_volume_takes_the_stopped_states_owner_before_its_files_are_checked(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    volume = [tar_with({})]
    host, files = outside_host(volume)

    def placed_by_docker(_path: str, archive: bytes) -> bool:
        volume[0] = with_root_owner(archive, 0)
        return True

    def owned_by_the_writer(_volume: str, uid: int, gid: int) -> None:
        volume[0] = with_root_owner(volume[0], uid)
        assert gid == WRITER

    files.put_archive.side_effect = placed_by_docker
    owner = cast(Mock, host.own_bot_state)
    owner.side_effect = owned_by_the_writer
    outside_bundle(tmp_path, OUTSIDE_FILES)
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    assert owner.call_args.args[1:] == (WRITER, WRITER)


def test_placed_files_the_bot_still_could_not_write_start_nothing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    volume = [tar_with({})]
    host, files = outside_host(volume)

    def placed_as_root(_path: str, archive: bytes) -> bool:
        volume[0] = with_root_owner(archive, 0)
        return True

    files.put_archive.side_effect = placed_as_root
    outside_bundle(tmp_path, OUTSIDE_FILES)
    for _attempt in range(2):
        with pytest.raises(Stopped, match="not usable"):
            take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_a_root_owned_folder_that_holds_only_folders_does_not_stop_the_bot_from_writing(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        archive.addfile(owned("./", folder=True))
        archive.addfile(owned("./.config/", folder=True, owner=0, mode=0o755))
        archive.addfile(owned("./.config/discord-blue/", folder=True))
        archive.addfile(owned("./guilds/", folder=True))
        for name, data in OUTSIDE_FILES.items():
            member = owned(f"./{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    outside_bundle(tmp_path, OUTSIDE_FILES)
    (tmp_path / "stopped" / "state.tar").write_bytes(payload.getvalue())
    host, files = outside_host([tar_with({})])
    take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_called_once()


def test_a_root_owned_folder_that_holds_a_file_waits_for_the_operator(tmp_path: Path) -> None:
    from launchplane.bot_handoff import take_outside_state

    def root_guilds(name: str) -> tarfile.TarInfo:
        return owned(name, owner=0) if name == "./guilds/1.json" else owned(name)

    host, files = outside_host([tar_with({})])
    outside_bundle(tmp_path, OUTSIDE_FILES, owners=root_guilds)
    with pytest.raises(OutsideWriterWaiting, match="belong to"):
        take_outside_state(tmp_path, host, RELEASE, Witness(outside_ready=True))
    files.put_archive.assert_not_called()


def with_root_owner(archive: bytes, uid: int) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive)) as source, tarfile.open(fileobj=payload, mode="w") as changed:
        for member in source:
            if PurePosixPath(member.name) == PurePosixPath("."):
                member.uid = member.gid = uid
            changed.addfile(member, source.extractfile(member) if member.isfile() else None)
    return payload.getvalue()


def state_with(*extra: tarfile.TarInfo, files: dict[str, bytes] = OUTSIDE_FILES) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        archive.addfile(owned("./", folder=True))
        archive.addfile(owned("./guilds/", folder=True))
        for member in extra:
            archive.addfile(member)
        for name, data in files.items():
            member = owned(f"./{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return payload.getvalue()


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ((owned("./empty/", folder=True, owner=0, mode=0o755),), "lead to deeper folders"),
        (
            (owned("./.config/", folder=True, owner=0, mode=0o700), owned("./.config/discord-blue/", folder=True)),
            "let anyone pass",
        ),
        ((owned("./guilds/", folder=True),), "twice"),
    ],
)
def test_folders_the_bot_could_not_add_to_or_pass_and_paths_listed_twice_are_refused(
    extra: tuple[tarfile.TarInfo, ...], reason: str
) -> None:
    from launchplane.bot_handoff import why_not_writable

    assert reason in (why_not_writable(state_with(*extra)) or "")


def test_a_file_reached_through_a_passable_root_folder_is_accepted() -> None:
    from launchplane.bot_handoff import why_not_writable

    config = (owned("./.config/", folder=True, owner=0, mode=0o755), owned("./.config/discord-blue/", folder=True))
    nested = OUTSIDE_FILES | {".config/discord-blue/config.toml": b"settings"}
    assert why_not_writable(state_with(*config, files=nested)) is None


# Proxmox's task list as its own code filters it: `errors` leaves out only tasks that ended OK, and `since` is compared
# with when a task started. Each task's status answers as its own status call does.
def pve_tasks(tasks: list[dict[str, str | int]], started: list[str]) -> Callable[..., object]:
    def proxmox(method: str, path: str, **fields: str | int) -> object:
        if method == "POST":
            started.append(path)
            return "UPID:bed:2:vzdump:301:root@pam:"
        if path.endswith("/tasks"):
            asked = (fields.get("vmid"), fields.get("typefilter")) == (301, "vzdump")
            return [
                task
                for task in tasks
                if asked
                and not (fields.get("errors") and task["status"] == "OK")
                and int(task["starttime"]) >= int(fields.get("since", 0))
            ]
        if path.endswith("/status"):
            task = next(task for task in tasks if path.endswith(f"/{quote(str(task['upid']), safe='')}/status"))
            return {"type": "vzdump", "id": "301", "status": "stopped", "exitstatus": task["status"]}
        return {} if path.endswith("/config") else []

    return proxmox


def test_a_moved_backup_task_that_ended_without_a_checked_archive_pauses_like_a_failed_one() -> None:
    from time import time

    import requests

    from launchplane.bot_handoff import back_up_moved_state, moved_state

    guest = GuestBackup(requests.Session(), "https://pve.example.invalid", "bed", "pbs", 301)
    # PBS dropped the archive after the task ended OK, so no checked archive answers for it.
    recorded = "UPID:bed:1:vzdump:301:root@pam:"
    ended = {"status": "OK", "starttime": int(time()) - 3600, "endtime": int(time()) - 60}
    tasks: list[dict[str, str | int]] = [{"upid": recorded, "type": "vzdump", "id": "301", **ended}]
    started: list[str] = []
    by = Witness(moved_backup_task=recorded)
    with patch.object(guest, "ask", side_effect=pve_tasks(tasks, started)), patch.object(guest, "bind_folder"):
        for _retry in range(2):
            with pytest.raises(RefreshWaiting) as wait:
                back_up_moved_state(host_of(guest), moved_state(RELEASE, 7, GENERATION), switched_bot(), by)
            assert wait.value.actor == "Storage operator"
        assert not started
        tasks[0]["endtime"] = int(time()) - 16 * 60
        with pytest.raises(RefreshWaiting, match="waiting for the new guest's PBS backup"):
            back_up_moved_state(host_of(guest), moved_state(RELEASE, 7, GENERATION), switched_bot(), by)
        assert started == ["/nodes/bed/vzdump"]


def host_of(guest: GuestBackup) -> ContainerHost:
    host: Mock = Mock(spec=ContainerHost)
    host.open_guest_backup.return_value = guest
    return host


def test_a_failed_pbs_backup_of_the_moved_state_is_not_started_again_at_every_retry() -> None:
    from time import time

    import requests

    from launchplane.bot_handoff import back_up_moved_state, moved_state
    from launchplane.steps import MoveResult, Outcome

    guest = GuestBackup(requests.Session(), "https://pve.example.invalid", "bed", "pbs", 301)
    # The failed backup started long ago and ended a minute ago.
    failed = [
        {
            "upid": "UPID:bed:1:vzdump:301:root@pam:",
            "type": "vzdump",
            "id": "301",
            "status": "job errors",
            "starttime": int(time()) - 3600,
            "endtime": int(time()) - 60,
        }
    ]
    started: list[str] = []
    proxmox = pve_tasks(failed, started)
    host = Mock(spec=ContainerHost)
    host.open_guest_backup.return_value = guest
    switched = MoveResult(
        product="bot",
        lane="production",
        build=RELEASE.build,
        web_address="production.bot.test",
        outcome=Outcome.SWITCHED,
        container_receiving_visitors="bot-production-0",
    )
    with patch.object(guest, "ask", side_effect=proxmox), patch.object(guest, "bind_folder"):
        for _retry in range(2):
            with pytest.raises(RefreshWaiting, match="job errors") as wait:
                back_up_moved_state(host, moved_state(RELEASE, 7, GENERATION), switched, Witness())
            assert wait.value.actor == "Storage operator"
        assert not started
        failed[0]["endtime"] = int(time()) - 16 * 60
        with pytest.raises(RefreshWaiting, match="waiting for the new guest's PBS backup"):
            back_up_moved_state(host, moved_state(RELEASE, 7, GENERATION), switched, Witness())
        assert started == ["/nodes/bed/vzdump"]


def moved_guest(*, failed: bool = False) -> tuple[ContainerHost, Mock]:
    host: Mock = Mock(spec=ContainerHost)
    guest = Mock()
    host.open_guest_backup.return_value = guest
    guest.failed_backups.return_value = [Mock(status="job errors")] if failed else []
    guest.start_backup.return_value = "UPID:bed:2:vzdump:301:root@pam:"
    return host, guest


def switched_bot() -> MoveResult:
    return MoveResult(
        product="bot",
        lane="production",
        build=RELEASE.build,
        web_address="production.bot.test",
        outcome=Outcome.SWITCHED,
        container_receiving_visitors="bot-production-0",
    )


def test_the_moved_states_backup_counts_only_once_its_own_pbs_task_succeeded() -> None:
    from launchplane.backup import Snapshot
    from launchplane.bot_handoff import back_up_moved_state, moved_state

    facts = moved_state(RELEASE, 7, GENERATION)
    host, guest = moved_guest()
    by = Witness(moved_backup_task="UPID:bed:2:vzdump:301:root@pam:")
    guest.check_backup.return_value = None
    with pytest.raises(RefreshWaiting, match="waiting for the new guest's PBS backup"):
        back_up_moved_state(host, facts, switched_bot(), by)
    guest.check_backup.return_value = Mock(spec=Snapshot)
    back_up_moved_state(host, facts, switched_bot(), by)
    guest.start_backup.assert_not_called()


def test_a_failed_task_waits_then_starts_a_different_capture() -> None:
    from launchplane.bot_handoff import back_up_moved_state, moved_state
    from launchplane.guest_backup import GuestBackupTaskFailed

    facts = moved_state(RELEASE, 7, GENERATION)
    by = Witness(moved_backup_task="UPID:bed:1:vzdump:301:root@pam:")
    host, guest = moved_guest(failed=True)
    guest.check_backup.side_effect = GuestBackupTaskFailed("This request's PBS task failed.")
    with pytest.raises(RefreshWaiting) as wait:
        back_up_moved_state(host, facts, switched_bot(), by)
    assert wait.value.actor == "Storage operator"
    guest.start_backup.assert_not_called()
    guest.failed_backups.return_value = []
    with pytest.raises(RefreshWaiting):
        back_up_moved_state(host, facts, switched_bot(), by)
    assert guest.start_backup.call_args.args[0].capture != facts.capture


def visible_archives(archives: list[dict[str, object]], problem: str) -> list[dict[str, object]]:
    if problem == "missing":
        return archives[:1]
    if problem == "duplicate":
        return [*archives, archives[1] | {"volid": "pbs:backup/ct/301/duplicate"}]
    return archives


@pytest.mark.parametrize("unusable", ["missing", "wrong-volume", "unreadable", "duplicate", "missing-task"])
def test_a_lost_backup_reply_keeps_the_archive_and_requires_a_new_task_with_its_own_copy(unusable: str) -> None:
    from time import time

    import requests

    from launchplane.bot_handoff import FAILED_BACKUP_PAUSE, moved_backup, moved_state
    from launchplane.guest_backup import GuestBackupError, GuestBackupUnavailable
    from launchplane.worker import moved_backup_task

    guest = GuestBackup(requests.Session(), "https://pve.example.invalid", "bed", "pbs", 301)
    facts = moved_state(RELEASE, 7, GENERATION)
    archives: list[dict[str, object]] = []
    tasks: list[str] = []
    history: list[Mock] = []
    guest.data_volume = ("rootfs", "bed:bot-data")
    problem = ""
    finished: list[dict[str, object]] = []

    def pve(method: str, path: str, **fields: str | int) -> object:
        if method == "POST":
            assert path.endswith("/vzdump")
            task = f"UPID:bed:{len(tasks)}:vzdump:301:root@pam:"
            tasks.append(task)
            archives.append(
                {
                    "vmid": 301,
                    "volid": f"pbs:backup/ct/301/{len(tasks)}",
                    "ctime": 100,
                    "size": 100,
                    "notes": fields["notes-template"],
                }
            )
            if len(tasks) == 1:
                raise GuestBackupUnavailable("Reply lost after the guest started the task")
            return task
        assert method == "GET"
        if path.endswith("/content"):
            return visible_archives(archives, problem)
        if path.endswith("/status"):
            assert quote(tasks[-1], safe="") in path
            if problem == "missing-task":
                raise GuestBackupError("Task no longer known")
            return {"type": "vzdump", "id": "301", "status": "stopped", "exitstatus": "OK"}
        if path.endswith("/extractconfig"):
            if problem == "unreadable":
                raise GuestBackupUnavailable("Configuration unavailable")
            return "rootfs: bed:other" if problem == "wrong-volume" else "rootfs: bed:bot-data"
        if path.endswith("/tasks") and fields.get("vmid"):
            return finished
        return {} if path.endswith("/config") else []

    recorder = Witness(tell=lambda did, error: history.append(Mock(did=did, error=error)))
    with patch.object(guest, "ask", side_effect=pve):
        with pytest.raises(GuestBackupUnavailable):
            moved_backup(guest, facts, recorder)
        assert not history
        assert moved_backup(guest, facts, recorder) is None
        assert len(archives) == 2
        retry = Witness(moved_backup_task=moved_backup_task(Mock(events=history)))
        checked = moved_backup(guest, facts, retry)
        assert checked is not None and checked.name == archives[1]["volid"]
        assert len(tasks) == 2
        problem = unusable
        finished.append({"upid": tasks[1], "type": "vzdump", "id": "301", "status": "OK", "endtime": int(time())})
        with pytest.raises(RefreshWaiting):
            moved_backup(guest, facts, retry)
        assert len(tasks) == 2
        finished[0]["endtime"] = int(time()) - FAILED_BACKUP_PAUSE - 1
        assert moved_backup(guest, facts, retry) is None
        assert len(tasks) == 3


def test_a_new_backup_of_the_moved_state_is_told_by_its_task_after_the_earlier_one_failed() -> None:
    from launchplane.bot_handoff import back_up_moved_state, moved_state
    from launchplane.guest_backup import GuestBackupTaskFailed
    from launchplane.worker import moved_backup_task

    told: list[Mock] = []
    by = Witness(
        tell=lambda did, error: told.append(Mock(did=did, error=error)), moved_backup_task="UPID:bed:1:vzdump:301:root@pam:"
    )
    host, guest = moved_guest()
    guest.check_backup.side_effect = GuestBackupTaskFailed("This request's PBS task failed.")
    with pytest.raises(RefreshWaiting, match="waiting for the new guest's PBS backup"):
        back_up_moved_state(host, moved_state(RELEASE, 7, GENERATION), switched_bot(), by)
    by.moved_backup_task = moved_backup_task(Mock(events=told))
    guest.check_backup.side_effect = None
    back_up_moved_state(host, moved_state(RELEASE, 7, GENERATION), switched_bot(), by)
    guest.check_backup.assert_called_with(guest.start_backup.return_value, guest.start_backup.call_args.args[0])
