import os
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from importlib.resources import files
from pathlib import PurePosixPath

import docker
from docker.errors import DockerException, NotFound
from docker.models.containers import Container
from docker.types import Mount
from pydantic import ValidationError

from launchplane import zfs_clone
from launchplane.backup import BackupFacts, Snapshot, expired, snapshots_from_zfs
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting
from launchplane.instance import DataSet, is_generation
from launchplane.steps import CloneDataSet
from launchplane.zfs_clone import BACKUP, BIRTH, OWNER, RESTORED, TESTING_DATA, Inventory

HELPER_IMAGE = "launchplane-storage:2"
DATA = PurePosixPath("/srv/launchplane/data")


def run_on(client: docker.DockerClient, address: str, *args: str) -> str:
    reading = args[:2] in (("zfs", "list"), ("zfs", "get"), ("zfs", "holds"))
    command = list(args)
    # The source inventory before maintenance must work in the same runtime that will clone it.
    if args[:2] == ("zfs", "list") or args[0] in ("clone-data", "snapshot-data"):
        command = ["python3", "-c", files("launchplane").joinpath("zfs_clone.py").read_text(), *args]
    with (
        attempting(f"Running {args[0]} on the delegated storage", address),
        storage_helper(client, command, reading=reading) as helper,
    ):
        helper.start()
        status = helper.wait(timeout=15)["StatusCode"]
        output = helper.logs().decode(errors="replace").strip()
        if status:
            raise ContainerHostRefused(f"Storage could not complete {args[0]}: {output}")
        return output


