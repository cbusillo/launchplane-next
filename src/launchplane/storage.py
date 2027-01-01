import json
import re
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from importlib.resources import files
from itertools import batched
from pathlib import Path, PurePosixPath
from typing import Final

import docker
import requests
from docker.errors import NotFound
from docker.models.containers import Container
from docker.types import LogConfig, Mount
from pydantic import TypeAdapter, ValidationError

from launchplane.archive_files import ArchiveFiles
from launchplane.backup import BackupFacts, Snapshot
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting, command_by_name, tar_of
from launchplane.host_images import HostImages
from launchplane.host_secrets import HostSecrets
from launchplane.instance import DataSet, data_volume_name, is_generation
from launchplane.overlay_copy import MOUNT_OPTIONS, FolderRead, Overlay, RestoredFiles
from launchplane.sizing import HEADROOM_PERCENT
from launchplane.steps import CloneDataSet

# renovate: python 3.14-slim-trixie
OVERLAY_IMAGE: Final = "python@sha256:899ff50f6b1ef40ab90e5e2007005f73a36ffc4d40bfcfc47f650a211447dc5c"
# A helper made before an update has another digest, and is still one.
STORAGE_HELPERS: Final = f"{OVERLAY_IMAGE.partition('@')[0]}@"
FOLDER_READER: Final = "launchplane-folder-reader"
DATA: Final = PurePosixPath("/srv/launchplane/data")
STORAGE_PATHS: Final = "launchplane.storage-paths"
SCRUB_PATH: Final = "launchplane.scrub-path"
READS: Final = frozenset(
    {
        "owner",
        "state",
        "kept",
        "filesystem",
        "restored",
        "preview-source",
        "restore-attempts",
        "inventory",
        "adoption-profile",
        "adoption-receipt",
        "room",
    }
)
INVENTORY_FOLDERS_PER_READ: Final = 64
FOLDER_READS: Final = TypeAdapter(list[FolderRead])
SHARED_FILES: Final = TypeAdapter(dict[str, list[str]])
ODOO_COPY_VOLUME_COUNT: Final = 2
# A helper answers through its log. A size limit set on the host would drop the start of a long answer.
WHOLE_ANSWER: Final = LogConfig(type=LogConfig.types.JSON, config={"max-size": "1g"})


@contextmanager
def storage_helper(
    client: docker.DockerClient,
    address: str,
    command: list[str],
    directory: PurePosixPath,
    *,
    reading: bool = False,
    labels: dict[str, str] | None = None,
    overlay_view: str | None = None,
) -> Generator[Container]:
    mounts = [Mount(str(directory), str(directory), type="bind", read_only=reading)]
    if overlay_view:
        mounts.append(Mount("/release-view", overlay_view, type="volume", read_only=True, no_copy=True))
    HostImages(client, address, HostSecrets()).ensure(OVERLAY_IMAGE)
    helper = client.containers.create(
        OVERLAY_IMAGE,
        command,
        labels=labels,
        network_mode="none",
        log_config=WHOLE_ANSWER,
        read_only=True,
        cap_drop=["ALL"],
        cap_add=["DAC_OVERRIDE"] if reading else ["CHOWN", "FOWNER", "DAC_OVERRIDE", "FSETID", "SETFCAP"],
        mounts=mounts,
    )
    try:
        yield helper
    finally:
        with suppress(NotFound):
            helper.remove(force=True)


def run_on(client: docker.DockerClient, address: str, *args: str) -> str:
    if args[0] == "scrub-files":
        directory = PurePosixPath(args[2])
        command = ["python3", "-c", args[1], str(directory / "plain" / "files")]
        labels = {SCRUB_PATH: str(directory)}
        view = None
    else:
        directory = DATA
        _, verb, root, source, destination, *details = args
        command = ["python3", "-c", files("launchplane").joinpath("overlay_copy.py").read_text(), *args[1:]]
        view = data_volume_name(destination, details[0] == "files") if verb == "seal" else None
        labels = {STORAGE_PATHS: ":".join((f"{root}/{source}", f"{root}/{destination}"))}
        if verb in {"restore-prepare", "restore-finish", "save-preview", "restore-preview", "restore-share"}:
            labels[SCRUB_PATH] = f"{root}/{destination if verb in {'restore-preview', 'restore-share'} else source}"
    with (
        attempting(f"Running {args[0]} on the delegated storage", address),
        storage_helper(client, address, command, directory, reading=args[1] in READS, labels=labels, overlay_view=view) as helper,
    ):
        return complete_storage_command(helper, args[0])


def complete_storage_command(helper: Container, action: str) -> str:
    helper.start()
    while True:
        try:
            status = helper.wait(timeout=300)["StatusCode"]
            break
        except requests.exceptions.Timeout:
            helper.reload()
            if helper.status in ("exited", "dead"):
                status = helper.attrs["State"]["ExitCode"]
                break
    output = helper.logs().decode(errors="replace").strip()
    if status:
        reason = f"Storage could not complete {action}: {output}"
        raise ContainerHostRefused(reason)
    return output


