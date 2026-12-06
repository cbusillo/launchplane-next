import re
from collections.abc import Callable, Generator, Set
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from importlib.resources import files
from pathlib import PurePosixPath
from time import sleep
from typing import Final

import docker
import requests
from docker.errors import DockerException, NotFound
from docker.models.containers import Container
from docker.types import Mount
from pydantic import BaseModel, NonNegativeInt, ValidationError

from launchplane import zfs_clone
from launchplane.backup import BackupFacts, Snapshot, expired, snapshots_from_zfs
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, ReplicaDamaged, attempting, command_by_name
from launchplane.instance import DataSet, is_generation
from launchplane.steps import CloneDataSet
from launchplane.zfs_clone import (
    BACKUP,
    BIRTH,
    COPY_OWNER,
    KEPT,
    OWNER,
    RESTORED,
    RESUME_GUID,
    RETIRED,
    TESTING_DATA,
    Filesystem,
    Inventory,
)

HELPER_IMAGE: Final = "launchplane-storage:2"
STORAGE_READER: Final = "launchplane-storage-reader"
DATA: Final = PurePosixPath("/srv/launchplane/data")
STORAGE_PATHS: Final = "launchplane.storage-paths"
SCRUB_PATH: Final = "launchplane.scrub-path"
SCRUB_WAIT_SECONDS: Final = 300
BUSY_DESTROY_BACKOFF: Final = (0.1, 0.25, 0.5, 1.0)


class ScrubStatus(BaseModel):
    errors: NonNegativeInt


class PoolStatus(BaseModel):
    error_count: NonNegativeInt
    scan_stats: ScrubStatus | None = None
    errlist: list[str] | str = ""

    def damaged_data_sets(self, pool: str) -> frozenset[str] | None:
        if not self.error_count and (self.scan_stats is None or not self.scan_stats.errors):
            return frozenset()
        if not isinstance(self.errlist, list) or not self.errlist:
            return None
        damaged: set[str] = set()
        for error in self.errlist:
            name, separator, _ = error.partition(":")
            if not separator or not name.startswith(pool + "/"):
                return None
            damaged.add(name.partition("@")[0])
        return frozenset(damaged)


class PoolReport(BaseModel):
    pools: dict[str, PoolStatus]


def helper_paths(root: str, args: tuple[str, ...]) -> dict[str, str]:
    if args[0] in ("clone-data", "snapshot-data"):
        operands = args[2:4] if args[0] == "clone-data" else args[2:3]
    elif args[:3] == ("zfs", "receive", "-A") or (
        args[0] == "zfs" and args[1] in ("clone", "create", "destroy", "inherit", "rollback", "set", "snapshot")
    ):
        operands = tuple(argument for argument in args[2:] if argument.startswith(root + "/"))
    elif args[0] in ("mkdir", "touch"):
        paths = [PurePosixPath(argument) for argument in args[1:] if argument.startswith(f"{DATA}/")]
        return (
            {STORAGE_PATHS: ":".join(map(str, paths))}
            if paths and ".." not in [part for path in paths for part in path.parts]
            else {}
        )
    else:
        return {}
    names = [argument.removeprefix(root + "/").partition("@")[0] for argument in operands]
    if not names or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name) for name in names):
        return {}
    mounts = [argument.removeprefix("mountpoint=") for argument in args if argument.startswith("mountpoint=/")]
    if any(".." in PurePosixPath(mount).parts for mount in mounts):
        return {}
    return {STORAGE_PATHS: ":".join([*(str(DATA / name) for name in names), *mounts])}


