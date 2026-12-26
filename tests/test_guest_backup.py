import base64
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, patch

import pytest
import requests

from launchplane.backup import BackupFacts
from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT
from launchplane.docker_answers import tar_of
from launchplane.guest_backup import (
    RELEASE_NOTES,
    GuestBackup,
    GuestBackupError,
    GuestBackupTaskFailed,
    GuestBackupUnavailable,
    ReleaseWindow,
    tar_chunks,
)
from launchplane.instance import new_generation
from launchplane.steps import OverlayStep

CONTROL_BACKUP = Path(__file__).resolve().parents[1] / "deploy/odoo/production/control-backup.py"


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


def test_unavailable_proxmox_is_distinct_from_a_refused_or_unreadable_check(guest: GuestBackup) -> None:
    response = requests.Response()
    with patch.object(guest.session, "request", side_effect=requests.ConnectionError), pytest.raises(GuestBackupUnavailable):
        guest.ask("GET", f"{guest.guest}/config")
    response.status_code = 503
    with patch.object(guest.session, "request", return_value=response), pytest.raises(GuestBackupUnavailable):
        guest.ask("GET", f"{guest.guest}/config")
    response.status_code = 403
    with patch.object(guest.session, "request", return_value=response), pytest.raises(GuestBackupError) as refused:
        guest.ask("GET", f"{guest.guest}/config")
    assert not isinstance(refused.value, GuestBackupUnavailable)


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


def test_scheduled_backup_holds_the_guest_even_when_its_task_is_invisible(guest: GuestBackup, facts: BackupFacts) -> None:
    locked = True

    def pve(method: str, path: str, **_fields: str | int) -> object:
        if method == "GET":
            if path == f"{guest.guest}/config":
                return {"lock": "backup"} if locked else {}
            return []
        if locked:
            pytest.fail(f"Launchplane sent {method} {path} while another user's backup held the LXC.")
        return "UPID:release-backup"

    with patch.object(guest, "ask", side_effect=pve):
        with pytest.raises(GuestBackupUnavailable, match="backup"):
            guest.start_backup(facts)
        with pytest.raises(GuestBackupUnavailable, match="backup"):
            guest.snapshot(facts.snapshot_name, facts)
        locked = False
        assert guest.start_backup(facts) == "UPID:release-backup"


@pytest.mark.parametrize("state", ["running", "stalled", "just completed"])
def test_preparing_snapshot_checks_task_and_rereads_if_it_may_have_finished(
    guest: GuestBackup, facts: BackupFacts, state: str
) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G"}
    snapshot = volumes | {"description": facts.model_dump_json()}
    preparing = snapshot | {"snapstate": "prepare"}
    active = [{"type": "vzsnapshot", "id": str(guest.vmid)}] if state == "running" else []
    with patch.object(guest, "ask", side_effect=[volumes, preparing, active, snapshot if state == "just completed" else preparing]):
        if state == "just completed":
            guest.check_snapshot("candidate", facts)
        else:
            with pytest.raises(GuestBackupError) as caught:
                guest.check_snapshot("candidate", facts)
            assert isinstance(caught.value, GuestBackupUnavailable) is (state == "running")


def test_snapshot_refuses_a_host_bind_mount(guest: GuestBackup, facts: BackupFacts) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G", "mp0": "/var/other-data,mp=/files"}
    snapshot = volumes | {"description": facts.model_dump_json()}
    with patch.object(guest, "ask", side_effect=[volumes, snapshot]), pytest.raises(GuestBackupError):
        guest.check_snapshot("candidate", facts)


def test_storage_binding_rejects_a_data_mount_skipped_by_pbs(guest: GuestBackup) -> None:
    volumes = {"rootfs": "bed:guest-root,size=2G", "mp0": "bed:guest-data,mp=/srv/launchplane/data,backup=0"}
    with patch.object(guest, "ask", return_value=volumes), pytest.raises(GuestBackupError):
        guest.bind_data_volume("pool/data/guest-data")


def test_storage_binding_accepts_the_root_of_a_proxmox_linked_clone(guest: GuestBackup) -> None:
    volume = "bed:basevol-291-disk-0/subvol-301-disk-0"
    config = {"rootfs": f"{volume},size=200G"}
    with patch.object(guest, "ask", return_value=config):
        guest.bind_data_volume("pool/guests/subvol-301-disk-0")

    assert guest.data_volume == ("rootfs", volume)