def receive_on(
    client: docker.DockerClient, address: str, folder: PurePosixPath, stream: Iterable[bytes], shared: Mapping[str, str]
) -> None:
    archive = ArchiveFiles(stream, shared)
    script = files("launchplane").joinpath("overlay_copy.py").read_text()
    command = ["python3", "-c", script, "check-restored-files", str(folder.parent.parent), folder.parent.name, "record"]
    with (
        attempting("Restoring the checked PBS data set", address),
        storage_helper(client, address, command, folder.parent, labels={SCRUB_PATH: str(folder.parent)}) as helper,
    ):
        if not helper.put_archive(str(folder), archive.stream()):  # pyright: ignore[reportUnknownMemberType]
            reason = "Docker did not confirm extraction of the checked data set."
            raise ContainerHostRefused(reason)
        restored = RestoredFiles(files=archive.contents, placed=archive.placed)
        manifest = tar_of("restore-files.json", json.dumps(restored).encode(), mode=0o600)
        if not helper.put_archive(str(folder), manifest):  # pyright: ignore[reportUnknownMemberType]
            reason = "Docker did not receive the file list for the restored data set."
            raise ContainerHostRefused(reason)
        complete_storage_command(helper, "checking the restored files")


def read_storage_on(client: docker.DockerClient, address: str, *args: str) -> str:
    if args[0] != "overlay-data" or args[1] not in READS - {"filesystem"}:
        raise ContainerHostRefused("The inventory connection can only read the delegated storage.")
    with attempting("Reading the delegated storage", address):
        result = command_by_name(
            client, FOLDER_READER, ["python3", "-c", files("launchplane").joinpath("overlay_copy.py").read_text(), *args[1:]]
        )
    if not result.succeeded:
        raise ContainerHostError(f"The delegated storage could not be read: {result.output}")
    return result.output


def snapshot_record(snapshot: Snapshot) -> str:
    return json.dumps(
        {
            "name": snapshot.name,
            "guid": snapshot.guid,
            "created": snapshot.created.isoformat(),
            "facts": snapshot.facts.model_dump(mode="json"),
            "received": snapshot.received,
        }
    )


def read_snapshot(raw: str) -> Snapshot | None:
    if not raw:
        return None
    try:
        values = json.loads(raw)
        return Snapshot(
            str(values["name"]),
            str(values["guid"]),
            datetime.fromisoformat(values["created"]),
            BackupFacts.model_validate(values["facts"]),
            values["received"] is True,
        )
    except (KeyError, TypeError, ValueError, ValidationError) as error:
        raise ContainerHostError("The data set's backup receipt could not be read.") from error