def run_on(client: docker.DockerClient, address: str, root: str, *args: str) -> str:
    reading = args[:2] in (("zfs", "list"), ("zfs", "get"), ("zfs", "holds"), ("zstream", "token"), ("zpool", "status"))
    scrub_directory = args[2] if args[0] == "scrub-files" else None
    command = list(args)
    # The source inventory before maintenance must work in the same runtime that will clone it.
    if args[:2] == ("zfs", "list") or args[0] in ("clone-data", "snapshot-data"):
        command = ["python3", "-c", files("launchplane").joinpath("zfs_clone.py").read_text(), *args]
    elif scrub_directory:
        command = ["python3", "-c", args[1], "/copy/files"]
    with (
        attempting(f"Running {args[0]} on the delegated storage", address),
        storage_helper(
            client,
            command,
            reading=reading,
            scrub_directory=scrub_directory,
            labels={SCRUB_PATH: scrub_directory} if scrub_directory else helper_paths(root, args),
            read_only_mount=args[:2] == ("zfs", "promote"),
        ) as helper,
    ):
        helper.start()
        status = wait_for_storage(helper, scrub=bool(scrub_directory))
        output = helper.logs().decode(errors="replace").strip()
        if status:
            raise ContainerHostRefused(f"Storage could not complete {args[0]}: {output}")
        return output


def wait_for_storage(helper: Container, *, scrub: bool) -> int:
    if not scrub:
        return helper.wait(timeout=15)["StatusCode"]
    while True:
        try:
            return helper.wait(timeout=SCRUB_WAIT_SECONDS)["StatusCode"]
        except requests.exceptions.Timeout:
            helper.reload()


@contextmanager
def storage_helper(
    client: docker.DockerClient,
    command: list[str],
    *,
    reading: bool,
    name: str | None = None,
    labels: dict[str, str] | None = None,
    read_only_mount: bool = False,
    scrub_directory: str | None = None,
) -> Generator[Container]:
    if scrub_directory:
        mount = Mount("/copy", scrub_directory, type="bind")
        capabilities, devices = ["DAC_OVERRIDE"], []
    else:
        read_only = reading or read_only_mount
        mount = Mount(str(DATA), str(DATA), type="bind", read_only=read_only, propagation="rslave" if read_only else "rshared")
        capabilities, devices = ([] if reading else ["SYS_ADMIN"]), ["/dev/zfs:/dev/zfs:rw"]
    helper = client.containers.create(
        HELPER_IMAGE,
        command,
        name=name,
        labels=labels,
        network_mode="none",
        read_only=True,
        cap_drop=["ALL"],
        cap_add=capabilities,
        devices=devices,
        mounts=[mount],
    )
    try:
        yield helper
    finally:
        with suppress(NotFound):
            helper.remove(force=True)


def read_storage_on(client: docker.DockerClient, address: str, *args: str) -> str:
    if args[:2] not in (("zfs", "list"), ("zfs", "get"), ("zpool", "status")):
        raise ContainerHostRefused("The inventory connection can only read the delegated storage.")
    command = ["python3", "/launchplane-zfs.py", *args] if args[:2] == ("zfs", "list") else list(args)
    with attempting("Reading the delegated storage", address):
        result = command_by_name(client, STORAGE_READER, command)
    if not result.succeeded:
        raise ContainerHostError(f"The delegated storage could not be read: {result.output}")
    return result.output


@dataclass(frozen=True)
class RefreshPins:
    sources: frozenset[tuple[str, BackupFacts]] = frozenset()
    copies: frozenset[tuple[str, str]] = frozenset()
    data_sets: frozenset[str] = frozenset()
    generations: frozenset[str] = frozenset()
    active: frozenset[str] = frozenset()

    def holds(self, copy: Snapshot) -> bool:
        if copy.received:
            return (copy.name, copy.guid) in self.copies
        return (copy.guid, copy.facts) in self.sources

    def checkpoints(self, inventory: Inventory, product: str) -> set[str]:
        guids = {guid for _, guid in self.copies}
        names = {
            item.name
            for item in inventory.values()
            if item.owner == f"{product}/testing"
            and "@" not in item.name
            and (item.name.rsplit("/", 1)[-1] in self.data_sets or item.restored in guids)
        }
        origins = {name for name, _ in self.copies if name in inventory}
        for name in tuple(names):
            while (item := inventory.get(name)) is not None and item.origin in inventory:
                origins.add(item.origin)
                name = item.origin.partition("@")[0]
                if name in names or name not in inventory or inventory[name].owner != f"{product}/testing":
                    break
                names.add(name)
        return names | origins | {name for name in inventory if "@" in name and name.partition("@")[0] in names}


