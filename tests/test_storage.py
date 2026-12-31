import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from launchplane import overlay_copy
from launchplane import storage as lane_storage
from launchplane.archive_files import ArchiveFiles
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.guest_backup import GuestArchiveDamaged
from launchplane.odoo import SCRUB_FILES
from launchplane.steps import CloneDataSet, RestoreDataSet

GENERATION = "01900000-0000-7000-8000-000000000001"
ATTACHMENT = Path("files/filestore/app/30/fixture")
RELATION = Path("database/base/1/fixture")


def test_restored_odoo_files_keep_attachments_and_remove_copied_login_state(tmp_path: Path) -> None:
    filestore = tmp_path / "filestore"
    filestore.mkdir()
    attachment = filestore / "attachment"
    attachment.write_bytes(b"invented stored attachment")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "production-session").write_text("invented login state")
    (tmp_path / "outside-credential").symlink_to(attachment)
    subprocess.run([sys.executable, "-c", SCRUB_FILES, str(tmp_path)], check=True)  # noqa: S603
    assert list(tmp_path.iterdir()) == [filestore]
    assert attachment.read_bytes() == b"invented stored attachment"


def test_snapshot_age_uses_the_capture_time_at_invitation() -> None:
    now = datetime.now(UTC)
    facts = BackupFacts(
        product="shop",
        lane="production",
        data_set="data",
        generation=GENERATION,
        build="shop:one",
        settings_revision="one",
        files=True,
    )
    replica = Snapshot("replica", "42", now, facts, received=True)
    assert not replica.needs_refresh_at(now + timedelta(hours=24))
    assert replica.needs_refresh_at(now + timedelta(hours=25))


def test_a_raw_copy_cannot_enter_the_testing_host_without_the_scrub_path() -> None:
    client = MagicMock()
    host = ContainerHost(client, "scratch")
    snapshot = Snapshot(
        "pbs:backup/ct/101/fixture",
        "42",
        datetime.now(UTC),
        BackupFacts(
            product="shop",
            lane="production",
            data_set="data",
            generation=GENERATION,
            build="shop:one",
            settings_revision="one",
            files=True,
            registration=12,
        ),
        received=True,
    )
    with pytest.raises(ContainerHostRefused, match="private scrub path"):
        host.restore_data_set(RestoreDataSet(snapshot, "shop", "testing", "new", GENERATION))
    assert not client.mock_calls


@pytest.mark.skipif(sys.platform != "linux", reason="The storage helper uses Linux copy and sync options.")
def test_restored_preview_reads_the_checked_files_even_after_testing_changes(tmp_path: Path) -> None:
    import io
    from contextlib import redirect_stdout

    from launchplane.overlay_copy import main
    from launchplane.storage import Storage

    root = tmp_path.resolve()

    def run(*arguments: str) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            main(list(arguments[1:]))
        return output.getvalue().strip()

    storage = Storage(str(root), run)
    facts = BackupFacts(
        product="shop",
        lane="testing",
        data_set="fresh",
        generation=GENERATION,
        build="shop:one",
        settings_revision="one",
        files=True,
        registration=12,
    )
    for part in ("database", "files"):
        storage.volume_options("shop", "testing", "fresh", part, fresh=True)
        (root / "fresh" / "plain" / part / "checked").write_bytes(b"before")
    storage.save_preview(facts)
    assert storage.testing_preview("shop", 13, "fresh") is None
    archive = storage.testing_preview("shop", 12, "fresh")
    assert archive is not None
    (root / "fresh" / "plain" / "files" / "checked").write_bytes(b"after")
    storage.prepare_restore(archive, "preview-1", "preview", GENERATION)
    storage.restore(archive, "preview-1", "preview", None)
    assert storage.restored_snapshot("preview") == archive
    assert (root / "preview" / "plain" / "files" / "checked").read_bytes() == b"before"
    assert storage.restore_attempts("shop", "preview-1", GENERATION) == ["preview"]
    assert storage.restore_attempts("other", "preview-1", GENERATION) == []