@dataclass(frozen=True)
class Storage:
    root: str
    run: Callable[..., str]
    receive: Callable[[PurePosixPath, Iterable[bytes], Mapping[str, str]], None] | None = None

    @classmethod
    def on(cls, client: docker.DockerClient, address: str, root: str) -> Storage:
        return cls.for_location(root, partial(run_on, client, address), partial(receive_on, client, address))

    @classmethod
    def for_location(
        cls,
        root: str,
        run: Callable[..., str],
        receive: Callable[[PurePosixPath, Iterable[bytes], Mapping[str, str]], None] | None = None,
    ) -> Storage:
        if root != str(DATA):
            raise ContainerHostRefused(f"The product's data must use the delegated folder {DATA}.")
        return cls(root, run, receive)

    def name(self, data_set: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", data_set):
            raise ContainerHostRefused(f"Invalid data set name {data_set!r}.")
        return f"{self.root}/{data_set}"

    def directory(self, data_set: str) -> PurePosixPath:
        return PurePosixPath(self.name(data_set))

    def volume_directory(self, data_set: str, *, copied: bool) -> PurePosixPath:
        return self.directory(data_set) / ("view" if copied else "plain")

    def overlay(self, action: str, source: str, destination: str, *details: str) -> str:
        self.name(source)
        self.name(destination)
        return self.run("overlay-data", action, self.root, source, destination, *details)

    def filesystem(self) -> str:
        return self.overlay("filesystem", "source", "record").strip()

    def is_nearly_full(self) -> bool:
        free, total = map(int, self.overlay("room", "source", "record").split())
        return free * 100 < total * HEADROOM_PERCENT

    def owner(self, data_set: str) -> str:
        return self.overlay("owner", data_set, "record").strip()

    def inventory_folders(self, found: list[DataSet], require_time: Callable[[], None]) -> list[FolderRead]:
        observations: list[FolderRead] = []
        for group in batched(found, INVENTORY_FOLDERS_PER_READ, strict=False):
            try:
                require_time()
                observations.extend(self.read_inventory_group(group))
            except ContainerHostError as error:
                observations.extend(FolderRead("", None, "", str(error)) for _ in found[len(observations) :])
                break
        return observations

    def read_inventory_group(self, group: tuple[DataSet, ...]) -> list[FolderRead]:
        locations = [(item.copy_of or item.data_set, item.data_set if item.copy_of is not None else None) for item in group]
        raw = self.overlay("inventory", "source", "record", json.dumps(locations))
        try:
            rows = FOLDER_READS.validate_json(raw)
        except ValidationError:
            raise ContainerHostError("The delegated storage returned an invalid folder inventory.") from None
        if len(rows) != len(group):
            raise ContainerHostError("The delegated storage did not answer for every requested folder.")
        return rows

    def overlay_options(self, source: str, destination: str, part: str) -> dict[str, str]:
        layer = Overlay(Path(self.directory(source) / "plain" / part), Path(self.directory(destination) / part))
        return {"type": "overlay", "device": "overlay", "o": ",".join((*layer.layers, *MOUNT_OPTIONS))}

    def volume_options(
        self, product: str, lane: str, data_set: str, part: str, *, fresh: bool, overlay_source: str | None = None
    ) -> dict[str, str]:
        if overlay_source is not None:
            return self.overlay_options(overlay_source, data_set, part)
        if fresh:
            self.overlay("prepare", data_set, part, f"{product}/{lane}")
        return {"type": "none", "o": "bind", "device": str(self.volume_directory(data_set, copied=not fresh) / part)}

    def clone(self, copy: CloneDataSet) -> None:
        if not is_generation(copy.generation):
            raise ContainerHostRefused(f"Invalid generation for the copy of {copy.source}.")
        owner = f"{copy.product}/{copy.lane}"
        files_part = ("files",) if len(copy.volumes) == ODOO_COPY_VOLUME_COUNT else ()
        if copy.release_copy:
            self.overlay("native", copy.source, copy.destination, owner, "database", *files_part)
        else:
            self.overlay("materialize", copy.source, copy.destination, owner, *files_part)

    def prepare_restore(self, snapshot: Snapshot, lane: str, name: str, generation: str) -> None:
        if not is_generation(generation):
            raise ContainerHostRefused("The restore does not identify its request.")
        self.overlay("restore-prepare", name, "record", f"{snapshot.facts.product}/{lane}", generation)

    def share_saved_files(self, source: str, name: str, owner: str) -> dict[str, str]:
        try:
            found = SHARED_FILES.validate_json(self.overlay("restore-share", source, name, owner))
        except ValidationError:
            reason = "The storage did not list the saved files a restore can share."
            raise ContainerHostRefused(reason) from None
        return {path: access for access, paths in found.items() for path in paths}

    def restore(
        self, snapshot: Snapshot, lane: str, name: str, stream: Iterable[bytes] | None, shared: Mapping[str, str] | None = None
    ) -> None:
        owner = f"{snapshot.facts.product}/{lane}"
        receipt = snapshot_record(snapshot)
        if stream is None:
            self.overlay("restore-preview", snapshot.facts.data_set, name, owner, receipt)
        elif self.receive is None:
            raise ContainerHostRefused("The executor does not have a connection that can restore storage.")
        else:
            self.receive(self.directory(name) / "incoming", stream, shared or {})
        self.overlay("restore-finish", name, "record", owner, receipt, "files" if snapshot.facts.files else "database")

    def restored_snapshot(self, data_set: str) -> Snapshot | None:
        return read_snapshot(self.overlay("restored", data_set, "record"))

    def restore_attempts(self, product: str, lane: str, generation: str) -> list[str]:
        return self.overlay("restore-attempts", "source", "record", f"{product}/{lane}", generation).splitlines()

    def save_preview(self, facts: BackupFacts) -> None:
        snapshot = Snapshot(facts.data_set, facts.generation, datetime.now().astimezone(), facts)
        self.overlay("save-preview", facts.data_set, "record", f"{facts.product}/testing", snapshot_record(snapshot))

    def testing_preview(self, product: str, registration: int, data_set: str) -> Snapshot | None:
        raw = self.overlay("preview-source", data_set, "record")
        try:
            entry = read_snapshot(raw)
        except ContainerHostError as error:
            raise ContainerHostRefused("Refresh testing to replace its unreadable preview receipt.") from error
        if entry and (entry.facts.product, entry.facts.registration, entry.facts.data_set) == (product, registration, data_set):
            return entry
        return None

    def keep(self, found: DataSet) -> None:
        self.overlay("keep", found.data_set, "record", f"{found.product}/{found.lane}")

    def is_kept(self, found: DataSet) -> bool:
        return self.overlay("kept", found.data_set, "record").strip() != "no"

    def require_not_kept(self, found: DataSet) -> None:
        if self.is_kept(found):
            raise ContainerHostRefused(f"Data set {found.data_set} is marked to keep.")

    def remove(self, found: DataSet) -> None:
        self.overlay("remove", found.data_set, "record", f"{found.product}/{found.lane}")
