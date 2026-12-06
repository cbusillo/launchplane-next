from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from launchplane import host_backup
from launchplane.host_backup import BackupRefusal, BackupStatus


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


def test_control_release_waits_for_the_current_publication_of_its_own_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_backup, "STATUS_DIRECTORY", tmp_path)
    now = datetime.now(UTC)
    report = BackupStatus(
        subject="tank/control",
        checked_at=now,
        valid_until=now + timedelta(minutes=1),
        newest_at=now - timedelta(minutes=2),
        max_age_seconds=600,
    )
    control = tmp_path / "arbitrary-binding.json"
    other = tmp_path / "other.json"
    other.write_text(report.model_copy(update={"subject": "tank/other"}).model_dump_json())
    monkeypatch.delenv("LAUNCHPLANE_CONTROL_DATASET", raising=False)
    assert host_backup.control_backup_refusal(now) == BackupRefusal.UNREAD
    monkeypatch.setenv("LAUNCHPLANE_CONTROL_DATASET", report.subject)
    assert host_backup.control_backup_refusal(now) == BackupRefusal.UNREAD
    control.write_text("unreadable")
    assert host_backup.control_backup_refusal(now) == BackupRefusal.UNREAD
    control.write_text(report.model_copy(update={"newest_at": None}).model_dump_json())
    assert host_backup.control_backup_refusal(now) == BackupRefusal.OVERDUE
    control.write_text(report.model_dump_json())
    assert host_backup.control_backup_refusal(report.valid_until) == BackupRefusal.UNREAD
    assert host_backup.control_backup_refusal(now) is None
    other.write_text(report.model_copy(update={"newest_at": None}).model_dump_json())
    assert host_backup.control_backup_refusal(now) == BackupRefusal.UNREAD


def test_control_backup_wait_has_the_release_retry_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LAUNCHPLANE_CONTROL_DATASET", raising=False)
    with pytest.raises(SystemExit) as stopped:
        host_backup.require_control_backup()
    assert stopped.value.code == 75