def test_storage_binding_rejects_a_skipped_mount_sharing_the_root_disk_name(guest: GuestBackup) -> None:
    disk = "subvol-301-disk-0"
    config = {"rootfs": f"fast:{disk},size=2G", "mp0": f"bulk:{disk},mp=/srv/launchplane/data,backup=0"}
    with patch.object(guest, "ask", return_value=config), pytest.raises(GuestBackupError):
        guest.bind_data_volume(f"bulkpool/{disk}")


def test_storage_binding_rejects_another_guests_root_even_with_the_same_hostname(guest: GuestBackup) -> None:
    volumes = {"hostname": "fixture", "rootfs": "bed:other-root,size=2G"}
    with patch.object(guest, "ask", return_value=volumes), pytest.raises(GuestBackupError):
        guest.bind_data_volume("pool/data/fixture-root[/srv/launchplane/data]")


STATE_FOLDER = "/var/lib/docker/volumes/launchplane-production-state-bot/_data"


@pytest.mark.parametrize(
    ("mounts", "covered"),
    [
        ({}, "rootfs"),
        ({"mp0": "bed:docker,mp=/var/lib/docker,backup=1"}, "mp0"),
        ({"mp0": "bed:var,mp=/var,backup=1", "mp1": "bed:other,mp=/srv/other"}, "mp0"),
        ({"mp0": "bed:docker,mp=/var/lib/docker"}, None),
        ({"mp0": "bed:var,mp=/var,backup=0"}, None),
        ({"mp0": "bed:var,mp=/var,backup=1", "mp1": "bed:docker,mp=/var/lib/docker,backup=0"}, None),
        ({"mp0": "bed:volumes,mp=/var/lib/docker/volumes"}, None),
        ({"mp0": "/srv/host-docker,mp=/var/lib/docker,backup=1"}, None),
    ],
)
def test_a_bot_backup_covers_the_volume_holding_its_state_or_refuses(
    guest: GuestBackup, mounts: dict[str, str], covered: str | None
) -> None:
    config = {"rootfs": "bed:root,size=8G"} | mounts
    with patch.object(guest, "ask", return_value=config):
        if covered is None:
            with pytest.raises(GuestBackupError, match="backup=1"):
                guest.bind_folder(STATE_FOLDER)
            return
        guest.bind_folder(STATE_FOLDER)
    assert guest.data_volume == (covered, config[covered].partition(",")[0])


@pytest.mark.parametrize("archived_filestore", [False, True])
def test_control_release_checks_the_archive_for_a_separate_filestore(
    guest: GuestBackup, facts: BackupFacts, archived_filestore: bool
) -> None:
    check_release = run_path(str(CONTROL_BACKUP))["check_release"]
    name = f"lp-{facts.generation}"
    config = {"rootfs": "bed:database,size=2G", "mp0": "bed:filestore,mp=/srv/files,backup=1"}
    archive = f"rootfs: {config['rootfs']}\n"
    if archived_filestore:
        archive += f"mp0: {config['mp0']}\n"
    notes = RELEASE_NOTES + base64.urlsafe_b64encode(facts.model_dump_json().encode()).decode()
    replies = {
        f"{guest.guest}/config": config,
        f"{guest.node}/storage/{guest.storage}/content": [
            {
                "vmid": guest.vmid,
                "volid": f"{guest.storage}:backup/ct/{guest.vmid}/fixture",
                "ctime": 1700000000,
                "size": 1024,
                "notes": notes,
            },
        ],
        f"{guest.node}/vzdump/extractconfig": archive,
        f"{guest.node}/tasks": [],
        f"{guest.guest}/snapshot": [{"name": name}],
        f"{guest.guest}/snapshot/{name}/config": config | {"description": facts.model_dump_json()},
    }

    def reply(_method: str, path: str, **_fields: str | int) -> object:
        return replies[path]

    with patch.object(guest, "ask", side_effect=reply) as exchange:
        if archived_filestore:
            check_release(guest, facts, ["pool/database", "pool/filestore"])
        else:
            with pytest.raises(GuestBackupError):
                check_release(guest, facts, ["pool/database", "pool/filestore"])
    assert any(call.args[1] == f"{guest.guest}/snapshot/{name}/config" for call in exchange.call_args_list) == archived_filestore


def test_control_backup_stops_polling_when_pbs_is_still_running(guest: GuestBackup, facts: BackupFacts) -> None:
    script = run_path(str(CONTROL_BACKUP))
    with (
        patch.object(guest, "start_backup", return_value="UPID:backup"),
        patch.object(guest, "check_backup", side_effect=[None, AssertionError("Polled a task after reporting it running")]),
        pytest.raises(script["StorageBusy"]),
    ):
        script["check_release"](guest, facts, [])


