import os
import re
import sys
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from launchplane.backup import BackupFacts, Snapshot
from launchplane.control_release import PRODUCT
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBackupUnavailable, GuestBinding


class StorageBusy(GuestBackupError):
    pass


class ControlSnapshot(NamedTuple):
    facts: BackupFacts
    captured: int
    description: str


def control_snapshot(row: dict[str, object]) -> ControlSnapshot | None:
    description, captured = row.get("description"), row.get("snaptime")
    if row.get("snapstate") or not isinstance(description, str) or not isinstance(captured, int):
        return None
    try:
        facts = BackupFacts.model_validate_json(description)
    except ValueError:
        return None
    if (
        (facts.product, facts.lane, facts.data_set, facts.registration) != (PRODUCT, "production", "control", None)
        or not facts.files
        or not facts.release_build
        or facts.capture is not None
        or not re.fullmatch(r"[0-9a-f]{24}", facts.generation)
        or row.get("name") != facts.snapshot_name
        or description.strip() != facts.model_dump_json(exclude_unset=True)
    ):
        return None
    return ControlSnapshot(facts, captured, description.strip())


def prune_snapshots(guest: GuestBackup, current: BackupFacts, healthy: list[str]) -> None:
    if len(healthy) != 2 or current.build != healthy[0]:
        return
    snapshots = [snapshot for row in guest.list_snapshots() if (snapshot := control_snapshot(row)) is not None]
    retained = [max((entry.captured for entry in snapshots if entry.facts.release_build == build), default=0) for build in healthy]
    for snapshot in snapshots:
        if snapshot.captured >= min(retained) or snapshot.facts.release_build in healthy or snapshot.facts == current:
            continue
        if guest.heavy_tasks():
            return
        name = snapshot.facts.snapshot_name
        if guest.snapshot_config(name, snapshot.description).get("snaptime") != snapshot.captured:
            raise GuestBackupError("The older control snapshot changed before cleanup.")
        task = guest.require_task(guest.ask("DELETE", f"{guest.guest}/snapshot/{name}"))
        guest.confirm_removal(name, task)


def check_archive(guest: GuestBackup, facts: BackupFacts, task: str) -> Snapshot:
    started = task or guest.start_backup(facts)
    if started is None:
        raise StorageBusy("Waiting for the host to finish its storage work.")
    if isinstance(started, str):
        if not task:
            sys.stdout.write(f"PBS task {started}\n")
            sys.stdout.flush()
        checked = guest.check_backup(started, facts)
        if checked is None:
            raise StorageBusy("Waiting for the control LXC's PBS backup to finish.")
        return checked
    return started


def check_release(
    guest: GuestBackup, facts: BackupFacts, mounts: list[str], healthy: list[str] | None = None, backup_task: str = ""
) -> None:
    for mount in mounts:
        guest.bind_data_volume(mount)
    archive = check_archive(guest, facts, backup_task)
    for mount in mounts[:-1]:
        guest.bind_data_volume(mount)
        if guest.release_archive(facts) is None:
            raise GuestBackupError("The control LXC's checked PBS archive is missing.")
    name = facts.snapshot_name
    if task := guest.snapshot(name, facts, wait_for_storage=True):
        guest.check_snapshot(name, facts, task)
    sys.stdout.write(f"Checked the control release's PBS archive {archive.name} and LXC snapshot {name}.\n")
    if healthy:
        try:
            prune_snapshots(guest, facts, healthy)
        except (GuestBackupError, ValueError) as cleanup_error:
            sys.stderr.write(f"Could not finish removing older control snapshots ({type(cleanup_error).__name__}).\n")


def main(
    hostname: str, source: str, candidate: str, settings: str, database: str, files: str, generation: str, task: str, healthy: str
) -> None:
    token = Path(os.environ["LAUNCHPLANE_PROXMOX_TOKEN_FILE"])
    root = token.parent / "control"
    binding = GuestBinding.model_validate_json((root / "guest.json").read_text())
    if binding.hostname != hostname:
        raise GuestBackupError("The backup binding belongs to another control LXC.")
    facts = BackupFacts(
        product=PRODUCT,
        lane="production",
        data_set="control",
        generation=generation,
        build=source,
        settings_revision=settings,
        files=True,
        release_build=candidate,
    )
    guest = GuestBackup.connect(binding.origin, binding.node, binding.storage, binding.vmid, token, root / "proxmox-ca.pem")
    with closing(guest.session):
        guest.check_guest(hostname)
        check_release(guest, facts, list(dict.fromkeys((database, files))), healthy.split(), task)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (StorageBusy, GuestBackupUnavailable) as error:
        sys.stderr.write(f"Waiting for the control release backup: {error}\n")
        raise SystemExit(75) from None
    except (GuestBackupError, KeyError, OSError, ValueError) as error:
        raise SystemExit(f"Could not check the control release backup: {error}") from None
