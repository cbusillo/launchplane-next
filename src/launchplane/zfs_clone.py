"""One clone operation, executed inside the scratch guest's short-lived storage helper."""

import csv
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

OWNER = "launchplane:lane"
BIRTH = "launchplane:release"


@dataclass(frozen=True)
class Filesystem:
    name: str
    origin: str
    mounted: str
    path: str
    owner: str
    birth: str

    def mounted_at(self, owner: str, path: str) -> bool:
        return self.owner == owner and self.mounted == "yes" and self.path == path


type Inventory = dict[str, Filesystem]


def inventory(run: Callable[..., str], root: str) -> Inventory:
    fields = f"name,origin,mounted,mountpoint,{OWNER},{BIRTH}"
    rows = run("zfs", "list", "-H", "-r", "-t", "filesystem,snapshot", "-o", fields, root)
    try:
        entries = [Filesystem(*row) for row in csv.reader(rows.splitlines(), delimiter="\t")]
    except TypeError as error:
        raise ValueError("Storage returned an incomplete inventory while reading lane data.") from error
    return {entry.name: entry for entry in entries}


def clone(
    run: Callable[..., str], root: str, source: str, destination: str, owner: str, generation: str, source_path: str, mount: str
) -> None:
    found = inventory(run, root)
    original = found.get(source)
    if original is None or not original.mounted_at(owner, source_path):
        raise ValueError(f"The source of the copy of {source} cannot be verified.")
    snapshot = f"{source}@{generation}"
    if destination not in found:
        if snapshot not in found:
            run("zfs", "snapshot", "-o", f"{BIRTH}={generation}", snapshot)
        elif found[snapshot].birth != generation:
            raise ValueError(f"The existing snapshot {snapshot} belongs to another operation.")
        run(
            "zfs",
            "clone",
            "-o",
            f"{OWNER}={owner}",
            "-o",
            f"{BIRTH}={generation}",
            "-o",
            f"mountpoint={mount}",
            snapshot,
            destination,
        )
        found = inventory(run, root)
    existing = found.get(destination)
    if existing is None or existing.origin != snapshot or existing.birth != generation or not existing.mounted_at(owner, mount):
        raise ValueError(f"The mount or origin of the copy {destination} does not match {snapshot}.")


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
        else:
            sys.exit("Unknown storage helper operation.")
    except ValueError as refusal:
        sys.exit(str(refusal))
