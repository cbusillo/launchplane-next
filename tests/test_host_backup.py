from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from launchplane import host_backup
from launchplane.host_backup import BackupStatus


def test_published_host_status_expires_independently_of_the_backup_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_backup, "STATUS_DIRECTORY", tmp_path)
    now = datetime.now(UTC)
    report = BackupStatus(
        subject="tank/product-production",
        checked_at=now,
        valid_until=now + timedelta(minutes=1),
        newest_at=now - timedelta(minutes=2),
        max_age_seconds=600,
    )
    path = tmp_path / "fixture.json"
    assert host_backup.read_status("fixture", now) is None
    path.write_text(report.model_dump_json())
    assert host_backup.read_status("fixture", now) == report
    assert host_backup.read_status("./fixture", now) is None
    assert report.is_current(now)
    assert host_backup.read_status("fixture", report.valid_until) is None
    assert not report.is_current(report.valid_until)

    path.write_text(report.model_copy(update={"newest_at": report.valid_until}).model_dump_json())
    assert host_backup.read_status("fixture", now) is None
    path.write_text(report.model_dump_json(exclude={"subject"}))
    assert host_backup.read_status("fixture", now) is None
    path.write_text("publication interrupted")
    assert host_backup.read_status("fixture", now) is None


def test_a_readable_report_with_no_current_copy_does_not_pass() -> None:
    now = datetime.now(UTC)
    report = BackupStatus(
        subject="tank/product-production",
        checked_at=now,
        valid_until=now + timedelta(minutes=1),
        newest_at=now - timedelta(minutes=5),
        max_age_seconds=240,
    )
    assert not report.is_current(now)
    assert not report.model_copy(update={"newest_at": None}).is_current(now)
