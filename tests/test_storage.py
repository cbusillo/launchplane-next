import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from socket import socketpair
from unittest.mock import Mock
from uuid import UUID

import pytest
from docker.errors import APIError
from requests import Response

from launchplane import zfs_clone
from launchplane.backup import BackupFacts, Snapshot, expired, snapshots_from_zfs
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import DATA_SET_LABEL, ContainerHostError, ContainerHostRefused, ReplicaDamaged
from launchplane.instance import DataSet
from launchplane.odoo import SCRUB_FILES
from launchplane.replication import BackupSpaceRefused, exec_socket, require_transfer_room, stop_streams, verify_source
from launchplane.steps import CloneDataSet, RestoreDataSet
from launchplane.storage import DATA, HELPER_IMAGE, RefreshPins, Storage
from launchplane.zfs_clone import BACKUP, BIRTH, COPY_OWNER, OWNER, Filesystem
from tests.pretend_host import GENERATION


def test_backup_transfer_can_send_and_stop_through_the_docker_unix_stream() -> None:
    local, peer = socketpair()
    with local, peer:
        peer.settimeout(1)
        wrapper = local.makefile("rwb", buffering=0)
        response = Response()
        underlying = Mock()
        underlying.close.side_effect = wrapper.close
        response.raw = underlying
        vars(wrapper)["_response"] = response
        with exec_socket(wrapper) as stream:
            stream.sendall(b"backup")
            assert peer.recv(6) == b"backup"
            stop_streams(stream)
            assert peer.recv(1) == b""
        underlying.close.assert_called_once()
        assert wrapper.closed


class Scratch:
    def __init__(self) -> None:
        self.rows = {"pool/guest": ["-", "no", "none", "-", "-"]}
        self.changed: list[str] = []

    def run(self, program: str, verb: str, *args: str) -> str:
        if program == "clone-data":
            try:
                zfs_clone.clone(self.run, verb, *args)
            except ValueError as error:
                raise ContainerHostRefused(str(error)) from error
            return ""
        if program == "mkdir":
            return ""
        if verb == "list":
            return "\n".join("\t".join([name, *fields]) for name, fields in self.rows.items())
        self.changed.append(verb)
        name = args[-1]
        properties = dict(arg.split("=", 1) for arg in args if "=" in arg)
        if verb in {"clone", "create"}:
            self.rows[name] = [
                args[-2] if verb == "clone" else "-",
                "yes",
                properties["mountpoint"],
                properties[OWNER],
                properties.get(BIRTH, "-"),
            ]
        elif verb == "snapshot":
            self.rows[name] = ["-", "-", "-", "shop/testing", properties[BIRTH]]
        elif verb == "destroy":
            del self.rows[name]
        else:
            raise AssertionError(verb)
        return ""


def test_a_lost_snapshot_or_clone_reply_reuses_the_same_pair_and_proves_its_origin_and_mount() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    copy = CloneDataSet("shop", "testing", "old", "new", GENERATION, ("database-vol", "file-vol"))
    snapshot = f"pool/guest/old@{GENERATION}"
    guest.run("zfs", "snapshot", "-o", f"{BIRTH}={GENERATION}", snapshot)
    storage.clone(copy)
    storage.clone(copy)
    assert guest.changed == ["create", "snapshot", "clone"]
    found = DataSet(
        product="shop", lane="testing", data_set="new", copy_of="old", generation=GENERATION, volumes=(), databases=(), networks=()
    )
    assert storage.ready(storage.inventory(), found)
    for origin, path in (("pool/guest/foreign@snap", str(DATA / "new")), (snapshot, "/other")):
        guest.rows["pool/guest/new"][:3] = [origin, "yes", path]
        assert not storage.ready(storage.inventory(), found)
        with pytest.raises(ContainerHostRefused):
            storage.clone(copy)
    assert guest.changed == ["create", "snapshot", "clone"]


def test_a_snapshot_name_collision_cannot_supply_a_clone() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    guest.rows[f"pool/guest/old@{GENERATION}"] = ["-", "-", "-", "-", "-"]
    with pytest.raises(ContainerHostRefused, match="another operation"):
        storage.clone(CloneDataSet("shop", "testing", "old", "new", GENERATION, ("db",)))
    assert guest.changed == ["create"]