def test_failed_restore_has_no_verified_destination_and_reuses_its_staging(tmp_path: Path) -> None:
    from launchplane.overlay_copy import CopyError, finish_restore, prepare_restore

    folder = tmp_path.resolve() / "refresh"
    prepare_restore(folder, "shop/testing", GENERATION)
    plain = folder / "incoming" / "plain"
    (plain / "database").mkdir(parents=True)
    with pytest.raises(CopyError, match="database and file directories"):
        finish_restore(folder, "shop/testing", "receipt", ("database", "files"))
    assert not (folder / "plain").exists()
    assert not (folder / "restore.json").exists()
    with pytest.raises(CopyError, match="another operation"):
        prepare_restore(folder, "shop/testing", "different-attempt")
    prepare_restore(folder, "shop/testing", GENERATION)
    assert not plain.exists()


@pytest.fixture
def copy_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> lane_storage.Storage:
    def run(command: str, *arguments: str) -> None:
        if command == "cp":
            source, destination = map(Path, arguments[-2:])
            shutil.copytree(source, destination, symlinks=True, dirs_exist_ok=True)

    def overlay(*arguments: str) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            overlay_copy.main(list(arguments[1:]))
        return output.getvalue()

    monkeypatch.setattr(overlay_copy, "run", run)
    return lane_storage.Storage(str(tmp_path.resolve()), overlay)


def write_copy_source(root: Path) -> Path:
    plain = root / "source" / "plain"
    for name, content in ((ATTACHMENT, b"fixture attachment" * 30_000), (RELATION, b"fixture relation")):
        path = plain / name
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
    return plain


def break_copy(path: Path, fault: str) -> None:
    if fault == "missing":
        path.unlink()
    elif fault == "damaged":
        path.write_bytes(b"X" * path.stat().st_size)


@pytest.mark.parametrize("fault", ["missing", "damaged", "none"])
@pytest.mark.parametrize("operation", ["standalone", "save-preview", "restore-preview"])
@pytest.mark.parametrize("file_path", [ATTACHMENT, RELATION])
def test_local_odoo_copy_requires_the_source_file_bytes(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, operation: str, fault: str, file_path: Path
) -> None:
    root = Path(copy_storage.root)
    source = write_copy_source(root)
    (source.parent / "owner").write_text("shop/testing")
    facts = BackupFacts(
        product="shop",
        lane="testing",
        data_set="source",
        generation=GENERATION,
        build="shop:one",
        settings_revision="one",
        files=True,
    )
    snapshot = Snapshot("source", GENERATION, datetime.now(UTC), facts)
    if operation == "restore-preview":
        (root / "target" / "incoming").mkdir(parents=True)
        (root / "target" / "owner").write_text("shop/preview-1")
        copy_storage.overlay("save-preview", "source", "record", "shop/testing", lane_storage.snapshot_record(snapshot))
    original = overlay_copy.run

    def copy_and_break(command: str, *arguments: str) -> None:
        original(command, *arguments)
        if command == "cp":
            break_copy(Path(arguments[-1]) / file_path, fault)

    monkeypatch.setattr(overlay_copy, "run", copy_and_break)
    clone = CloneDataSet("shop", "testing", "source", "target", GENERATION, ("db", "files"))
    match operation:
        case "standalone":
            copy = partial(copy_storage.clone, clone)
            published = root / "target" / "view"
        case "save-preview":
            copy = partial(copy_storage.save_preview, facts)
            published = root / "source" / "preview" / "plain"
        case _:
            copy = partial(copy_storage.restore, snapshot, "preview-1", "target", None)
            published = root / "target" / "plain"
    if fault == "none":
        copy()
        assert (published / file_path).read_bytes() == (source / file_path).read_bytes()
    else:
        with pytest.raises(overlay_copy.CopyError):
            copy()
        assert not published.exists()


def receiving(
    storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, received: Callable[[bytes], None]
) -> lane_storage.Storage:
    def receive(path: str, chunks: bytes | Iterable[bytes]) -> bool:
        archive = chunks if isinstance(chunks, bytes) else b"".join(chunks)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(path, filter="data")
            if "plain" in tar.getnames():
                received(archive)
        return True

    @contextmanager
    def helper(_client: object, _address: str, command: list[str], _folder: Path, **_details: object) -> Generator[MagicMock]:
        container = MagicMock(put_archive=receive)

        def start() -> None:
            try:
                overlay_copy.main(command[3:])
            except overlay_copy.CopyError as error:
                container.wait.return_value = {"StatusCode": 1}
                container.logs.return_value = str(error).encode()
            else:
                container.wait.return_value = {"StatusCode": 0}
                container.logs.return_value = b""

        container.start.side_effect = start
        yield container

    monkeypatch.setattr(lane_storage, "storage_helper", helper)
    return lane_storage.Storage(storage.root, storage.run, partial(lane_storage.receive_on, MagicMock(), "scratch"))


