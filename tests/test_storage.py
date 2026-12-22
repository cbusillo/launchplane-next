import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.odoo import SCRUB_FILES
from launchplane.steps import RestoreDataSet

GENERATION = "01900000-0000-7000-8000-000000000001"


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


def test_a_malformed_preview_source_receipt_is_a_refusal_not_a_host_outage() -> None:
    from launchplane.storage import Storage

    storage = Storage("/fixture", MagicMock(return_value="incomplete"))
    with pytest.raises(ContainerHostRefused):
        storage.testing_preview("shop", 12, "fresh")
