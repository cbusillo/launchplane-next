import io
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

from launchplane.act import Lanes, OutsideWriterWaiting, Stopped
from launchplane.bot_handoff import Rehearsal
from launchplane.container_host import ContainerHost
from launchplane.instance import InstanceState, LaneBuild
from launchplane.product import Product
from launchplane.steps import Outcome
from launchplane.telling import Witness
from tests.pretend_host import GENERATION, PretendHost, PretendProxy, numbered_names

BOT = Product(single_instance=True, health_path="/health")
TESTING = LaneBuild(product="bot", lane="testing", build="image-a", run=BOT.run)
RELEASE = TESTING.model_copy(update={"lane": "production", "build": "image-b"})


def pair() -> tuple[Rehearsal, PretendProxy, PretendProxy, Mock]:
    testing, release = PretendProxy(PretendHost()), PretendProxy(PretendHost())
    testing.host.place(TESTING, "previous")
    previous = Lanes(testing.host, testing, lambda _: BOT)
    transfer = Mock()
    return (
        Rehearsal(release.host, release, lambda _: BOT, previous, transfer, name_fresh=numbered_names()),
        testing,
        release,
        transfer,
    )


def test_no_transfer_until_the_other_host_reports_the_previous_bot_stopped() -> None:
    lanes, testing, release, transfer = pair()
    testing.host.stop_part = Mock()
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert not transfer.called and not release.host.instances


def test_handoff_and_failed_check_return_the_current_state_to_the_only_writer() -> None:
    lanes, testing, release, transfer = pair()
    release.failing.add("bot-production-0")
    result = lanes.move(RELEASE, GENERATION, 1)
    assert result.outcome == Outcome.CHECK_FAILED
    assert [c.args for c in transfer.call_args_list] == [(testing.host, release.host), (release.host, testing.host)]
    assert testing.host.instances["previous"].state == InstanceState.RUNNING
    assert not release.host.instances


def test_a_handoff_with_a_writer_on_each_host_stops_before_changing_either() -> None:
    lanes, testing, release, transfer = pair()
    release.host.place(RELEASE, "other")
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert testing.host.instances["previous"].state == release.host.instances["other"].state == InstanceState.RUNNING
    assert not transfer.called


def test_a_silent_state_transfer_failure_cannot_start_the_other_bot() -> None:
    lanes, testing, release, transfer = pair()
    transfer.side_effect = Stopped("state could not be copied")
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert not release.host.instances
    assert testing.host.instances["previous"].state == InstanceState.RUNNING


def test_a_rehearsal_checks_both_guest_identities_and_tags_before_delivering_any_inputs() -> None:
    from launchplane.bot_handoff import verify_pair
    from launchplane.guest_backup import GuestBinding

    product = "lp-journey-example-01"
    binding = GuestBinding(
        origin="https://host.example", node="host", storage="backup", vmid=331, hostname=f"lp-tb330-{product}-host"
    )
    testing, release = Mock(), Mock()
    testing.system_information.return_value = {"ID": "testing", "Name": "lp-tb300-host"}
    release.system_information.return_value = {"ID": "release", "Name": binding.hostname}
    release.rehearsal_release = None
    guest = release.open_guest_backup.return_value
    guest.vmid = binding.vmid
    guest.node = "/nodes/host"
    scratch = {"hostname": "lp-tb300-host", "tags": "lp-throwaway"}
    destination = {"hostname": binding.hostname, "tags": "lp-throwaway"}
    for left, right in (
        (dict(scratch, tags=""), destination),
        (scratch, dict(destination, tags="")),
        (scratch, dict(destination, hostname="another")),
    ):
        guest.ask.side_effect = [left, right]
        with pytest.raises(Stopped):
            verify_pair(product, testing, release, binding)
        assert release.rehearsal_release is None
    guest.ask.side_effect = [scratch, destination]
    verify_pair(product, testing, release, binding)
    assert release.rehearsal_release == product