@pytest.mark.parametrize("fault", ["missing", "damaged", "none"])
@pytest.mark.parametrize(("file_path", "files"), [(ATTACHMENT, True), (RELATION, True), (RELATION, False)])
def test_testing_restore_checks_file_bytes_before_finishing(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, fault: str, file_path: Path, files: bool
) -> None:
    root = Path(copy_storage.root)
    source = write_copy_source(root)
    if not files:
        shutil.rmtree(source / "files")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.PAX_FORMAT) as packed:
        packed.add(source, arcname="plain")
    archive.seek(0)
    snapshot = Snapshot(
        "fixture",
        GENERATION,
        datetime.now(UTC),
        BackupFacts(
            product="shop",
            lane="production",
            data_set="source",
            generation=GENERATION,
            build="shop:one",
            settings_revision="one",
            files=files,
        ),
    )
    folder = root / "target" / "incoming"
    executor = receiving(copy_storage, monkeypatch, lambda _: break_copy(folder / "plain" / file_path, fault))
    executor.prepare_restore(snapshot, "testing", "target", GENERATION)
    stream = iter(partial(archive.read, 997), b"")
    if fault == "none":
        executor.restore(snapshot, "testing", "target", stream)
        assert (root / "target" / "plain" / file_path).read_bytes() == (source / file_path).read_bytes()
    else:
        with pytest.raises(ContainerHostRefused):
            executor.restore(snapshot, "testing", "target", stream)
        assert not (root / "target" / "plain").exists()
        assert not (root / "target" / "restore.json").exists()


PRODUCTION = Snapshot(
    "fixture",
    GENERATION,
    datetime.now(UTC),
    BackupFacts(
        product="shop",
        lane="production",
        data_set="live",
        generation=GENERATION,
        build="shop:one",
        settings_revision="one",
        files=True,
    ),
)


def store_file(plain: Path, content: bytes, *, holding: bytes | None = None) -> Path:
    name = hashlib.sha1(content, usedforsecurity=False).hexdigest()
    path = Path("files/filestore/odoo", name[:2], name)
    (plain / path).parent.mkdir(parents=True, exist_ok=True)
    (plain / path).write_bytes(content if holding is None else holding)
    return path


def archive_of(plain: Path) -> bytes:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.PAX_FORMAT) as packed:
        packed.add(plain, arcname="plain")
    return archive.getvalue()