def test_control_backup_retires_only_its_snapshots_older_than_two_healthy_releases(guest: GuestBackup, facts: BackupFacts) -> None:
    check_release = run_path(str(CONTROL_BACKUP))["check_release"]
    facts = facts.model_copy(update={"product": PRODUCT, "data_set": "control", "build": "serving"})
    snapshots: list[dict[str, object]] = []
    for order, build in enumerate(("old", "previous", "held", "serving", "candidate-build", "operator"), start=1):
        capture = facts.model_copy(update={"generation": f"{order:024x}", "release_build": build})
        snapshots.append(
            {
                "name": capture.snapshot_name if build != "operator" else "before-host-update",
                "description": capture.model_dump_json(),
                "snaptime": order if build != "operator" else 1,
            }
        )
    with (
        patch.object(guest, "start_backup", return_value=Mock(name="checked archive")),
        patch.object(guest, "snapshot", return_value=None),
        patch.object(guest, "list_snapshots", return_value=snapshots),
        patch.object(guest, "heavy_tasks", return_value=[]),
        patch.object(guest, "snapshot_config", return_value=snapshots[0]),
        patch.object(guest, "ask", return_value="UPID:deleted") as exchange,
        patch.object(guest, "confirm_removal"),
    ):
        check_release(guest, facts, [], ["serving", "previous"])
    old_name = snapshots[0]["name"]
    assert isinstance(old_name, str)
    exchange.assert_called_once_with("DELETE", f"{guest.guest}/snapshot/{old_name}")


def test_restore_stream_reads_only_the_checked_archives_data_set(guest: GuestBackup, facts: BackupFacts) -> None:
    from compression.zstd import compress
    from contextlib import nullcontext
    from io import BytesIO
    from unittest.mock import Mock

    facts = facts.model_copy(update={"registration": 19})
    notes = RELEASE_NOTES + base64.urlsafe_b64encode(facts.model_dump_json().encode()).decode()
    volume = f"pbs:backup/ct/{guest.vmid}/fixture"
    checked = {
        "vmid": guest.vmid,
        "volid": volume,
        "ctime": 1700000000,
        "size": 1024,
        "notes": notes,
        "verification": {"state": "ok"},
    }
    unchecked = checked | {"volid": f"pbs:backup/ct/{guest.vmid}/unchecked", "verification": None}
    foreign = checked | {"vmid": 999, "volid": "pbs:backup/ct/999/foreign"}
    other_facts = facts.model_copy(update={"registration": 20})
    other_notes = RELEASE_NOTES + base64.urlsafe_b64encode(other_facts.model_dump_json().encode()).decode()
    former = checked | {"volid": f"pbs:backup/ct/{guest.vmid}/former", "notes": other_notes}
    with patch.object(guest, "ask", return_value=[checked, unchecked, foreign, former]):
        [snapshot] = guest.checked_archives(19)
    assert snapshot.name == volume
    archive = tar_of("fixture", b"plain fixture")
    response = Mock(status_code=200, headers={"Content-Type": "application/octet-stream"}, raw=BytesIO(compress(archive)))
    with (
        patch.object(guest, "ask", side_effect=[[checked], [{"text": "root.mpxar.didx", "leaf": 0}]]),
        patch.object(guest.session, "get", return_value=nullcontext(response)) as download,
        guest.restore_data(snapshot) as stream,
    ):
        assert b"".join(stream) == archive
    query = download.call_args.kwargs["params"]
    assert query["volume"] == volume
    assert base64.b64decode(query["filepath"]) == f"/root.mpxar.didx/srv/launchplane/data/{facts.data_set}/plain".encode()
    assert download.call_args.kwargs["allow_redirects"] is False
    with (
        patch.object(guest, "ask", return_value=[unchecked]),
        pytest.raises(GuestBackupError, match="exact checked archive"),
        guest.restore_data(snapshot),
    ):
        pytest.fail("An unchecked archive was opened.")


def test_missing_tar_closing_blocks_refuse_the_staged_restore() -> None:
    archive = tar_of("fixture", b"plain fixture")
    assert b"".join(tar_chunks(iter((archive[:300], archive[300:])))) == archive
    with pytest.raises(GuestBackupError, match="closing blocks"):
        list(tar_chunks(iter([archive[:1024]])))


