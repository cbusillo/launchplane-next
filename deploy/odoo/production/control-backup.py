import os
import sys
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep

from launchplane.backup import BackupFacts
from launchplane.control_release import PRODUCT
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBinding


def check_release(guest: GuestBackup, facts: BackupFacts, mounts: list[str]) -> None:
    for mount in mounts:
        guest.bind_data_volume(mount)
    archive = guest.start_backup(facts)
    if isinstance(archive, str):
        task = archive
        deadline = monotonic() + 120
        archive = guest.check_backup(task, facts)
        while archive is None and monotonic() < deadline:
            sleep(2)
            archive = guest.check_backup(task, facts)
    if archive is None:
        raise GuestBackupError("Waiting for the control LXC's PBS backup.")
    for mount in mounts[:-1]:
        guest.bind_data_volume(mount)
        if guest.release_archive(facts) is None:
            raise GuestBackupError("The control LXC's checked PBS archive is missing.")
    if guest.heavy_tasks():
        raise GuestBackupError("Waiting for the host's storage work before taking the control release snapshot.")
    name = f"lp-{facts.generation}"
    task = guest.snapshot(name, facts)
    if task and guest.task(task).status != "stopped":
        raise GuestBackupError("Waiting for the control LXC's release snapshot.")
    guest.check_snapshot(name, facts, task)
    sys.stdout.write(f"Checked the control release's PBS archive {archive.name} and LXC snapshot {name}.\n")


def main(hostname: str, source: str, candidate: str, settings: str, database: str, files: str) -> None:
    token = Path(os.environ["LAUNCHPLANE_PROXMOX_TOKEN_FILE"])
    root = token.parent / "control"
    binding = GuestBinding.model_validate_json((root / "guest.json").read_text())
    if binding.hostname != hostname:
        raise GuestBackupError("The backup binding belongs to another control LXC.")
    identity = sha256(f"{source} {candidate} {settings} {datetime.now(UTC).date()}".encode()).hexdigest()[:24]
    facts = BackupFacts(
        product=PRODUCT,
        lane="production",
        data_set="control",
        generation=identity,
        build=source,
        settings_revision=settings,
        files=True,
        release_build=candidate,
    )
    guest = GuestBackup.connect(binding.origin, binding.node, binding.storage, binding.vmid, token, root / "proxmox-ca.pem")
    with closing(guest.session):
        guest.check_guest(hostname)
        check_release(guest, facts, list(dict.fromkeys((database, files))))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (GuestBackupError, KeyError, OSError, ValueError) as error:
        sys.stderr.write(f"Waiting for the control release backup: {error}\n")
        raise SystemExit(75) from None