def files_under(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def live_and_saved(copy_storage: lane_storage.Storage) -> tuple[Path, Path]:
    root = Path(copy_storage.root)
    live, saved = root / "live" / "plain", root / "serving" / "preview" / "plain"
    for plain in (live, saved):
        store_file(plain, b"unchanged " * 60_000)
    store_file(live, b"new since the last refresh")
    store_file(live, b"damaged where it was saved")
    (live / "database").mkdir()
    (live / "database" / "relation").write_bytes(b"live rows")
    store_file(saved, b"damaged where it was saved", holding=b"other bytes")
    store_file(saved, b"gone from production")
    (root / "serving" / "owner").write_text("shop/testing")
    return live, saved


def test_a_refresh_writes_only_new_files_and_still_matches_the_backup(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, live_and_saved: tuple[Path, Path]
) -> None:
    live, saved = live_and_saved
    kept = files_under(saved)
    received: list[bytes] = []
    executor = receiving(copy_storage, monkeypatch, received.append)
    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    shared = executor.share_saved_files("serving", "target", "shop/testing")
    archive = archive_of(live)
    executor.restore(PRODUCTION, "testing", "target", iter(partial(io.BytesIO(archive).read, 997), b""), shared)
    assert files_under(Path(executor.root) / "target" / "plain") == files_under(live)
    assert files_under(saved) == kept
    [sent] = received
    assert b"unchanged" not in sent
    assert b"new since the last refresh" in sent


def test_a_refresh_cut_off_halfway_can_be_started_again(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, live_and_saved: tuple[Path, Path]
) -> None:
    live, saved = live_and_saved
    kept = files_under(saved)
    executor = receiving(copy_storage, monkeypatch, lambda _: None)
    archive = archive_of(live)

    def cut_off() -> Generator[bytes]:
        yield archive[: len(archive) // 2]
        reason = "The backup server went away."
        raise ConnectionError(reason)

    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    with pytest.raises(ContainerHostError, match="went away"):
        executor.restore(PRODUCTION, "testing", "target", cut_off(), executor.share_saved_files("serving", "target", "shop/testing"))
    assert not (Path(executor.root) / "target" / "plain").exists()
    assert files_under(saved) == kept
    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    shared = executor.share_saved_files("serving", "target", "shop/testing")
    executor.restore(PRODUCTION, "testing", "target", iter([archive]), shared)
    assert files_under(Path(executor.root) / "target" / "plain") == files_under(live)


@pytest.mark.parametrize("fault", ["missing", "damaged"])
def test_a_shared_file_changed_before_the_restore_finishes_stops_it(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, live_and_saved: tuple[Path, Path], fault: str
) -> None:
    live, _ = live_and_saved
    changed = store_file(live, b"unchanged " * 60_000)
    staged = Path(copy_storage.root) / "target" / "shared"
    executor = receiving(copy_storage, monkeypatch, lambda _: break_copy(staged / changed, fault))
    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    shared = executor.share_saved_files("serving", "target", "shop/testing")
    with pytest.raises((ContainerHostRefused, FileNotFoundError)):
        executor.restore(PRODUCTION, "testing", "target", iter([archive_of(live)]), shared)
    assert not (Path(executor.root) / "target" / "plain").exists()


def test_saved_files_never_stand_in_for_files_the_backup_lost(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, live_and_saved: tuple[Path, Path]
) -> None:
    live, _ = live_and_saved
    shutil.rmtree(live / "files")
    executor = receiving(copy_storage, monkeypatch, lambda _: None)
    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    shared = executor.share_saved_files("serving", "target", "shop/testing")
    with pytest.raises(overlay_copy.CopyError, match="database and file directories"):
        executor.restore(PRODUCTION, "testing", "target", iter([archive_of(live)]), shared)


def test_a_hard_link_to_a_shared_file_is_restored(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, live_and_saved: tuple[Path, Path]
) -> None:
    live, _ = live_and_saved
    linked = live / "files" / "zz-linked"
    linked.hardlink_to(live / store_file(live, b"unchanged " * 60_000))
    executor = receiving(copy_storage, monkeypatch, lambda _: None)
    executor.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    shared = executor.share_saved_files("serving", "target", "shop/testing")
    executor.restore(PRODUCTION, "testing", "target", iter([archive_of(live)]), shared)
    assert (Path(executor.root) / "target" / "plain" / "files" / "zz-linked").read_bytes() == linked.read_bytes()


@pytest.mark.parametrize("refused", ["share_saved_files", "restore"])
def test_a_refresh_that_cannot_share_starts_over_with_the_whole_backup(refused: str) -> None:
    storage, guest = MagicMock(), MagicMock()
    storage.share_saved_files.return_value = {"saved": "0:0:644"}
    getattr(storage, refused).side_effect = [ContainerHostRefused("No space left on the server."), None]
    host = ContainerHost(MagicMock(), "scratch")
    host.storage = storage
    restore = RestoreDataSet(PRODUCTION, "shop", "testing", "target", GENERATION, scrub_odoo_files=True)
    host.restore_production(restore, guest, "serving")
    storage.prepare_restore.assert_called_once_with(PRODUCTION, "testing", "target", GENERATION)
    archive = guest.restore_data.return_value.__enter__.return_value
    assert storage.restore.call_args.args == (PRODUCTION, "testing", "target", archive)


def test_a_damaged_backup_is_not_read_twice() -> None:
    storage, guest = MagicMock(), MagicMock()
    storage.restore.side_effect = GuestArchiveDamaged("The backed-up data set ends early.")
    guest.restore_data.return_value.__exit__.return_value = False
    host = ContainerHost(MagicMock(), "scratch")
    host.storage = storage
    restore = RestoreDataSet(PRODUCTION, "shop", "testing", "target", GENERATION, scrub_odoo_files=True)
    with pytest.raises(GuestArchiveDamaged):
        host.restore_production(restore, guest, "serving")
    storage.restore.assert_called_once()


@pytest.mark.parametrize("layout", [tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
@pytest.mark.parametrize("chunk", [1, 512, 5_000, 1_000_000])
def test_leaving_out_shared_files_keeps_every_other_entry_whole(layout: int, chunk: int) -> None:
    whole, expected = io.BytesIO(), io.BytesIO()
    shared: dict[str, str] = {}
    with (
        tarfile.open(fileobj=whole, mode="w", format=layout) as archive,
        tarfile.open(fileobj=expected, mode="w", format=layout) as kept,
    ):
        for number in range(12):
            content = b"%d" % number * (number * 300)
            name = hashlib.sha1(content, usedforsecurity=False).hexdigest()
            path = f"files/filestore/{'long-name-' * 12}/{name[:2]}/{name}"
            member = tarfile.TarInfo(f"plain/{path}")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
            if number % 3:
                shared[path] = "0:0:644"
            else:
                kept.addfile(member, io.BytesIO(content))
    raw = whole.getvalue()
    sent = b"".join(ArchiveFiles((raw[at : at + chunk] for at in range(0, len(raw), chunk)), shared).stream())
    assert sent.rstrip(b"\0") == expected.getvalue().rstrip(b"\0")


def test_a_sparse_file_does_not_move_the_files_after_it() -> None:
    content = b"shared bytes"
    path = f"files/filestore/odoo/00/{hashlib.sha1(content, usedforsecurity=False).hexdigest()}"
    sparse = tarfile.TarInfo("plain/database/relation")
    sparse.size = 3
    sparse.pax_headers = {"GNU.sparse.map": "1048576,3", "GNU.sparse.size": "2097152"}
    kept, shared = io.BytesIO(), tarfile.TarInfo(f"plain/{path}")
    with tarfile.open(fileobj=kept, mode="w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(sparse, io.BytesIO(b"row"))
        end = archive.offset
        shared.size = len(content)
        archive.addfile(shared, io.BytesIO(content))
    sent = b"".join(ArchiveFiles([kept.getvalue()], {path: "0:0:644"}).stream())
    assert sent.rstrip(b"\0") == kept.getvalue()[:end].rstrip(b"\0")


def test_a_file_production_reads_with_other_access_is_written_again(tmp_path: Path) -> None:
    path = store_file(tmp_path, b"same bytes")
    archive = ArchiveFiles([archive_of(tmp_path)], {str(path): "5000:5000:600"})
    assert b"same bytes" in b"".join(archive.stream())
    assert archive.contents[str(path)][0] == "file"


def test_the_first_refresh_has_nothing_to_share(copy_storage: lane_storage.Storage) -> None:
    (Path(copy_storage.root) / "serving").mkdir()
    (Path(copy_storage.root) / "serving" / "owner").write_text("shop/testing")
    copy_storage.prepare_restore(PRODUCTION, "testing", "target", GENERATION)
    assert copy_storage.share_saved_files("serving", "target", "shop/testing") == {}


@pytest.fixture
def unreadable_copy(tmp_path: Path) -> Generator[Path]:
    if os.geteuid() == 0:
        pytest.skip("Root can read every folder.")
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "parts").write_text("database")
    (copy / "keep").touch()
    copy.chmod(0)
    yield tmp_path
    copy.chmod(0o700)


def test_a_copy_that_cannot_be_read_is_never_reported_as_absent(unreadable_copy: Path) -> None:
    assert "Permission denied" in str(overlay_copy.read_inventory_folder(unreadable_copy, "data", "copy").error)
    assert "Permission denied" in str(overlay_copy.read_inventory_folder(unreadable_copy, "copy", None).error)


def test_a_keep_marker_that_cannot_be_read_is_never_reported_as_missing(
    unreadable_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(PermissionError):
        overlay_copy.main(["kept", str(unreadable_copy), "copy", "copy"])
    assert not capsys.readouterr().out


def test_a_malformed_preview_source_receipt_is_a_refusal_not_a_host_outage() -> None:
    from launchplane.storage import Storage

    storage = Storage("/fixture", MagicMock(return_value="incomplete"))
    with pytest.raises(ContainerHostRefused):
        storage.testing_preview("shop", 12, "fresh")