@pytest.mark.parametrize(
    ("reason", "clears"),
    [
        pytest.param("dataset is busy", True, id="mount-released"),
        pytest.param("dataset is busy", False, id="mount-still-held"),
        pytest.param("permission denied", False, id="other-refusal"),
    ],
)
def test_retiring_a_dataset_allows_a_busy_mount_to_clear_without_ignoring_a_refusal(
    monkeypatch: pytest.MonkeyPatch, reason: str, clears: bool
) -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "data", "database", fresh=True)
    found = DataSet(product="shop", lane="testing", data_set="data", volumes=(), databases=(), networks=())
    name = storage.name(found.data_set)
    refusal = ContainerHostRefused(f"Storage could not complete zfs: cannot destroy '{name}': {reason}")
    destroy = Mock(side_effect=[refusal, ""] if clears else refusal)
    monkeypatch.setattr("launchplane.storage.sleep", Mock())

    def run(*args: str) -> str:
        if args == ("zfs", "destroy", name):
            destroy()
        return guest.run(*args)

    retiring = Storage(storage.root, run)
    if clears:
        retiring.remove(found)
        assert name not in retiring.inventory()
        assert destroy.call_count == 2
    else:
        with pytest.raises(ContainerHostRefused) as stopped:
            retiring.remove(found)
        assert stopped.value is refusal
        assert name in retiring.inventory()
        if reason == "dataset is busy":
            assert 1 < destroy.call_count < 10
        else:
            destroy.assert_called_once()


def test_a_damaged_restore_origin_marks_the_pair_unverified_without_breaking_inventory() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    origin = f"pool/guest/replica@{GENERATION}-damaged"
    guest.rows[origin] = ["-", "-", "-", "shop/production", GENERATION]
    guest.rows["pool/guest/restored"] = [origin, "yes", str(DATA / "restored"), "shop/testing", GENERATION, "42", "yes"]
    restored = DataSet(
        product="shop",
        lane="testing",
        data_set="restored",
        copy_of="replica",
        generation=GENERATION,
        volumes=(),
        databases=(),
        networks=(),
    )
    assert not storage.ready(storage.inventory(), restored)


def test_a_promoted_clone_requires_its_birth_snapshot_to_belong_to_the_same_operation() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    storage.clone(CloneDataSet("shop", "testing", "old", "new", GENERATION, ("db",)))
    found = DataSet(
        product="shop", lane="testing", data_set="new", copy_of="old", generation=GENERATION, volumes=(), databases=(), networks=()
    )
    snapshot = guest.rows.pop(f"pool/guest/old@{GENERATION}")
    guest.rows[f"pool/guest/new@{GENERATION}"] = snapshot
    guest.rows["pool/guest/new"][0] = "-"
    assert storage.ready(storage.inventory(), found)
    snapshot[-1] = "-"
    assert not storage.ready(storage.inventory(), found)


def test_a_source_database_waits_if_its_old_snapshot_cannot_be_stopped_and_leaves_other_helpers_alone() -> None:
    storage = Storage("pool/guest", Scratch().run)

    def helper(data_set: str) -> Mock:
        command = ["python3", "-c", "helper", "clone-data", storage.root, storage.name(data_set)]
        return Mock(attrs={"Config": {"Image": HELPER_IMAGE, "Cmd": command}})

    other, pending = helper("other"), helper("source")
    pending.remove.side_effect = APIError("storage helper removal is still pending")
    client = Mock()
    client.containers.list.return_value = [other, pending]
    host = ContainerHost(client, "scratch")
    host.storage = storage
    database = Mock(labels={DATA_SET_LABEL: "source"})
    with pytest.raises(ContainerHostError, match="Could not confirm"):
        host.start_set_up(database)
    other.remove.assert_not_called()
    database.start.assert_not_called()