@pytest.mark.parametrize("exit_status", ["interrupted", "OK"])
def test_a_final_pbs_task_without_its_exact_archive_requires_a_new_request(
    guest: GuestBackup, facts: BackupFacts, exit_status: str
) -> None:
    ended = {"type": "vzdump", "id": str(guest.vmid), "status": "stopped", "exitstatus": exit_status}
    with patch.object(guest, "ask", side_effect=[ended, []]), pytest.raises(GuestBackupTaskFailed, match="new request"):
        guest.check_backup("UPID:fixture", facts)


def test_a_saved_bot_snapshot_can_have_a_capture_separate_from_its_release(facts: BackupFacts) -> None:
    saved = facts.model_copy(
        update={
            "generation": new_generation(),
            "capture": new_generation(),
            "registration": 7,
            "data_set": "",
            "files": False,
            "release_build": facts.build,
        }
    )
    row: dict[str, object] = {"name": saved.snapshot_name, "description": saved.model_dump_json(exclude_unset=True), "snaptime": 100}
    window = ReleaseWindow(saved.build, 50, 150)
    assert GuestBackup.release_snapshot(row, saved.product, 7, {saved.generation: window}) == saved


def test_pruning_requires_the_recorded_release_and_leaves_other_snapshots_alone(guest: GuestBackup, facts: BackupFacts) -> None:
    def release() -> BackupFacts:
        return facts.model_copy(update={"registration": 11, "generation": new_generation(), "release_settings": "candidate"})

    old, new, pin, foreign, replaced, unknown, pending = [release() for _ in range(7)]
    rows: list[dict[str, str | int]] = [
        {
            "name": f"lp-{entry.generation}",
            "description": entry.model_dump_json(),
            "snaptime": 42,
        }
        for entry in (old, new, pin, foreign, replaced, unknown, pending)
    ]
    rows[3]["description"] = foreign.model_copy(update={"registration": 12}).model_dump_json()
    rows[4]["snaptime"] = 100
    changing = rows[6]
    changing["snapstate"] = "prepare"
    rows.extend([{"name": "lp-manual"}, {"name": "operator", "description": old.model_dump_json()}, {"name": "current"}])
    releases = {item.generation: ReleaseWindow(item.release_build or "", 30, 50) for item in (old, foreign, replaced, pending)}
    missing = rows.pop(1)
    busy = True
    statuses = [
        {"status": "running"},
        {"type": "vzdelsnapshot", "id": str(guest.vmid), "status": "stopped", "exitstatus": "OK"},
    ]
    deleted: list[str] = []

    def reply(method: str, path: str, **_fields: str | int) -> object:
        if path == f"{guest.node}/tasks":
            return [{"type": "vzdump"}] if busy else []
        if path.endswith("/status"):
            return statuses.pop(0)
        if path.endswith("/snapshot"):
            return rows.copy()
        if method == "DELETE":
            deleted.append(path)
            rows.pop(0)
            return "UPID:delete"
        if path.endswith("/config"):
            return rows[0] | {"rootfs": "bed:guest-root,size=2G"}
        raise AssertionError(path)

    with patch.object(guest, "ask", side_effect=reply):
        with pytest.raises(GuestBackupError):
            guest.prune_snapshots(facts.product, 11, new.generation, releases)
        rows.append(missing)
        assert not guest.prune_snapshots(facts.product, 11, new.generation, releases)
        assert not deleted
        busy = False
        with pytest.raises(GuestBackupUnavailable):
            guest.prune_snapshots(facts.product, 11, new.generation, releases)
        assert not statuses
        rows.remove(changing)
        assert guest.prune_snapshots(facts.product, 11, new.generation, releases)
    assert deleted == [f"{guest.guest}/snapshot/lp-{old.generation}"]


@pytest.mark.parametrize("lane", ["testing", "preview-9"])
def test_disposable_overlay_seals_both_parts_without_a_guest_backup(facts: BackupFacts, lane: str) -> None:
    host = ContainerHost(Mock(), "scratch")
    storage = Mock()
    host.storage = storage
    step = OverlayStep("seal", facts.data_set, "copy", facts.model_copy(update={"lane": lane}))
    with patch.object(host, "require_idle_storage"), patch.object(host, "open_guest_backup") as guest:
        host.overlay_step(step)
    guest.assert_not_called()
    assert [call.args[3] for call in storage.overlay.call_args_list if call.args[0] == "seal"] == ["database", "files"]


