import os
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from importlib.resources import files
from pathlib import PurePosixPath

import docker
from docker.errors import DockerException, NotFound
from docker.types import Mount

from launchplane import zfs_clone
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting, command_by_name
from launchplane.instance import DataSet, is_generation
from launchplane.steps import CloneDataSet
from launchplane.zfs_clone import OWNER, Inventory

HELPER_IMAGE = "launchplane-storage:2"
STORAGE_READER = "launchplane-storage-reader"
DATA = PurePosixPath("/srv/launchplane/data")


def run_on(client: docker.DockerClient, address: str, *args: str) -> str:
    reading = args[:2] == ("zfs", "list")
    command = list(args)
    # The source inventory before maintenance must work in the same runtime that will clone it.
    if reading or args[0] == "clone-data":
        command = ["python3", "-c", files("launchplane").joinpath("zfs_clone.py").read_text(), *args]
    mount = Mount(str(DATA), str(DATA), type="bind", read_only=reading, propagation="rslave" if reading else "rshared")
    with attempting(f"Running {' '.join(args)} on the delegated storage", address):
        helper = client.containers.create(
            HELPER_IMAGE,
            command,
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            cap_add=["SYS_ADMIN"] if args[0] in ("zfs", "clone-data") and not reading else [],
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


def read_storage_on(client: docker.DockerClient, address: str, *args: str) -> str:
    if args[:2] != ("zfs", "list"):
        raise ContainerHostRefused("The web role can only read the delegated storage.")
    command = ["python3", "/launchplane-zfs.py", *args]
    with attempting("Reading the delegated storage", address):
        result = command_by_name(client, STORAGE_READER, command)
    if not result.succeeded:
        raise ContainerHostError(f"The delegated storage could not be read: {result.output}")
    return result.output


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
        try:
            return zfs_clone.inventory(self.run, self.root)
        except ValueError as error:
            raise ContainerHostError(str(error)) from error

    def name(self, data_set: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", data_set):
            raise ContainerHostRefused(f"Invalid data set name {data_set!r}.")
        return f"{self.root}/{data_set}"

    def directory(self, data_set: str) -> PurePosixPath:
        return DATA / self.name(data_set).rsplit("/", 1)[1]

    def mounted(self, inventory: Inventory, owner: str, data_set: str) -> bool:
        item = inventory.get(self.name(data_set))
        return item is not None and item.mounted_at(owner, str(self.directory(data_set)))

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
        birth_name = item.origin if item.origin == self.name(found.copy_of) + snapshot else item.name + snapshot
        birth = inventory.get(birth_name)
        return birth is not None and birth.birth == found.generation and birth.owner == item.owner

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

    def stop_snapshot(self, client: docker.DockerClient, data_set: str) -> None:
        source = self.name(data_set)
        # A helper created by a dead worker can still receive a delayed start by container ID.
        try:
            filters: dict[str, str | list[str] | bool] = {"volume": str(DATA)}
            for helper in client.containers.list(all=True, filters=filters, ignore_removed=True):
                config = helper.attrs["Config"]
                if config["Image"] != HELPER_IMAGE:
                    continue
                command: list[str] = config["Cmd"] or []
                if command[:2] == ["python3", "-c"] and command[3:6] == ["clone-data", self.root, source]:
                    with suppress(NotFound):
                        helper.remove(force=True)
        except DockerException as error:
            raise ContainerHostError(f"Could not confirm the previous snapshot of {data_set} has stopped: {error}") from error

    def clone(self, copy: CloneDataSet) -> None:
        if not is_generation(copy.generation):
            raise ContainerHostRefused(f"Invalid generation for the copy of {copy.source}.")
        self.run(
            "clone-data",
            self.root,
            self.name(copy.source),
            self.name(copy.destination),
            f"{copy.product}/{copy.lane}",
            copy.generation,
            str(self.directory(copy.source)),
            str(self.directory(copy.destination)),
        )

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