def test_a_transfer_requires_a_checkpoint_and_rejects_escaping_files() -> None:
    from launchplane.bot_handoff import bot_state
    from launchplane.container_host import BOT_CHECKPOINT
    from launchplane.docker_answers import tar_of

    saved = tar_of(BOT_CHECKPOINT.name, b"session")
    assert bot_state(iter([saved])) == saved
    for other in ("unknown", f"../{BOT_CHECKPOINT.name}", f"/{BOT_CHECKPOINT.name}"):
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


def test_resume_after_interruption_repeats_transfer_before_start_and_checks_replay() -> None:
    lanes, testing, release, transfer = pair()
    testing.host.stop_part("previous")
    result = lanes.move(RELEASE, GENERATION, 2, Witness(previous_stops=("previous",)))
    assert result.outcome == Outcome.SWITCHED
    transfer.assert_called_once_with(testing.host, release.host)
    assert release.planned == [result.container_receiving_visitors]


def test_an_unverified_remote_production_writer_cannot_be_taken_by_testing() -> None:
    lanes, testing, release, transfer = pair()
    testing.host.place(RELEASE, "previous")
    with pytest.raises(Stopped):
        lanes.move(TESTING, GENERATION, 1)
    assert testing.host.instances["previous"].state == InstanceState.RUNNING
    assert not release.host.instances and not transfer.called


def test_paused_across_guests_requires_the_same_registration_and_single_writer() -> None:
    from launchplane.judge import Condition
    from launchplane.running import mark_paused_bots, running_answer
    from tests.pretend_host import lanes_on

    _, testing, release, _ = pair()
    running = lanes_on(testing, BOT)
    standby = lanes_on(release, BOT)
    running.move(TESTING, GENERATION, 1)
    standby.move(RELEASE, GENERATION, 1)
    release.host.stop_part(next(iter(release.written.values())))
    answer = running_answer(standby.read_status())
    active = running_answer(running.read_status())
    answer.instances.extend(active.instances)
    answer.lanes.extend(active.lanes)
    owners: dict[tuple[str, str], int | None] = {("bot", "production"): 1, ("bot", "testing"): 2}
    mark_paused_bots(answer, owners)
    assert answer.lanes[0].condition != Condition.PAUSED
    owners["bot", "testing"] = 1
    mark_paused_bots(answer, owners)
    assert answer.lanes[0].condition == Condition.PAUSED


def test_interruption_after_candidate_writes_never_replays_stale_testing_files() -> None:
    from launchplane.worker import previous_handoff

    lanes, testing, release, transfer = pair()
    notes: list[Mock] = []
    by = Witness(tell=lambda did, error: notes.append(Mock(did=did, error=error, command=None)))
    lanes.previous_writer("bot", by)
    lanes.pause_writer("bot", "production", by)
    release.host.place(RELEASE, "candidate")
    release.host.stop_part("candidate")
    transfer.reset_mock()
    _, sent = previous_handoff(Mock(events=notes))
    resume = Witness(previous_stops=("previous", "candidate"), state_sent=sent)
    previous = testing.host.instances["previous"]
    assert lanes.previous_writer("bot", resume) == previous
    lanes.pause_writer("bot", "production", resume)
    transfer.assert_not_called()
    lanes.resume_writer(previous, BOT, resume)
    transfer.assert_called_once_with(release.host, testing.host, returning=True)


def test_destination_only_files_stop_the_transfer_before_any_write() -> None:
    from contextlib import nullcontext

    from launchplane.bot_handoff import transfer_state
    from launchplane.container_host import BOT_CHECKPOINT, ContainerHost
    from launchplane.docker_answers import tar_of

    source, target = Mock(spec=ContainerHost), Mock(spec=ContainerHost)
    reader, writer = Mock(), Mock()
    source.bot_files.return_value = nullcontext(reader)
    target.bot_files.return_value = nullcontext(writer)
    reader.get_archive.return_value = iter([tar_of(BOT_CHECKPOINT.name, b"new")]), {}
    writer.get_archive.return_value = iter([tar_of("extra", b"kept")]), {}
    with pytest.raises(Stopped):
        transfer_state("bot", source, target)
    writer.put_archive.assert_not_called()


