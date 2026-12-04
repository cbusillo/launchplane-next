from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from docker.models.containers import Container

from launchplane import control_backup
from launchplane.backup import BackupFacts, ControlBackupStatus, Snapshot
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import new_generation
from launchplane.replication import ReplicaBase
from launchplane.storage import Storage


def test_control_backup_refuses_an_empty_pgdata(tmp_path: Path) -> None:
    with pytest.raises(ContainerHostRefused, match="has no PG_VERSION"):
        control_backup.require_database(Container(), tmp_path)


def test_control_backup_refuses_a_cluster_other_than_the_running_database(tmp_path: Path) -> None:
    (tmp_path / "PG_VERSION").touch()
    with (
        patch.object(control_backup, "require_mount"),
        patch.object(
            control_backup,
            "read",
            side_effect=["Database system identifier: 123", f"{control_backup.PGDATA}\n456"],
        ),
        pytest.raises(ContainerHostRefused, match="different cluster"),
    ):
        control_backup.require_database(Container(), tmp_path)


def snapshot(root: str, guid: str) -> Snapshot:
    generation = new_generation()
    facts = BackupFacts(
        product=control_backup.PRODUCT,
        lane="production",
        data_set=control_backup.DATA_SET,
        generation=generation,
        build="sample",
        settings_revision="",
        files=True,
    )
    return Snapshot(f"{root}/{control_backup.DATA_SET}@{generation}", guid, datetime.now(UTC).replace(microsecond=0), facts)


def test_missing_receipt_retries_a_recent_capture_but_replaces_an_old_one() -> None:
    storage = Storage("source", lambda *_: "")
    previous = ControlBackupStatus(intact=False)
    recent = snapshot("source", "10")
    old = replace(recent, created=recent.created - timedelta(days=3))
    fresh = snapshot("source", "20")

    with patch.object(control_backup, "guarded_capture", return_value=fresh) as capture:
        assert control_backup.snapshot_to_send(storage, recent, previous) == recent
        capture.assert_not_called()
        assert control_backup.snapshot_to_send(storage, old, previous) == fresh
        capture.assert_called_once_with(storage)


def test_lost_incremental_base_starts_a_new_full_receive_under_the_same_source_lineage() -> None:
    original = snapshot("source", "10")
    next_copy = snapshot("source", "20")
    old_name = f"control-44-{original.facts.generation}"
    remote = f"target/{old_name}"
    previous = f"{remote}@{original.facts.generation}"

    def storage_answers(*args: str) -> str:
        match args[:2]:
            case ("zfs", "list"):
                return (
                    f"{remote}\t-\tno\tnone\tlaunchplane/production\t-\t-\t-\t-\t-\n"
                    f"{previous}\t-\t-\t-\tlaunchplane/production\t-\t-\t-\t-\t-\n"
                )
            case ("zfs", "get"):
                return (
                    f"{previous}\tguid\t{original.guid}\t-\n"
                    f"{previous}\tcreation\t{int(original.created.timestamp())}\t-\n"
                    f"{previous}\tlaunchplane:backup\t{original.facts.model_dump_json()}\treceived\n"
                )
            case ("zpool", "status"):
                return '{"pools":{"target":{"error_count":0}}}'
            case _:
                raise AssertionError(args)

    storage = Storage("target", storage_answers)
    found = control_backup.choose_destination(storage, "44", next_copy, [original, next_copy])
    assert found.name == old_name
    assert isinstance(found.base, ReplicaBase)

    without_base = control_backup.choose_destination(storage, "44", next_copy, [next_copy])
    assert without_base.name.startswith("control-44-")
    assert without_base.name != old_name
    assert without_base.base is None
