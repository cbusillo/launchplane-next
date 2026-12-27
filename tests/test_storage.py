import contextlib
import io
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Generator, Iterable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from launchplane import overlay_copy
from launchplane import storage as lane_storage
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import DataSet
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


def data_set(name: str, copy_of: str | None = None) -> DataSet:
    return DataSet(data_set=name, product="shop", lane="production", copy_of=copy_of, volumes=(), networks=(), databases=())


def reading(root: Path) -> MagicMock:
    def read(_task: str, action: str, _root: str, source: str, destination: str, *details: str) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            overlay_copy.main([action, str(root), source, destination, *details])
        return output.getvalue()

    return MagicMock(side_effect=read)


@pytest.fixture
def merging(tmp_path: Path) -> Path:
    root = tmp_path / "current"
    (root / "data" / "plain").mkdir(parents=True)
    (root / "data" / "owner").write_text("shop/production")
    (root / "copy" / "database").mkdir(parents=True)
    (root / "copy" / "parts").write_text("database")
    (root / "copy" / "sealed").write_text("snapshot")
    (root / "copy" / "database" / "merge.json").write_text('{"snapshot": "snapshot", "expected": "", "finished": false}')
    return root


PAIR = [data_set("data"), data_set("copy", "data")]


def test_a_standing_reader_that_finds_the_data_spares_a_new_container(merging: Path) -> None:
    fresh = reading(merging)
    storage = lane_storage.Storage(str(lane_storage.DATA), fresh, standing=reading(merging))
    assert [(row.owner, row.state) for row in storage.inventory_folders(PAIR, lambda: None)] == [
        ("shop/production", None),
        ("", "sealed"),
    ]
    assert not fresh.called


@pytest.mark.parametrize("fault", ["looks at a replaced folder", "answers nonsense", "is gone"])
def test_an_unfinished_merge_is_seen_even_when_the_standing_reader(merging: Path, tmp_path: Path, fault: str) -> None:
    earlier = tmp_path / "earlier"
    shutil.copytree(merging / "data", earlier / "data")
    standing = {
        "looks at a replaced folder": reading(earlier),
        "answers nonsense": MagicMock(return_value="[]"),
        "is gone": MagicMock(side_effect=ContainerHostError("No such container")),
    }[fault]
    storage = lane_storage.Storage(str(lane_storage.DATA), reading(merging), standing=standing)
    assert storage.inventory_folders(PAIR, lambda: None)[1].state == "sealed"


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
        overlay_copy.main(list(arguments[1:]))
        return ""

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


@pytest.mark.parametrize("fault", ["missing", "damaged", "none"])
@pytest.mark.parametrize("file_path", [ATTACHMENT, RELATION])
def test_testing_restore_checks_file_bytes_before_finishing(
    copy_storage: lane_storage.Storage, monkeypatch: pytest.MonkeyPatch, fault: str, file_path: Path
) -> None:
    root = Path(copy_storage.root)
    source = write_copy_source(root)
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
            files=True,
        ),
    )
    folder = root / "target" / "incoming"

    def receive(path: str, chunks: bytes | Iterable[bytes]) -> bool:
        with tarfile.open(fileobj=io.BytesIO(chunks if isinstance(chunks, bytes) else b"".join(chunks))) as tar:
            tar.extractall(path, filter="data")
            if "plain" in tar.getnames():
                break_copy(folder / "plain" / file_path, fault)
        return True

    @contextlib.contextmanager
    def helper(_client: object, command: list[str], _folder: Path, **_details: object) -> Generator[MagicMock]:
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
    executor = lane_storage.Storage(copy_storage.root, copy_storage.run, partial(lane_storage.receive_on, MagicMock(), "scratch"))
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


def test_a_malformed_preview_source_receipt_is_a_refusal_not_a_host_outage() -> None:
    from launchplane.storage import Storage

    storage = Storage("/fixture", MagicMock(return_value="incomplete"))
    with pytest.raises(ContainerHostRefused):
        storage.testing_preview("shop", 12, "fresh")