def test_returning_rehearsal_state_replaces_consumed_checkpoint_and_keeps_current_files() -> None:
    from contextlib import nullcontext

    from launchplane.bot_handoff import contents, transfer_state
    from launchplane.container_host import BOT_CHECKPOINT, BOT_STATE_ARCHIVE, ContainerHost
    from launchplane.docker_answers import tar_of

    source, target = Mock(spec=ContainerHost), Mock(spec=ContainerHost)
    reader, writer = Mock(), Mock()
    source.bot_files.return_value = nullcontext(reader)
    target.bot_files.return_value = nullcontext(writer)
    current = tar_of("current-state", b"candidate wrote this")
    stale = tar_of(BOT_CHECKPOINT.name, b"consumed checkpoint")
    reader.get_archive.return_value = iter([current]), {}
    writer.get_archive.side_effect = [(iter([stale]), {}), (iter([current]), {})]
    writer.wait.return_value = {"StatusCode": 0}
    transfer_state("bot", source, target, returning=True)
    writer.start.assert_called_once()
    stage, archive = writer.put_archive.call_args.args
    assert stage == str(BOT_STATE_ARCHIVE.parent)
    assert contents(archive) == {BOT_STATE_ARCHIVE.name: current}
    assert [call[0] for call in writer.method_calls] == ["get_archive", "put_archive", "start", "wait", "get_archive"]


def test_a_new_request_cannot_restart_from_stale_state_after_both_bots_exit() -> None:
    from contextlib import nullcontext

    from launchplane.bot_handoff import check_idle_state
    from launchplane.container_host import BOT_CHECKPOINT, ContainerHost
    from launchplane.docker_answers import tar_of

    source, target = Mock(spec=ContainerHost, client=Mock()), Mock(spec=ContainerHost)
    for host, content in ((source, b"new"), (target, b"old")):
        reader = Mock()
        reader.get_archive.return_value = iter([tar_of(BOT_CHECKPOINT.name, content)]), {}
        host.bot_files.return_value = nullcontext(reader)
    with pytest.raises(Stopped):
        check_idle_state("bot", source, target)
    reader.put_archive.assert_not_called()


OUTSIDE_FILES = {".discord-blue-handover.json": b"session", "guilds/1.json": b"state"}


def outside_bundle(folder: Path, files: dict[str, bytes], *, manifest: dict[str, bytes] | None = None) -> None:
    import hashlib

    stopped = folder / "stopped"
    stopped.mkdir(parents=True)
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(f"./{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    (stopped / "state.tar").write_bytes(payload.getvalue())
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


def with_an_empty_session(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with(OUTSIDE_FILES | {".discord-blue-handover.json": b""}))


def with_a_stray_line(stopped: Path) -> None:
    manifest = stopped / "SHA256SUMS"
    manifest.write_text(manifest.read_text() + "sha256sum: guilds/2.json: No such file or directory\n")


def with_a_missing_file(stopped: Path) -> None:
    (stopped / "state.tar").write_bytes(tar_with({".discord-blue-handover.json": b"session"}))


@pytest.mark.parametrize(
    ("slip", "reason"),
    [
        (gzipped, "uncompressed tar"),
        (under_a_folder, "inside a folder"),
        (a_folder_for_state_tar, "cannot read"),
        (with_a_duplicate_line, "twice"),
        (with_an_empty_session, "no saved session"),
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

    host, files = outside_host([tar_with(OUTSIDE_FILES)])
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
    host, files = outside_host([tar_with(OUTSIDE_FILES)])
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


def test_checking_for_a_writer_reads_no_storage_so_the_handoff_fits_the_resume_window() -> None:
    from launchplane.instance import OnHost

    host = Mock(spec=ContainerHost)
    host.read_for_move.return_value = OnHost(instances=[], data_sets=[], background_services=[])
    lanes = Lanes(host, Mock(), lambda _: BOT)
    lanes.writer("bot")
    lanes.previous_writer("bot", Witness(previous_stops=("testing",)))
    assert [call.kwargs for call in host.read_for_move.call_args_list] == [{"storage": False}, {"storage": False}]