def test_a_full_repair_does_not_count_twice_toward_the_last_two_retained_releases() -> None:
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
    oldest = Snapshot("oldest", "1", now - timedelta(days=60), facts)
    older = Snapshot("older", "2", now - timedelta(days=50), facts)
    latest = Snapshot("latest", "3", now - timedelta(days=40), facts)
    repair = Snapshot("repair", latest.guid, latest.created, facts, received=True)
    assert expired([oldest, older, latest, repair], now) == [oldest]
    assert expired([oldest, older, latest, repair], now - timedelta(days=40)) == []


def test_pruning_an_expired_failed_release_keeps_the_protected_recovery_point() -> None:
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
    snapshots = [
        Snapshot(name, str(number), now - timedelta(days=90 - number), facts.model_copy(update={"generation": name}))
        for number, name in enumerate(("healthy", "failed", "newer", "newest"))
    ]
    run = Mock()
    storage = Storage("tank/storage", run)
    storage.prune_snapshots(snapshots, now, eligible={"failed", "newer"})
    run.assert_called_once_with("zfs", "destroy", "-d", "failed")
    run.reset_mock()
    storage.prune_snapshots(snapshots, now, keep_generation="healthy")
    run.assert_called_once_with("zfs", "destroy", "-d", "failed")


@pytest.mark.parametrize("received", [False, True], ids=["capture", "staging"])
def test_refresh_sweep_protects_review_active_and_release_points_and_retries_a_lost_reply(
    monkeypatch: pytest.MonkeyPatch, received: bool
) -> None:
    now = datetime.now(UTC)
    storage = Storage("pool/guest", Mock())
    parent = storage.name(f"replica-12-{GENERATION}" if received else "production")
    owner = "shop/production"
    inventory = {parent: Filesystem(parent, "-", "no", "none", owner, "-", canmount="off")}
    copies: dict[str, Snapshot] = {}

    def add(number: int, **changes: object) -> Snapshot:
        generation = str(UUID(int=number))
        name = f"{parent}@{generation}"
        facts = BackupFacts(
            product="shop",
            lane="production",
            data_set="production",
            generation=generation,
            build="shop:one",
            settings_revision="one",
            files=True,
            registration=12,
        ).model_copy(update=changes)
        copy = Snapshot(name, str(number), now - timedelta(days=2), facts, received, "shop/testing" if received else None)
        inventory[name] = Filesystem(name, "-", "-", "-", owner, generation)
        copies[name] = copy
        return copy

    old = add(1)
    reviewed = add(2)
    active = add(3)
    release = add(4, release_settings="replacement")
    foreign = add(5, registration=23)
    shared_guid = add(6)
    other_side = replace(shared_guid, received=not received, copy_owner=None if received else "shop/testing")
    copies[other_side.name] = other_side
    depended_on = add(7)
    child = storage.name("kept-test")
    inventory[child] = Filesystem(child, depended_on.name, "yes", str(DATA / "kept-test"), "shop/testing", "-", kept="yes")
    pins = RefreshPins(
        sources=frozenset({(reviewed.guid, reviewed.facts)}),
        copies=frozenset({(reviewed.name, reviewed.guid)}),
        generations=frozenset(copy.facts.generation for copy in copies.values()),
        active=frozenset({active.facts.generation}),
    )

    def run(*args: str) -> str:
        if args[1] == "get":
            return "-"
        if args[1] == "list":
            return "\n".join(name for name in inventory if name.startswith(parent + "@"))
        assert args == ("zfs", "destroy", old.name) or args == ("zfs", "destroy", depended_on.name)
        del inventory[args[-1]]
        del copies[args[-1]]
        raise ContainerHostError("Reply lost after ZFS destroyed the snapshot.")

    storage = Storage(storage.root, run)
    monkeypatch.setattr(Storage, "inventory", Mock(side_effect=inventory.copy))

    def list_backups(_product: str, _inventory: zfs_clone.Inventory) -> list[Snapshot]:
        return list(copies.values())

    monkeypatch.setattr(Storage, "backups_in", Mock(side_effect=list_backups))
    monkeypatch.setattr(Storage, "read_backup", Mock(side_effect=copies.__getitem__))
    monkeypatch.setattr(Storage, "reported_replica_damage", Mock(return_value=frozenset()))

    for _ in range(2):
        storage.prune_refresh_copies("shop", 12, now, pins, received=received, discard=None)
    assert old.name not in inventory
    assert {reviewed.name, active.name, release.name, foreign.name, shared_guid.name, depended_on.name} <= inventory.keys()
    del inventory[child]
    storage.prune_refresh_copies("shop", 12, now, pins, received=received, discard=depended_on.facts.generation)
    assert (depended_on.name in inventory) == received


