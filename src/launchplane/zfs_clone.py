"""One clone operation, executed inside the scratch guest's short-lived storage helper."""

import csv
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

OWNER: Final = "launchplane:lane"
BIRTH: Final = "launchplane:release"
BACKUP: Final = "launchplane:backup"
RESTORED: Final = "launchplane:restored"
RESUME_GUID: Final = "launchplane:resume-guid"
COPY_OWNER: Final = "launchplane:copy-owner"
TESTING_DATA: Final = "launchplane:testing-data"
RETIRED: Final = "launchplane:retired"
KEPT: Final = "launchplane:kept"


@dataclass(frozen=True)
class Filesystem:
    name: str
    origin: str
    mounted: str
    path: str
    owner: str
    birth: str
    restored: str = "-"
    testing_data: str = "-"
    retired: str = "-"
    kept: str = "-"
    canmount: str = "-"

    def mounted_at(self, owner: str, path: str) -> bool:
        return self.owner == owner and self.mounted == "yes" and self.path == path

    def is_private_staging(self, owner: str) -> bool:
        return self.owner == owner and self.mounted == "no" and self.path == "none" and self.canmount == "off"


type Inventory = dict[str, Filesystem]


def inventory(run: Callable[..., str], root: str) -> Inventory:
    fields = f"name,origin,mounted,mountpoint,{OWNER},{BIRTH},{RESTORED},{TESTING_DATA},{RETIRED},{KEPT},canmount"
    rows = run("zfs", "list", "-H", "-r", "-t", "filesystem,snapshot", "-o", fields, root)
    try:
        entries = [Filesystem(*row) for row in csv.reader(rows.splitlines(), delimiter="\t")]
    except TypeError as error:
        raise ValueError("Storage returned an incomplete inventory while reading lane data.") from error
    return {entry.name: entry for entry in entries}


def snapshot(
    run: Callable[..., str],
    root: str,
    source: str,
    owner: str,
    generation: str,
    source_path: str,
    metadata: str = "",
    *,
    found: Inventory | None = None,
) -> str:
    if found is None:
        found = inventory(run, root)
    original = found.get(source)
    if original is None or not original.mounted_at(owner, source_path):
        raise ValueError(f"The source of the snapshot of {source} cannot be verified.")
    name = f"{source}@{generation}"
    existing = found.get(name)
    if existing is None:
        properties = ["-o", f"{BACKUP}={metadata}"] if metadata else []
        run("zfs", "snapshot", "-o", f"{BIRTH}={generation}", *properties, name)
    elif existing.birth != generation or existing.owner != owner:
        raise ValueError(f"The existing snapshot {name} belongs to another operation.")
    elif metadata and run("zfs", "get", "-Hp", "-o", "value", BACKUP, name).strip() != metadata:
        raise ValueError(f"The existing snapshot {name} has different backup metadata.")
    return name


def clone(
    run: Callable[..., str],
    root: str,
    source: str,
    destination: str,
    owner: str,
    generation: str,
    source_path: str,
    mount: str,
    metadata: str = "",
) -> None:
    name = f"{source}@{generation}"
    found = inventory(run, root)
    if destination not in found:
        snapshot(run, root, source, owner, generation, source_path, metadata, found=found)
        provenance = ["-o", f"{TESTING_DATA}=yes"] if found[source].testing_data == "yes" else []
        run(
            "zfs",
            "clone",
            "-o",
            f"{OWNER}={owner}",
            "-o",
            f"{BIRTH}={generation}",
            "-o",
            f"mountpoint={mount}",
            *provenance,
            name,
            destination,
        )
        found = inventory(run, root)
    existing = found.get(destination)
    original = found.get(source)
    birth = found.get(name)
    if (
        original is None
        or not original.mounted_at(owner, source_path)
        or birth is None
        or birth.birth != generation
        or birth.owner != owner
        or existing is None
        or existing.origin != name
        or existing.birth != generation
        or not existing.mounted_at(owner, mount)
    ):
        raise ValueError(f"The mount or origin of the copy {destination} does not match {name}.")
    if metadata and run("zfs", "get", "-Hp", "-o", "value", BACKUP, name).strip() != metadata:
        raise ValueError(f"The snapshot {name} has different release metadata.")


def run_zfs(*command: str) -> str:
    answer = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 fixed ZFS operations above
    if answer.returncode:
        raise ValueError(answer.stderr.strip())
    return answer.stdout


if __name__ == "__main__":
    try:
        if sys.argv[1:3] == ["zfs", "list"]:
            sys.stdout.write(run_zfs(*sys.argv[1:]))
        elif sys.argv[1] == "clone-data":
            clone(run_zfs, *sys.argv[2:])
        elif sys.argv[1] == "snapshot-data":
            sys.stdout.write(snapshot(run_zfs, *sys.argv[2:]))
        else:
            sys.exit("Unknown storage helper operation.")
    except ValueError as refusal:
        sys.exit(str(refusal))
