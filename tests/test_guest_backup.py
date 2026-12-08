import base64
from unittest.mock import patch

import pytest
import requests

from launchplane.backup import BackupFacts
from launchplane.guest_backup import RELEASE_NOTES, GuestBackup, GuestBackupError


@pytest.fixture
def guest() -> GuestBackup:
    return GuestBackup(requests.Session(), "https://pve.example.invalid", "bed", "pbs", 220)


@pytest.fixture
def facts() -> BackupFacts:
    return BackupFacts(
        product="fixture",
        lane="production",
        data_set="original",
        generation="abcdef123",
        build="original-build",
        settings_revision="unchanged-settings",
        files=True,
        release_build="candidate-build",
    )


def test_backup_reuses_its_readable_archive_after_a_lost_reply(guest: GuestBackup, facts: BackupFacts) -> None:
    volume = f"{guest.storage}:backup/ct/{guest.vmid}/fixture"
    notes = RELEASE_NOTES + base64.urlsafe_b64encode(facts.model_dump_json().encode()).decode()
    row = {"vmid": guest.vmid, "volid": volume, "ctime": 1700000000, "size": 1024, "notes": notes}
    with patch.object(guest, "ask", side_effect=[[row], "rootfs: bed:owned-data,size=2G\n"]) as ask:
        backup = guest.start_backup(facts)
    assert backup is not None
    assert not isinstance(backup, str)
    assert backup.facts == facts
    assert all(call.args[0] == "GET" for call in ask.call_args_list)


def test_backup_waits_for_an_active_host_storage_job(guest: GuestBackup, facts: BackupFacts) -> None:
    with patch.object(guest, "ask", side_effect=[[], [{"type": "vzrestore"}]]) as ask:
        assert guest.start_backup(facts) is None
    assert all(call.args[0] == "GET" for call in ask.call_args_list)


def test_snapshot_with_pending_state_cannot_authorize_a_fold(guest: GuestBackup, facts: BackupFacts) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G"}
    snapshot = volumes | {"description": facts.model_dump_json(), "snapstate": "prepare"}
    with patch.object(guest, "ask", side_effect=[volumes, snapshot]), pytest.raises(GuestBackupError, match="snapshot requested"):
        guest.check_snapshot("candidate", facts)


def test_snapshot_refuses_a_host_bind_mount(guest: GuestBackup, facts: BackupFacts) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G", "mp0": "/var/other-data,mp=/files"}
    snapshot = volumes | {"description": facts.model_dump_json()}
    with patch.object(guest, "ask", side_effect=[volumes, snapshot]), pytest.raises(GuestBackupError, match="outside"):
        guest.check_snapshot("candidate", facts)
