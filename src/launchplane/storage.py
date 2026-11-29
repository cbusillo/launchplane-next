import csv
import os
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath

import docker
from docker.errors import NotFound
from docker.types import Mount

from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting
from launchplane.instance import DataSet, is_generation
from launchplane.steps import CloneDataSet

OWNER = "launchplane:lane"
BIRTH = "launchplane:release"
DATA = PurePosixPath("/srv/launchplane/data")


@dataclass(frozen=True)
class Filesystem:
    name: str
    origin: str
    mounted: str
    path: str
    owner: str
    birth: str


type Inventory = dict[str, Filesystem]


def run_on(client: docker.DockerClient, address: str, *args: str) -> str:
    reading = args[:2] == ("zfs", "list")
    mount = Mount(str(DATA), str(DATA), type="bind", read_only=reading, propagation="rslave" if reading else "rshared")
    with attempting(f"Running {' '.join(args)} on the delegated storage", address):
        helper = client.containers.create(
            "launchplane-storage:1",
            list(args),
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            cap_add=["SYS_ADMIN"] if args[0] == "zfs" and not reading else [],
            devices=["/dev/zfs:/dev/zfs:rw"],
            mounts=[mount],
        )
        try:
            helper.start()
            status = helper.wait(timeout=15)["StatusCode"]
            output = helper.logs().decode(errors="replace").strip()
            if status:
                raise ContainerHostRefused(f"Storage refused {' '.join(args)}: {output}")
            return output
        finally:
            with suppress(NotFound):
                helper.remove(force=True)


@dataclass(frozen=True)
class Storage:
    root: str
    run: Callable[..., str]

    @classmethod
    def configured(cls, client: docker.DockerClient, address: str) -> Storage | None:
        root = os.environ.get("LAUNCHPLANE_STORAGE_DATASET")
        if not root:
            return None

        return cls(root, partial(run_on, client, address))

    def inventory(self) -> Inventory:
        fields = f"name,origin,mounted,mountpoint,{OWNER},{BIRTH}"
        rows = self.run("zfs", "list", "-H", "-r", "-t", "filesystem,snapshot", "-o", fields, self.root)
        try:
            entries = [Filesystem(*row) for row in csv.reader(rows.splitlines(), delimiter="\t")]
        except TypeError as error:
            raise ContainerHostError("Storage returned an incomplete inventory while reading lane data.") from error
        return {entry.name: entry for entry in entries}

    def name(self, data_set: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", data_set):
            raise ContainerHostRefused(f"Invalid data set name {data_set!r}.")
        return f"{self.root}/{data_set}"

    def directory(self, data_set: str) -> PurePosixPath:
        return DATA / self.name(data_set).rsplit("/", 1)[1]

    def mounted(self, inventory: Inventory, owner: str, data_set: str) -> bool:
        item = inventory.get(self.name(data_set))
        return item is not None and item.owner == owner and item.mounted == "yes" and item.path == str(self.directory(data_set))

    def ready(self, inventory: Inventory, found: DataSet) -> bool:
        if not self.mounted(inventory, f"{found.product}/{found.lane}", found.data_set):
            return False
        item = inventory[self.name(found.data_set)]
        if found.copy_of is None:
            return item.birth == "-"
        if not isinstance(found.generation, str) or item.birth != found.generation:
            return False
        snapshot = f"@{found.generation}"
        # After promotion the clone owns its birth snapshot.
        return item.origin == self.name(found.copy_of) + snapshot or item.name + snapshot in inventory

    def volume_options(self, product: str, lane: str, data_set: str, part: str, *, fresh: bool) -> dict[str, str]:
        name = self.name(data_set)
        path = self.directory(data_set) / part
        if fresh:
            inventory = self.inventory()
            if name not in inventory:
                self.run("zfs", "create", "-o", f"{OWNER}={product}/{lane}", "-o", f"mountpoint={path.parent}", name)
                inventory = self.inventory()
            if not self.mounted(inventory, f"{product}/{lane}", data_set) or inventory[name].birth != "-":
                raise ContainerHostRefused(f"The existing storage for {data_set} cannot supply a fresh lane volume.")
            self.run("mkdir", "-p", "--", str(path))
        return {"type": "none", "o": "bind", "device": str(path)}

    def clone(self, copy: CloneDataSet) -> None:
        inventory = self.inventory()
        owner = f"{copy.product}/{copy.lane}"
        source, destination = self.name(copy.source), self.name(copy.destination)
        if not is_generation(copy.generation) or not self.mounted(inventory, owner, copy.source):
            raise ContainerHostRefused(f"The source of the copy of {copy.source} cannot be verified.")
        snapshot = f"{source}@{copy.generation}"
        if destination not in inventory:
            if snapshot not in inventory:
                self.run("zfs", "snapshot", "-o", f"{BIRTH}={copy.generation}", snapshot)
            elif inventory[snapshot].birth != copy.generation:
                raise ContainerHostRefused(f"The existing snapshot {snapshot} belongs to another operation.")
            self.run(
                "zfs",
                "clone",
                "-o",
                f"{OWNER}={owner}",
                "-o",
                f"{BIRTH}={copy.generation}",
                "-o",
                f"mountpoint={self.directory(copy.destination)}",
                snapshot,
                destination,
            )
            # The planner reads the mounted clone and its origin before starting anything on it.
            return
        clone = inventory.get(destination)
        if (
            clone is None
            or clone.origin != snapshot
            or clone.birth != copy.generation
            or not self.mounted(inventory, owner, copy.destination)
        ):
            raise ContainerHostRefused(f"The mount or origin of the copy {copy.destination} does not match {snapshot}.")

    def remove(self, found: DataSet) -> None:
        inventory = self.inventory()
        name = self.name(found.data_set)
        if name not in inventory:
            return
        owner = f"{found.product}/{found.lane}"
        if found.copy_of is not None and inventory[name].birth != found.generation:
            raise ContainerHostRefused(f"The existing storage for copy {found.data_set} belongs to another operation.")
        if inventory[name].owner != owner:
            raise ContainerHostRefused(f"The storage named {found.data_set} belongs to another lane.")
        for child in inventory.values():
            if child.origin.startswith(name + "@"):
                if child.owner != owner:
                    raise ContainerHostRefused(f"Another lane depends on {found.data_set}.")
                self.run("zfs", "promote", child.name)
                inventory = self.inventory()
                break
        for item in inventory.values():
            if item.name.startswith(name + "@") and is_generation(item.birth) and item.name.endswith(f"@{item.birth}"):
                self.run("zfs", "destroy", item.name)
        self.run("zfs", "destroy", name)