def test_cancel_after_incremental_receive_keeps_the_newest_point_and_source_base(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    parent = f"pool/guest/replica-12-{GENERATION}"
    earlier, cancelled = GENERATION, str(UUID(int=2))
    facts = BackupFacts(
        product="shop",
        lane="production",
        data_set="production",
        generation=earlier,
        build="one",
        settings_revision="one",
        files=True,
        registration=12,
    )
    old = Snapshot(f"{parent}@{earlier}", "1", now - timedelta(hours=1), facts, True, "shop/testing")
    head = Snapshot(f"{parent}@{cancelled}", "2", now, facts.model_copy(update={"generation": cancelled}), True, "shop/testing")
    inventory = {
        parent: Filesystem(parent, "-", "no", "none", "shop/production", "-", canmount="off"),
        old.name: Filesystem(old.name, "-", "-", "-", "shop/production", earlier),
        head.name: Filesystem(head.name, "-", "-", "-", "shop/production", cancelled),
    }

    def read(*args: str) -> str:
        return f"{old.name}\n{head.name}" if args[1] == "list" else "-"

    run = Mock(side_effect=read)
    storage = Storage("pool/guest", run)
    monkeypatch.setattr(Storage, "inventory", Mock(return_value=inventory))
    monkeypatch.setattr(Storage, "backups_in", Mock(return_value=[head, old]))
    monkeypatch.setattr(Storage, "read_backup", Mock(return_value=head))
    monkeypatch.setattr(Storage, "reported_replica_damage", Mock(return_value=frozenset()))
    pins = RefreshPins(copies=frozenset({(old.name, old.guid)}), generations=frozenset({earlier, cancelled}))
    bases = storage.prune_refresh_copies("shop", 12, now, pins, received=True, discard=cancelled)
    assert bases == {(head.guid, head.facts)}
    assert not any(call.args[:2] == ("zfs", "destroy") for call in run.call_args_list)


def test_detaching_or_deleting_a_preview_cannot_destroy_a_review_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    root = "pool/guest"
    testing, preview = f"{root}/testing", f"{root}/preview"
    point = f"{testing}@{GENERATION}"
    entries = {
        testing: Filesystem(testing, "-", "yes", str(DATA / "testing"), "shop/testing", GENERATION, restored="14"),
        point: Filesystem(point, "-", "-", "-", "shop/testing", GENERATION),
        preview: Filesystem(preview, point, "yes", str(DATA / "preview"), "shop/pr-7", GENERATION),
    }

    def run(*args: str) -> str:
        if args[1] == "set":
            entries[testing] = replace(entries[testing], retired="yes", mounted="no", path="none")
        elif args[1] == "list":
            return point if point in entries else ""
        elif args[1] == "get":
            return "on"
        elif args[1] == "destroy":
            del entries[args[-1]]
        else:
            assert args == ("zfs", "rollback", point)
        return ""

    storage = Storage(root, run)
    monkeypatch.setattr(Storage, "inventory", Mock(side_effect=entries.copy))
    monkeypatch.setattr(Storage, "read_backups", Mock(return_value=[]))
    pins = RefreshPins(copies=frozenset({(f"{root}/staging@{GENERATION}", "14")}))
    displaced = DataSet(product="shop", lane="testing", data_set="testing", networks=(), volumes=(), databases=())
    published_preview = displaced.model_copy(update={"lane": "pr-7", "data_set": "preview"})
    storage.remove(displaced, displaced=True, pins=pins)
    assert entries[testing].mounted == "no" and point in entries
    with pytest.raises(ContainerHostRefused, match="release review"):
        storage.remove(displaced, pins=pins)
    with pytest.raises(ContainerHostRefused, match="release review"):
        storage.remove(published_preview, pins=pins)
    storage.remove(published_preview)
    assert not entries


@pytest.mark.parametrize("args", [["-p", "tank/data@current"], ["-p", "-i", "tank/data@base", "tank/data@current"], ["-t", "token"]])
def test_full_incremental_and_resumed_sends_refuse_when_the_stream_does_not_fit(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    estimate = Mock(return_value="size\t1025")
    space = Mock(return_value="1024")
    monkeypatch.setattr(Storage, "inventory", Mock(return_value={}))
    with pytest.raises(BackupSpaceRefused, match="enough free space"):
        require_transfer_room(
            Storage("tank/guest", estimate), Storage("pool/guest", space), ["zfs", "send", *args], "pool/guest/copy"
        )
    estimate.assert_called_once_with("zfs", "send", "-nP", *args)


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


def test_native_copy_owner_distinguishes_staging_from_a_release_point() -> None:
    name = f"pool/guest/staged@{GENERATION}"
    facts = BackupFacts(
        product="shop",
        lane="production",
        data_set="data",
        generation=GENERATION,
        build="shop:one",
        settings_revision="one",
        files=True,
        registration=12,
        release_build="shop:two",
    )
    now = int(datetime.now(UTC).timestamp())
    rows = (
        ("guid", "42", "-"),
        ("creation", str(now), "-"),
        (BACKUP, facts.model_dump_json(), "local"),
        (COPY_OWNER, "shop/testing", "local"),
    )
    [copy] = snapshots_from_zfs("\n".join("\t".join((name, *row)) for row in rows))
    assert copy.received
    assert copy.copy_owner == "shop/testing"
    parent = name.partition("@")[0]
    assert Storage.is_private_replica(copy, {parent: Filesystem(parent, "-", "no", "none", "shop/production", "-", canmount="off")})
    storage = Mock(spec=Storage)
    storage.backup_generation.return_value = GENERATION
    storage.read_backups.return_value = [copy]
    with pytest.raises(ContainerHostRefused, match="source no longer has the requested backup snapshot"):
        verify_source(storage, copy, None)


@pytest.mark.parametrize(
    ("mounted", "path", "owner", "canmount", "copy_owner", "received", "lane"),
    [
        ("yes", "none", "shop/production", "off", "shop/testing", True, "testing"),
        ("no", "/public", "shop/production", "off", "shop/testing", True, "testing"),
        ("no", "none", "other/production", "off", "shop/testing", True, "testing"),
        ("no", "none", "shop/production", "on", "shop/testing", True, "testing"),
        ("no", "none", "shop/production", "off", "other/testing", True, "testing"),
        ("no", "none", "shop/production", "off", None, False, "testing"),
        ("no", "none", "shop/production", "off", "shop/testing", True, "preview-1"),
        ("no", "none", "shop/production", "off", "shop/testing", True, "production"),
    ],
)
def test_raw_production_data_requires_private_staging_and_testing_lane(
    monkeypatch: pytest.MonkeyPatch,
    mounted: str,
    path: str,
    owner: str,
    canmount: str,
    copy_owner: str | None,
    received: bool,
    lane: str,
) -> None:
    run = Mock()
    storage = Storage("pool/guest", run)
    parent = storage.name("staged")
    snapshot = Snapshot(
        f"{parent}@{GENERATION}",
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
        received=received,
        copy_owner=copy_owner,
    )
    monkeypatch.setattr(Storage, "read_backup", Mock(return_value=snapshot))
    monkeypatch.setattr(
        Storage, "inventory", Mock(return_value={parent: Filesystem(parent, "-", mounted, path, owner, "-", canmount=canmount)})
    )
    with pytest.raises(ContainerHostRefused, match="private staging into testing"):
        storage.restore(snapshot, lane, "new", GENERATION)
    run.assert_not_called()


def test_a_raw_copy_cannot_enter_the_testing_host_without_the_scrub_path() -> None:
    client = Mock()
    host = ContainerHost(client, "scratch")
    snapshot = Snapshot(
        f"pool/guest/staged@{GENERATION}",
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
        copy_owner="shop/testing",
    )
    with pytest.raises(ContainerHostRefused, match="private scrub path"):
        host.restore_data_set(RestoreDataSet(snapshot, "shop", "testing", "new", GENERATION))
    assert not client.mock_calls


def test_preview_inherits_only_from_the_serving_data_sets_lineage_and_registration() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    root = storage.root
    replica = f"{root}/replica@{GENERATION}"
    saved = f"{root}/fresh@{GENERATION}"
    clone_base = f"{root}/fresh@build-clone"
    unserved = f"{root}/unserved@{GENERATION}"
    guest.rows.update(
        {
            replica: ["-", "-", "-", "shop/production", GENERATION],
            f"{root}/replica": ["-", "no", "none", "shop/production", "-"],
            f"{root}/fresh": [replica, "yes", str(DATA / "fresh"), "shop/testing", GENERATION],
            saved: ["-", "-", "-", "shop/testing", GENERATION],
            clone_base: ["-", "-", "-", "shop/testing", "build-clone"],
            f"{root}/rebuilt": [clone_base, "yes", str(DATA / "rebuilt"), "shop/testing", "build-clone"],
            unserved: ["-", "-", "-", "shop/testing", GENERATION],
        }
    )
    facts = BackupFacts(
        product="shop",
        lane="testing",
        data_set="fresh",
        generation=GENERATION,
        build="shop:one",
        settings_revision="current",
        files=True,
        registration=12,
    )
    now = datetime.now(UTC)
    checked = Snapshot(saved, "1", now, facts)
    pending = Snapshot(unserved, "2", now + timedelta(seconds=1), facts.model_copy(update={"data_set": "unserved"}))
    metadata = {saved: checked, unserved: pending}

    def read(_storage: Storage, *names: str) -> list[Snapshot]:
        return [metadata[name] for name in names if name in metadata]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Storage, "read_backups", read)
        for data_set in ("fresh", "rebuilt"):
            assert storage.testing_preview("shop", 12, data_set) == checked
            assert storage.testing_replica(storage.inventory(), "shop", data_set) == replica
        with pytest.raises(ContainerHostError, match="could not verify the mounted testing data set"):
            storage.testing_preview("shop", 12, "replica")
        assert storage.testing_preview("shop", 11, "fresh") is None
        guest.rows[f"{root}/fresh"].extend(["42", "yes"])
        del metadata[saved]
        with pytest.raises(ContainerHostError, match="could not read the checked snapshot"):
            storage.testing_preview("shop", 12, "fresh")
        del guest.rows[replica]
        with pytest.raises(ContainerHostError, match="could not read the origin"):
            storage.testing_replica(storage.inventory(), "shop", "fresh")
        guest.rows[f"{root}/fresh"][0] = "-"
        with pytest.raises(ContainerHostError, match="could not identify the replica"):
            storage.testing_replica(storage.inventory(), "shop", "fresh")
        with pytest.raises(ContainerHostError, match="could not verify the mounted testing data set"):
            storage.testing_preview("shop", 12, "missing")


@pytest.mark.parametrize(
    ("report", "damaged"),
    [
        ({"error_count": 0, "scan_stats": {"errors": 0}}, False),
        ({"error_count": 1, "errlist": ["pool/another/replica@copy:<0x42>"]}, False),
        ({"error_count": 1, "errlist": ["pool/guest/replica@parent:<0x42>"]}, True),
        ({"error_count": 1, "errlist": ["<metadata>:<0x42>"]}, True),
        ({"error_count": 0, "scan_stats": {"errors": 1}}, True),
    ],
)
def test_native_report_blocks_the_affected_replica_or_one_with_unlocated_errors(report: dict[str, object], damaged: bool) -> None:
    storage = Storage("pool/guest", Mock(return_value=json.dumps({"pools": {"pool": report}})))
    snapshot = "pool/guest/replica@child"
    if damaged:
        with pytest.raises(ReplicaDamaged, match="ZFS reports data errors"):
            storage.require_readable_replica(snapshot)
    else:
        storage.require_readable_replica(snapshot)