@contextmanager
def storage_helper(
    client: docker.DockerClient,
    command: list[str],
    *,
    reading: bool,
    name: str | None = None,
    labels: dict[str, str] | None = None,
    with_mount: bool = True,
) -> Generator[Container]:
    mount = Mount(str(DATA), str(DATA), type="bind", read_only=reading, propagation="rslave" if reading else "rshared")
    helper = client.containers.create(
        HELPER_IMAGE,
        command,
        name=name,
        labels=labels,
        network_mode="none",
        read_only=True,
        cap_drop=["ALL"],
        cap_add=[] if reading else ["SYS_ADMIN"],
        devices=["/dev/zfs:/dev/zfs:rw"],
        mounts=[mount] if with_mount else [],
    )
    try:
        yield helper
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

        return cls.on(client, address, root)

    @classmethod
    def on(cls, client: docker.DockerClient, address: str, root: str) -> Storage:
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

    def is_testing_copy(self, inventory: Inventory, data_set: str) -> bool:
        item = inventory.get(self.name(data_set))
        return item is not None and item.testing_data == "yes"

    def ready(self, inventory: Inventory, found: DataSet) -> bool:
        if not self.mounted(inventory, f"{found.product}/{found.lane}", found.data_set):
            return False
        item = inventory[self.name(found.data_set)]
        if item.restored != "-":
            try:
                return self.restored_snapshot(inventory, found) is not None
            except ContainerHostRefused:
                return False
        if found.copy_of is None:
            return item.birth == "-"
        if not isinstance(found.generation, str) or item.birth != found.generation:
            return False
        snapshot = f"@{found.generation}"
        # After promotion the clone owns its birth snapshot.
        birth_name = item.origin if item.origin == self.name(found.copy_of) + snapshot else item.name + snapshot
        birth = inventory.get(birth_name)
        return birth is not None and birth.birth == found.generation and birth.owner == item.owner

    def restored_snapshot(self, inventory: Inventory, found: DataSet) -> Snapshot | None:
        owner = f"{found.product}/{found.lane}"
        if not self.mounted(inventory, owner, found.data_set):
            return None
        item = inventory[self.name(found.data_set)]
        if item.birth != found.generation or item.origin not in inventory or item.restored == "-":
            return None
        source = self.read_backup(item.origin)
        return source if source.guid == item.restored and source.facts.product == found.product else None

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
                if (
                    command[:2] == ["python3", "-c"]
                    and len(command) > 5
                    and command[3] in ("clone-data", "snapshot-data")
                    and command[4:6] == [self.root, source]
                ):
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
            *([copy.backup.model_dump_json()] if copy.backup else []),
        )

    def capture(self, facts: BackupFacts) -> Snapshot:
        if not is_generation(facts.generation):
            raise ContainerHostRefused("The backup request does not identify a valid snapshot.")
        name = self.run(
            "snapshot-data",
            self.root,
            self.name(facts.data_set),
            f"{facts.product}/{facts.lane}",
            facts.generation,
            str(self.directory(facts.data_set)),
            facts.model_dump_json(),
        )
        snapshot = self.read_backup(name)
        if snapshot.facts != facts:
            raise ContainerHostRefused("The captured snapshot has different backup metadata.")
        return snapshot

    def read_backup(self, name: str) -> Snapshot:
        dataset, delimiter, generation = name.partition("@")
        if not delimiter or not is_generation(generation) or dataset != self.name(dataset.rsplit("/", 1)[-1]):
            raise ContainerHostRefused("The backup snapshot is outside the delegated storage.")
        snapshots = self.read_backups(name)
        if len(snapshots) != 1 or snapshots[0].facts.generation != generation:
            raise ContainerHostRefused(f"Snapshot {name} has no matching backup metadata.")
        return snapshots[0]

    def read_backups(self, *args: str) -> list[Snapshot]:
        output = self.run("zfs", "get", "-Hp", "-o", "name,property,value,source", "guid,creation," + BACKUP, *args)
        try:
            return snapshots_from_zfs(output)
        except (KeyError, ValueError, ValidationError) as error:
            raise ContainerHostRefused("Storage returned incomplete or invalid backup metadata.") from error

    def backups(self, product: str) -> list[Snapshot]:
        return self.backups_in(product, self.inventory())

    def can_send_incremental(self, base: Snapshot, newer: Snapshot) -> bool:
        previous = base.name.partition("@")[0]
        name = newer.name.partition("@")[0]
        if previous == name:
            return True
        current = self.inventory().get(name)
        return current is not None and current.origin == base.name

    def backups_in(self, product: str, inventory: Inventory) -> list[Snapshot]:
        names = [entry.name for entry in inventory.values() if "@" in entry.name and entry.owner.partition("/")[0] == product]
        return [each for each in self.read_backups(*names) if each.facts.product == product] if names else []

    def replicas(self, product: str, registration: int) -> list[Snapshot]:
        inventory = self.inventory()
        return [
            each
            for each in self.backups_in(product, inventory)
            if each.received
            and each.facts.lane == "production"
            and each.facts.registration == registration
            and inventory[each.name.partition("@")[0]].mounted == "no"
        ]

    def prune_backups(self, product: str, registration: int | None, now: datetime) -> None:
        owned = [
            each for each in self.backups(product) if each.facts.registration == registration and each.facts.lane == "production"
        ]
        for snapshot in expired(owned, now):
            self.run("zfs", "destroy", "-d", snapshot.name)

    def restore(self, snapshot: Snapshot, lane: str, data_set: str, generation: str) -> None:
        if not is_generation(generation):
            raise ContainerHostRefused("The restore request does not identify a valid generation.")
        if not snapshot.matches(self.read_backup(snapshot.name)):
            raise ContainerHostRefused("The replica no longer has the requested backup snapshot.")
        name, path = self.name(data_set), str(self.directory(data_set))
        owner = f"{snapshot.facts.product}/{lane}"
        existing = self.inventory().get(name)
        if existing is None:
            self.run(
                "zfs",
                "clone",
                "-o",
                f"{OWNER}={owner}",
                "-o",
                f"{BIRTH}={generation}",
                "-o",
                f"{RESTORED}={snapshot.guid}",
                "-o",
                f"{TESTING_DATA}={'no' if lane == 'production' else 'yes'}",
                "-o",
                "canmount=on",
                "-o",
                f"mountpoint={path}",
                snapshot.name,
                name,
            )
            existing = self.inventory().get(name)
        if (
            existing is None
            or not existing.mounted_at(owner, path)
            or existing.origin != snapshot.name
            or existing.birth != generation
            or existing.restored != snapshot.guid
        ):
            raise ContainerHostRefused(f"The existing storage for {data_set} belongs to a different restore.")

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
                saved = self.read_backups(item.name)
                if any(entry.facts.lane == "production" for entry in saved):
                    raise ContainerHostRefused(f"{found.data_set} still holds a release backup.")
                self.run("zfs", "destroy", item.name)
        self.run("zfs", "destroy", name)