def test_seal_polls_its_own_snapshot_until_it_can_verify_the_merge(guest: GuestBackup, facts: BackupFacts) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G"}
    task = {"type": "vzsnapshot", "id": str(guest.vmid)}
    host = ContainerHost(Mock(), "bed")
    host.guest_backup = guest
    storage = Mock()
    storage.filesystem.return_value = "pool/owned-data"
    host.storage = storage
    with (
        patch.object(host, "require_idle_storage"),
        patch.object(guest, "release_archive", return_value=object()),
        patch.object(
            guest,
            "ask",
            side_effect=[
                volumes,
                [],
                [],
                volumes,
                "UPID:slow-snapshot",
                task | {"status": "running"},
                task | {"status": "stopped", "exitstatus": "OK"},
                volumes,
                volumes | {"description": facts.model_dump_json()},
            ],
        ),
    ):
        host.overlay_step(OverlayStep("seal", facts.data_set, "copy", facts))
    storage.overlay.assert_called()


def test_existing_release_snapshot_is_checked_even_when_another_guest_starts_a_backup(
    guest: GuestBackup, facts: BackupFacts
) -> None:
    volumes = {"rootfs": "bed:owned-data,size=2G"}
    snapshot = {"name": facts.snapshot_name}
    config = volumes | {"description": facts.model_dump_json()}
    with (
        patch.object(guest, "list_snapshots", return_value=[snapshot]),
        patch.object(guest, "storage_busy", return_value=True) as busy,
        patch.object(guest, "ask", side_effect=[volumes, config]) as exchange,
    ):
        assert guest.snapshot(facts.snapshot_name, facts) is None
    assert all(call.args[0] == "GET" for call in exchange.call_args_list)
    busy.assert_not_called()


def test_a_person_can_open_a_scheduled_backup_that_no_release_may_use(guest: GuestBackup, facts: BackupFacts) -> None:
    expected = facts.model_copy(update={"registration": 19, "build": "", "release_build": None})
    noted = facts.model_copy(update={"registration": 19, "data_set": "earlier"})
    notes = RELEASE_NOTES + base64.urlsafe_b64encode(noted.model_dump_json().encode()).decode()
    scheduled = {"vmid": guest.vmid, "volid": f"pbs:backup/ct/{guest.vmid}/scheduled", "ctime": 1700000000, "size": 1024}
    release = scheduled | {"volid": f"pbs:backup/ct/{guest.vmid}/release", "notes": notes}
    damaged = scheduled | {"volid": f"pbs:backup/ct/{guest.vmid}/damaged", "verification": {"state": "failed"}}
    unfinished = scheduled | {"volid": f"pbs:backup/ct/{guest.vmid}/unfinished", "size": 0}
    with patch.object(guest, "ask", return_value=[scheduled, release, damaged, unfinished]):
        assert guest.checked_archives(19) == []
        opened = guest.opened_backup(str(scheduled["volid"]), expected)
        assert opened is not None
        assert guest.still_lists(opened)
        from_release = guest.opened_backup(str(release["volid"]), expected)
        assert from_release is not None
        assert guest.still_lists(from_release)
        for missing in (damaged, unfinished, scheduled | {"volid": "pbs:backup/ct/999/foreign"}):
            assert guest.opened_backup(str(missing["volid"]), expected) is None
    assert (opened.facts.data_set, from_release.facts.data_set) == ("original", "earlier")
    assert not from_release.is_from_production(noted)
    with patch.object(guest, "ask", return_value=[]):
        assert not guest.still_lists(opened)


def test_a_backup_without_the_sites_data_folder_is_not_offered_to_testing(guest: GuestBackup, facts: BackupFacts) -> None:
    listed = {"vmid": guest.vmid, "volid": f"pbs:backup/ct/{guest.vmid}/scheduled", "ctime": 1700000000, "size": 1024}
    with patch.object(guest, "ask", return_value=[listed]):
        opened = guest.opened_backup(str(listed["volid"]), facts)
    assert opened is not None
    root = "/root.pxar.didx"
    tree = {"/": ["root.pxar.didx"], root: ["srv"], f"{root}/srv": ["launchplane"], f"{root}/srv/launchplane": ["data"]}

    def ask(_method: str, _path: str, *, volume: str, filepath: str) -> list[dict[str, object]]:
        folder = filepath if filepath == "/" else base64.b64decode(filepath).decode()
        if volume != opened.name or folder not in tree:
            pytest.fail("Proxmox answers a missing folder with a server error.")
        return [{"text": name, "leaf": 0} for name in tree[folder]]

    with patch.object(guest, "ask", side_effect=ask):
        tree[f"{root}/srv/launchplane/data"] = ["original"]
        assert guest.holds_data(opened)
        tree[f"{root}/srv/launchplane/data"] = ["another"]
        assert not guest.holds_data(opened)
        tree[f"{root}/srv"] = []
        assert not guest.holds_data(opened)