@dataclass(frozen=True)
class Storage:
    root: str
    run: Callable[..., str]

    @classmethod
    def on(cls, client: docker.DockerClient, address: str, root: str) -> Storage:
        return cls(root, partial(run_on, client, address, root))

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

    def backup_generation(self, name: str) -> str:
        dataset, delimiter, generation = name.partition("@")
        if not delimiter or not is_generation(generation) or dataset != self.name(dataset.rsplit("/", 1)[-1]):
            raise ContainerHostRefused("The backup snapshot is outside the delegated storage.")
        return generation

    def read_backup(self, name: str) -> Snapshot:
        generation = self.backup_generation(name)
        snapshots = self.read_backups(name)
        if len(snapshots) != 1 or snapshots[0].facts.generation != generation:
            raise ContainerHostRefused(f"Snapshot {name} has no matching backup metadata.")
        return snapshots[0]

    def read_backups(self, *args: str) -> list[Snapshot]:
        output = self.run(
            "zfs", "get", "-Hp", "-o", "name,property,value,source", f"guid,creation,{BACKUP},{RESUME_GUID},{COPY_OWNER}", *args
        )
        try:
            return snapshots_from_zfs(output)
        except (KeyError, ValueError, ValidationError) as error:
            raise ContainerHostRefused("Storage returned incomplete or invalid backup metadata.") from error

    def backups(self, product: str) -> list[Snapshot]:
        return self.backups_in(product, self.inventory())

    def testing_lineage(self, inventory: Inventory, product: str, data_set: str) -> list[Filesystem]:
        owner = f"{product}/testing"
        if not self.mounted(inventory, owner, data_set):
            raise ContainerHostError(f"Storage could not verify the mounted testing data set {data_set}.")
        lineage: list[Filesystem] = []
        item = inventory[self.name(data_set)]
        while item.owner == owner:
            lineage.append(item)
            if item.origin == "-":
                break
            origin = inventory.get(item.origin.partition("@")[0])
            if origin is None or item.origin not in inventory:
                raise ContainerHostError(f"Storage could not read the origin of the testing data set {data_set}.")
            item = origin
        return lineage

    def testing_preview(self, product: str, registration: int, data_set: str) -> Snapshot | None:
        inventory = self.inventory()
        lineage = {item.name for item in self.testing_lineage(inventory, product, data_set)}
        names = [name for name in inventory if "@" in name and name.partition("@")[0] in lineage]
        copies = [
            copy
            for copy in (self.read_backups(*names) if names else [])
            if copy.facts.product == product and copy.facts.lane == "testing" and not copy.received
        ]
        if not copies and self.is_testing_copy(inventory, data_set):
            raise ContainerHostError(f"Storage could not read the checked snapshot of the refreshed testing data set {data_set}.")
        return next((copy for copy in copies if copy.facts.registration == registration), None)

    def testing_replica(self, inventory: Inventory, product: str, data_set: str) -> str | None:
        origin = self.testing_lineage(inventory, product, data_set)[-1].origin
        source = inventory.get(origin)
        if source is not None and source.owner == f"{product}/production":
            return origin
        if self.is_testing_copy(inventory, data_set):
            raise ContainerHostError(
                f"Storage could not identify the replica that supplied the refreshed testing data set {data_set}."
            )
        return None

    def backups_in(self, product: str, inventory: Inventory) -> list[Snapshot]:
        names = [entry.name for entry in inventory.values() if "@" in entry.name and entry.owner.partition("/")[0] == product]
        return [each for each in self.read_backups(*names) if each.facts.product == product] if names else []

    def replicas(self, product: str, registration: int, *, inventory: Inventory | None = None) -> list[Snapshot]:
        if inventory is None:
            inventory = self.inventory()
        candidates = [
            each
            for each in self.backups_in(product, inventory)
            if each.received
            and each.facts.lane == "production"
            and each.facts.registration == registration
            and self.is_private_replica(each, inventory)
        ]
        if not candidates:
            return []
        damage = self.reported_replica_damage()
        return [] if damage is None else [each for each in candidates if each.name.partition("@")[0] not in damage]

    @staticmethod
    def is_private_replica(snapshot: Snapshot, inventory: Inventory) -> bool:
        parent = inventory.get(snapshot.name.partition("@")[0])
        return (
            snapshot.received
            and snapshot.facts.lane == "production"
            and snapshot.copy_owner in (None, f"{snapshot.facts.product}/testing")
            and parent is not None
            and parent.is_private_staging(f"{snapshot.facts.product}/production")
        )

    def reported_replica_damage(self) -> frozenset[str] | None:
        pool = self.root.partition("/")[0]
        output = self.run("zpool", "status", "-j", "-v", "--json-int", pool)
        try:
            return PoolReport.model_validate_json(output).pools[pool].damaged_data_sets(pool)
        except (KeyError, ValidationError) as error:
            raise ContainerHostError("The replica pool did not report whether its data is readable.") from error

    def require_readable_replica(self, snapshot: str) -> None:
        damage = self.reported_replica_damage()
        if damage is None or snapshot.partition("@")[0] in damage:
            raise ReplicaDamaged("ZFS reports data errors affecting the replica.")

    def owns_refresh_copy(
        self, copy: Snapshot, inventory: Inventory, product: str, registration: int, pins: RefreshPins, *, received: bool
    ) -> bool:
        facts = copy.facts
        parent, _, generation = copy.name.partition("@")
        point = inventory.get(copy.name)
        if (
            facts.product != product
            or facts.registration != registration
            or facts.lane != "production"
            or copy.is_release_point()
            or copy.received != received
            or not copy.guid.isdecimal()
            or int(copy.guid) == 0
            or not is_generation(generation)
            or generation != facts.generation
            or point is None
            or point.owner != f"{product}/production"
            or point.birth != generation
            or parent != self.name(parent.rsplit("/", 1)[-1])
        ):
            return False
        if not received:
            return copy.copy_owner is None and parent == self.name(facts.data_set) and generation in pins.generations
        prefix = self.name(f"replica-{registration}-")
        return self.is_private_replica(copy, inventory) and (
            copy.copy_owner == f"{product}/testing"
            or (parent.startswith(prefix) and parent.removeprefix(prefix) in pins.generations and generation in pins.generations)
        )

    def prune_refresh_copies(
        self,
        product: str,
        registration: int,
        now: datetime,
        pins: RefreshPins,
        *,
        received: bool,
        discard: str | None,
        reuse: Callable[[list[Snapshot]], Snapshot | None] | None = None,
    ) -> frozenset[tuple[str, BackupFacts]]:
        inventory = self.inventory()
        copies = [
            copy
            for copy in self.backups_in(product, inventory)
            if self.owns_refresh_copy(copy, inventory, product, registration, pins, received=received)
        ]
        damage: frozenset[str] | None = self.reported_replica_damage() if received and copies else frozenset()
        if damage is None:
            return frozenset()
        fresh = [
            copy
            for copy in copies
            if copy.facts.generation != discard and not copy.needs_refresh_at(now) and copy.name.partition("@")[0] not in damage
        ]
        newest = reuse(fresh) if reuse is not None else next(iter(fresh), None)
        bases: set[tuple[str, BackupFacts]] = set()
        for copy in reversed(copies):
            if (
                copy != newest
                and copy.facts.generation not in pins.active
                and not pins.holds(copy)
                and self.remove_refresh_copy(copy, product, registration, pins)
            ):
                bases.add((copy.guid, copy.facts))
        if received:
            prefix = self.name(f"replica-{registration}-")
            for name in inventory:
                if name.startswith(prefix) and name.removeprefix(prefix) in pins.generations - pins.active:
                    self.remove_empty_staging(name, product)
        return frozenset(bases)

    def staging_points(self, name: str) -> list[str]:
        return self.run("zfs", "list", "-H", "-d", "1", "-t", "snapshot", "-s", "createtxg", "-o", "name", name).splitlines()

    def remove_refresh_copy(self, copy: Snapshot, product: str, registration: int, pins: RefreshPins) -> bool:
        inventory = self.inventory()
        if copy.name not in inventory:
            return False
        actual = self.read_backup(copy.name)
        if actual != copy or not self.owns_refresh_copy(actual, inventory, product, registration, pins, received=copy.received):
            return False
        if copy.name in pins.checkpoints(inventory, product) or any(item.origin == copy.name for item in inventory.values()):
            return False
        parent = copy.name.partition("@")[0]
        if copy.received and self.run("zfs", "get", "-H", "-o", "value", "receive_resume_token", parent) != "-":
            return False
        if copy.received:
            points = self.staging_points(parent)
            if len(points) > 1 and points[-1] == copy.name:
                return True
        self.destroy_point(copy.name)
        return False

    def remove_empty_staging(self, name: str, product: str) -> None:
        inventory = self.inventory()
        item = inventory.get(name)
        if (
            item is not None
            and item.is_private_staging(f"{product}/production")
            and not any(each.startswith((name + "@", name + "/")) for each in inventory)
            and self.run("zfs", "get", "-H", "-o", "value", "receive_resume_token", name) == "-"
            and self.run("zfs", "get", "-H", "-o", "value,source", COPY_OWNER, name) == f"{product}/testing\tlocal"
        ):
            self.destroy_point(name)

    def destroy_point(self, name: str) -> None:
        try:
            self.run("zfs", "destroy", name)
        except ContainerHostError:
            if name in self.inventory():
                raise

    def prune_snapshots(
        self,
        snapshots: list[Snapshot],
        now: datetime,
        *,
        keep_generation: str | None = None,
        eligible: Set[str] | None = None,
    ) -> None:
        for snapshot in expired(snapshots, now):
            generation = snapshot.facts.generation
            if generation != keep_generation and (eligible is None or generation in eligible):
                self.run("zfs", "destroy", "-d", snapshot.name)

    def restore(self, snapshot: Snapshot, lane: str, data_set: str, generation: str) -> None:
        if not is_generation(generation):
            raise ContainerHostRefused("The restore request does not identify a valid generation.")
        actual = self.read_backup(snapshot.name)
        if not snapshot.matches(actual):
            raise ReplicaDamaged("The replica's snapshot metadata did not match the verified backup.")
        inventory = self.inventory()
        if actual.received or actual.facts.lane == "production":
            if lane != "testing" or not self.is_private_replica(actual, inventory):
                raise ContainerHostRefused("Production data can only be restored from private staging into testing.")
            self.require_readable_replica(snapshot.name)
        name, path = self.name(data_set), str(self.directory(data_set))
        owner = f"{snapshot.facts.product}/{lane}"
        existing = inventory.get(name)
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

    def restore_attempts(self, product: str, lane: str, generation: str) -> list[str]:
        return [
            item.name.rsplit("/", 1)[-1]
            for item in self.inventory().values()
            if "@" not in item.name and item.owner == f"{product}/{lane}" and item.birth == generation and item.restored != "-"
        ]

    def keep(self, found: DataSet) -> None:
        inventory = self.inventory()
        if not self.mounted(inventory, f"{found.product}/{found.lane}", found.data_set):
            raise ContainerHostRefused(f"The storage for {found.data_set} could not be verified before keeping it.")
        self.run("zfs", "set", f"{KEPT}=yes", self.name(found.data_set))

    def require_not_kept(self, found: DataSet) -> None:
        if self.is_kept(found):
            raise ContainerHostRefused(f"The displaced data set {found.data_set} was marked to keep.")

    def is_kept(self, found: DataSet) -> bool:
        item = self.inventory().get(self.name(found.data_set))
        return item is not None and item.kept == "yes"

    def require_unpinned(self, name: str, product: str, inventory: Inventory, pins: RefreshPins) -> None:
        protected = pins.checkpoints(inventory, product)
        item = inventory.get(name)
        if name in protected or (
            item is not None
            and item.origin in protected
            and self.run("zfs", "get", "-H", "-o", "value", "defer_destroy", item.origin) != "off"
        ):
            raise ContainerHostRefused(f"A release review still needs the data set {name.rsplit('/', 1)[-1]}.")

    def remove(self, found: DataSet, *, displaced: bool = False, pins: RefreshPins = RefreshPins()) -> None:
        inventory = self.inventory()
        name = self.name(found.data_set)
        if name not in inventory:
            self.reap_displaced(found.product, pins)
            return
        owner = f"{found.product}/{found.lane}"
        if found.copy_of is not None and inventory[name].birth != found.generation:
            raise ContainerHostRefused(f"The existing storage for copy {found.data_set} belongs to another operation.")
        if inventory[name].owner != owner:
            raise ContainerHostRefused(f"The storage named {found.data_set} belongs to another lane.")
        if displaced and found.lane == "testing":
            self.detach_displaced(name, inventory, pins)
        else:
            self.remove_owned(name, owner, inventory, pins)
        self.reap_displaced(found.product, pins)

    def remove_owned(self, name: str, owner: str, inventory: Inventory, pins: RefreshPins) -> None:
        self.require_unpinned(name, owner.partition("/")[0], inventory, pins)
        for child in inventory.values():
            if child.origin.startswith(name + "@"):
                if child.owner != owner:
                    raise ContainerHostRefused(f"Another lane depends on {name.rsplit('/', 1)[-1]}.")
                self.run("zfs", "promote", child.name)
                inventory = self.inventory()
                break
        for item in inventory.values():
            if item.name.startswith(name + "@") and is_generation(item.birth) and item.name.endswith(f"@{item.birth}"):
                saved = self.read_backups(item.name)
                if any(entry.facts.lane == "production" or entry.is_release_point() for entry in saved):
                    raise ContainerHostRefused(f"{name.rsplit('/', 1)[-1]} still holds a release backup.")
                self.run("zfs", "destroy", item.name)
        self.destroy_filesystem(name)

    def destroy_filesystem(self, name: str) -> None:
        busy = f"Storage could not complete zfs: cannot destroy '{name}': dataset is busy"
        for seconds in BUSY_DESTROY_BACKOFF:
            try:
                self.run("zfs", "destroy", name)
            except ContainerHostRefused as error:
                if str(error) != busy:
                    raise
            else:
                return
            sleep(seconds)
        self.run("zfs", "destroy", name)

    def detach_displaced(self, name: str, inventory: Inventory, pins: RefreshPins) -> None:
        snapshots = self.displaced_snapshots(name, inventory)
        self.run("zfs", "set", "mountpoint=none", f"{RETIRED}=yes", name)
        self.trim_displaced_head(name, inventory, snapshots, pins)

    def displaced_snapshots(self, name: str, inventory: Inventory) -> list[str]:
        snapshots = [item for item in inventory if item.startswith(name + "@")]
        if snapshots and any(
            entry.facts.lane == "production" or entry.is_release_point() for entry in self.read_backups(*snapshots)
        ):
            raise ContainerHostRefused(f"{name} still holds a release backup.")
        return snapshots

    def trim_displaced_head(self, name: str, inventory: Inventory, snapshots: list[str], pins: RefreshPins) -> None:
        protected = pins.checkpoints(inventory, inventory[name].owner.partition("/")[0])
        origins = {item.origin for item in inventory.values()}
        for snapshot in snapshots:
            if snapshot not in protected and snapshot not in origins:
                self.destroy_point(snapshot)
        while points := self.staging_points(name):
            newest = points[-1]
            try:
                self.run("zfs", "rollback", newest)
            except ContainerHostRefused:
                if newest in self.inventory():
                    raise
            else:
                return

    def reap_displaced(self, product: str, pins: RefreshPins) -> None:
        inventory = self.inventory()
        for item in inventory.values():
            if (
                item.owner == f"{product}/testing"
                and item.retired == "yes"
                and item.mounted == "no"
                and item.kept != "yes"
                and "@" not in item.name
            ):
                current = self.inventory()
                if current.get(item.name) != item or item.name in pins.checkpoints(current, product):
                    continue
                self.trim_displaced_head(item.name, current, self.displaced_snapshots(item.name, current), pins)
                if not any(name.startswith(item.name + "@") for name in self.inventory()):
                    self.require_unpinned(item.name, product, self.inventory(), pins)
                    self.destroy_point(item.name)
