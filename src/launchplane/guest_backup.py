import base64
import re
from collections.abc import Generator, Iterator
from compression.zstd import ZstdFile
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath
from time import monotonic, sleep
from typing import Final, NamedTuple
from urllib.parse import quote, urlsplit

import requests
from pydantic import BaseModel, TypeAdapter

from launchplane.backup import BackupFacts, Snapshot
from launchplane.instance import is_generation

HEAVY_TASKS: Final = frozenset(
    {
        "vzdump",
        "vzdelsnapshot",
        "vzsnapshot",
        "vzrestore",
        "vzclone",
        "move_volume",
        "qmrestore",
        "qmclone",
        "qmmove",
        "qmigrate",
        "vzmigrate",
        "imgcopy",
    }
)
RELEASE_NOTES: Final = "Launchplane release "
REQUEST_TIMEOUT: Final = 15


class GuestBackupError(RuntimeError):
    pass


class GuestBackupUnavailable(GuestBackupError):
    pass


class GuestSnapshotPending(GuestBackupUnavailable):
    pass


class GuestBackupTaskFailed(GuestBackupError):
    pass


def tar_chunks(chunks: Iterator[bytes]) -> Iterator[bytes]:
    end = b""
    size = 0
    for chunk in chunks:
        end = (end + chunk[-1024:])[-1024:]
        size += len(chunk)
        yield chunk
    if size % 512 or end != bytes(1024):
        raise GuestBackupError("PBS ended the data-set tar before its closing blocks.")


class GuestTask(BaseModel):
    upid: str | None = None
    status: str | None = None
    exitstatus: str | None = None
    type: str | None = None
    id: str | None = None


class Verification(BaseModel):
    state: str


class GuestBinding(BaseModel, extra="forbid", frozen=True):
    origin: str
    node: str
    storage: str
    vmid: int
    hostname: str


class Archive(BaseModel):
    vmid: int
    volid: str
    ctime: int
    size: int
    notes: str | None = None
    verification: Verification | None = None

    @property
    def created(self) -> datetime:
        return datetime.fromtimestamp(self.ctime, UTC)

    @property
    def failed(self) -> bool:
        return self.verification is not None and self.verification.state == "failed"

    def release(self) -> Snapshot | None:
        if self.notes is None or not self.notes.startswith(RELEASE_NOTES):
            return None
        try:
            facts = BackupFacts.model_validate_json(base64.urlsafe_b64decode(self.notes.removeprefix(RELEASE_NOTES)))
        except ValueError:
            return None
        return Snapshot(self.volid, self.volid, self.created, facts)


class ReleaseWindow(NamedTuple):
    build: str
    started: int
    ended: int


class GuestBackup:
    def __init__(self, session: requests.Session, origin: str, node: str, storage: str, vmid: int) -> None:
        address = urlsplit(origin)
        if (
            address.scheme != "https"
            or not address.hostname
            or address.username is not None
            or address.path not in ("", "/")
            or address.query
            or address.fragment
            or vmid < 100
        ):
            raise GuestBackupError("The guest backup binding needs a verified HTTPS host and a container ID.")
        self.session = session
        self.origin = origin.rstrip("/")
        self.node = f"/nodes/{quote(node, safe='')}"
        self.storage = quote(storage, safe="")
        self.guest = f"{self.node}/lxc/{vmid}"
        self.vmid = vmid
        self.data_volume: tuple[str, str] | None = None

    @classmethod
    def connect(cls, origin: str, node: str, storage: str, vmid: int, token_file: Path, ca: Path) -> GuestBackup:
        session = requests.Session()
        session.trust_env = False
        session.verify = str(ca)
        session.headers["Authorization"] = f"PVEAPIToken={token_file.read_text().strip()}"
        return cls(session, origin, node, storage, vmid)

    def ask(self, method: str, path: str, **fields: str | int) -> object:
        try:
            response = self.session.request(
                method,
                f"{self.origin}/api2/json{path}",
                params=fields if method == "GET" else None,
                data=fields if method in ("POST", "PUT") else None,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as error:
            raise GuestBackupUnavailable(f"Could not reach Proxmox while handling {method} {path}.") from error
        if not 200 <= response.status_code < 300:
            denied = GuestBackupUnavailable if response.status_code == 429 or response.status_code >= 500 else GuestBackupError
            raise denied(f"Proxmox returned HTTP {response.status_code} while handling {method} {path}.")
        try:
            return response.json()["data"]
        except (KeyError, ValueError) as error:
            raise GuestBackupError(f"Could not confirm the Proxmox reply to {method} {path}.") from error

    def archives(self) -> list[Archive]:
        data = self.ask("GET", f"{self.node}/storage/{self.storage}/content", content="backup", vmid=self.vmid)
        if not isinstance(data, list):
            raise GuestBackupError("Proxmox did not return a list of PBS archives.")
        records = TypeAdapter(list[Archive]).validate_python(data)
        prefix = f"{self.storage}:backup/ct/{self.vmid}/"
        return [archive for archive in records if archive.vmid == self.vmid and archive.volid.startswith(prefix)]

    def check_guest(self, hostname: str) -> None:
        config = TypeAdapter(dict[str, object]).validate_python(self.ask("GET", f"{self.guest}/config"))
        if config.get("hostname") != hostname:
            raise GuestBackupError("The bound LXC reports a different hostname.")

    def checked_archives(self, registration: int) -> list[Snapshot]:
        snapshots: list[Snapshot] = []
        for archive in self.archives():
            if archive.size <= 0 or archive.verification is None or archive.verification.state != "ok":
                continue
            if (snapshot := archive.release()) is not None and snapshot.facts.registration == registration:
                snapshots.append(replace(snapshot, received=True))
        return sorted(snapshots, key=lambda entry: (entry.created, entry.name), reverse=True)

    def finished_archives(self) -> list[Archive]:
        finished = [archive for archive in self.archives() if archive.size > 0]
        return sorted(finished, key=lambda archive: (archive.ctime, archive.volid), reverse=True)

    # The host's scheduled backups carry no release notes, so the caller names the data they should hold.
    def opened_backup(self, volume: str, expected: BackupFacts) -> Snapshot | None:
        archive = next((each for each in self.finished_archives() if each.volid == volume and not each.failed), None)
        if archive is None:
            return None
        noted = archive.release()
        named = noted is not None and noted.facts.data_set and noted.facts.registration == expected.registration
        facts = noted.facts if noted is not None and named else expected
        return Snapshot(volume, volume, archive.created, facts.model_copy(update={"opened": True}), received=True)

    # Proxmox answers a missing folder like an outage, so look for each folder in the one above it.
    def holds_data(self, snapshot: Snapshot) -> bool:
        folder = f"/{self.archive_root(snapshot.name)}"
        for name in ("srv", "launchplane", "data", snapshot.facts.data_set):
            if not any(name == found for found, _ in self.archived_entries(snapshot.name, folder)):
                return False
            folder = f"{folder}/{name}"
        return True

    def archived_entries(self, volume: str, folder: str) -> list[tuple[object, object]]:
        path = folder if folder == "/" else base64.b64encode(folder.encode()).decode()
        root = f"{self.node}/storage/{self.storage}/file-restore/list"
        entries = TypeAdapter(list[dict[str, object]]).validate_python(self.ask("GET", root, volume=volume, filepath=path))
        return [(entry.get("text"), entry.get("leaf")) for entry in entries]

    def archive_root(self, volume: str) -> str:
        names = ("root.mpxar.didx", "root.pxar.didx")
        roots = {name for name, leaf in self.archived_entries(volume, "/") if name in names and leaf in (False, 0)}
        if len(roots) != 1:
            raise GuestBackupError("PBS did not identify one archived LXC filesystem.")
        return str(roots.pop())

    def still_lists(self, snapshot: Snapshot) -> bool:
        facts = snapshot.facts
        if facts.opened:
            return self.opened_backup(snapshot.name, facts) == snapshot
        return facts.registration is not None and any(
            snapshot.matches(checked) and snapshot.name == checked.name for checked in self.checked_archives(facts.registration)
        )

    @contextmanager
    def restore_data(self, snapshot: Snapshot) -> Generator[Iterator[bytes]]:
        facts = snapshot.facts
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", facts.data_set):
            raise GuestBackupError("The checked archive does not identify a data set to restore.")
        if not self.still_lists(snapshot):
            raise GuestBackupError("PBS no longer reports the exact checked archive.")
        root = f"{self.node}/storage/{self.storage}/file-restore"
        path = f"/{self.archive_root(snapshot.name)}/srv/launchplane/data/{facts.data_set}/plain"
        try:
            with self.session.get(
                f"{self.origin}/api2/json{root}/download",
                params={"volume": snapshot.name, "filepath": base64.b64encode(path.encode()).decode(), "tar": 1},
                stream=True,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith(
                    "application/octet-stream"
                ):
                    raise GuestBackupError(f"PBS could not open the checked data set (HTTP {response.status_code}).")
                with ZstdFile(response.raw) as stream:
                    yield tar_chunks(iter(partial(stream.read, 256 * 1024), b""))
        except (requests.RequestException, OSError, EOFError) as error:
            raise GuestBackupError("PBS could not stream the checked data set to testing.") from error

    def bind_data_volume(self, mounted: str) -> None:
        config = TypeAdapter(dict[str, object]).validate_python(self.ask("GET", f"{self.guest}/config"))
        disk = mounted.partition("[")[0].rsplit("/", 1)[-1]
        volumes: list[tuple[str, str]] = []
        for key, value in config.items():
            if not isinstance(value, str) or (key != "rootfs" and not key.startswith("mp")):
                continue
            volume = value.partition(",")[0]
            if disk and volume.partition(":")[2].rsplit("/", 1)[-1] == disk:
                volumes.append((key, value))
        if len(volumes) == 1:
            [(key, value)] = volumes
            volume, _, options = value.partition(",")
            if key == "rootfs" or "backup=1" in options.split(","):
                self.data_volume = (key, volume)
                return
        raise GuestBackupError("The running data is not on a backed-up volume of the bound LXC.")

    # PBS leaves out a mount point without backup=1, though a snapshot keeps it. The folder lives on the mount point
    # nearest above it, or on the root when none is.
    def bind_folder(self, folder: str) -> None:
        config = TypeAdapter(dict[str, object]).validate_python(self.ask("GET", f"{self.guest}/config"))
        key, value, depth = "rootfs", config.get("rootfs"), 0
        for name, mounted in config.items():
            if not name.startswith("mp") or not isinstance(mounted, str):
                continue
            point = next((PurePosixPath(option[3:]) for option in mounted.split(",")[1:] if option.startswith("mp=")), None)
            if point and point.is_absolute() and PurePosixPath(folder).is_relative_to(point) and len(point.parts) > depth:
                key, value, depth = name, mounted, len(point.parts)
        volume, _, options = value.partition(",") if isinstance(value, str) else ("", "", "")
        # PBS backs up only volumes on Proxmox storage. A host folder bound in is left out even with backup=1.
        stored = ":" in volume and not volume.startswith("/")
        if not stored or (key != "rootfs" and "backup=1" not in options.split(",")):
            raise GuestBackupError(
                f"{folder} is on {key} of the LXC, which its PBS backups leave out. Set backup=1 on {key} before releasing."
            )
        self.data_volume = (key, volume)

    def active_tasks(self) -> list[GuestTask]:
        data = self.ask("GET", f"{self.node}/tasks", source="active")
        if not isinstance(data, list):
            raise GuestBackupError("Proxmox did not return its active storage jobs.")
        return TypeAdapter(list[GuestTask]).validate_python(data)

    def heavy_tasks(self) -> list[GuestTask]:
        return [task for task in self.active_tasks() if task.type in HEAVY_TASKS]

    def storage_busy(self) -> bool:
        if self.heavy_tasks():
            return True
        config = TypeAdapter(dict[str, object]).validate_python(self.ask("GET", f"{self.guest}/config"))
        if lock := config.get("lock"):
            raise GuestBackupUnavailable(
                f"Proxmox reports the bound LXC lock {lock}. Check whether the storage work is still running."
            )
        return False

    def start_backup(self, facts: BackupFacts) -> str | Snapshot | None:
        if archive := self.release_archive(facts):
            return archive
        if self.storage_busy():
            return None
        if archive := self.release_archive(facts):
            return archive
        notes = RELEASE_NOTES + base64.urlsafe_b64encode(facts.model_dump_json().encode()).decode()
        if len(notes) > 1024:
            raise GuestBackupError("The release facts do not fit in the PBS archive notes.")
        task_id = self.ask(
            "POST",
            f"{self.node}/vzdump",
            vmid=self.vmid,
            storage=self.storage,
            mode="snapshot",
            remove=0,
            lockwait=1,
            **{"notes-template": notes, "notification-mode": "none", "pbs-change-detection-mode": "metadata"},
        )
        return self.require_task(task_id)

    def task(self, task_id: str) -> GuestTask:
        return GuestTask.model_validate(self.ask("GET", f"{self.node}/tasks/{quote(self.require_task(task_id), safe='')}/status"))

    def check_backup(self, task_id: str, facts: BackupFacts) -> Snapshot | None:
        task = self.task(task_id)
        if (task.type, task.id) != ("vzdump", str(self.vmid)):
            raise GuestBackupTaskFailed("The backup task belongs to another operation or container.")
        if task.status != "stopped":
            return None
        if task.exitstatus != "OK":
            raise GuestBackupTaskFailed("This request's PBS task failed. Start a new request after resolving the backup failure.")
        archive = self.release_archive(facts)
        if archive is None:
            raise GuestBackupTaskFailed(
                "The finished PBS task has no archive matching the current build and data. Start a new request."
            )
        return archive

    def release_archive(self, facts: BackupFacts) -> Snapshot | None:
        matches: list[Snapshot] = []
        for archive in self.archives():
            if archive.size <= 0 or (archive.verification is not None and archive.verification.state != "ok"):
                continue
            snapshot = archive.release()
            if snapshot is not None and snapshot.facts == facts:
                matches.append(snapshot)
        if len(matches) > 1:
            raise GuestBackupError("PBS reported more than one archive for the same release.")
        if not matches:
            return None
        [archive] = matches
        archived_config = self.ask("GET", f"{self.node}/vzdump/extractconfig", volume=archive.name)
        if not isinstance(archived_config, str) or not any(line.startswith("rootfs: ") for line in archived_config.splitlines()):
            raise GuestBackupError("PBS could not read the container configuration from the release archive.")
        if self.data_volume is not None:
            key, volume = self.data_volume
            if not any(line.partition(",")[0] == f"{key}: {volume}" for line in archived_config.splitlines()):
                raise GuestBackupError("The release archive does not cover the running data volume.")
        return archive

    def list_snapshots(self) -> list[dict[str, object]]:
        return TypeAdapter(list[dict[str, object]]).validate_python(self.ask("GET", f"{self.guest}/snapshot"))

    def snapshot(self, name: str, facts: BackupFacts, *, wait_for_storage: bool = True) -> str | None:
        if any(row.get("name") == name for row in self.list_snapshots()):
            self.check_snapshot(name, facts)
            return None
        if wait_for_storage and self.storage_busy():
            raise GuestSnapshotPending("Launchplane is waiting for storage jobs before taking the release snapshot.")
        task_id = self.ask("POST", f"{self.guest}/snapshot", snapname=name, description=facts.model_dump_json())
        return self.require_task(task_id)

    def prune_snapshots(
        self, product: str, registration: int, current: str, older: dict[str, ReleaseWindow], *, capture: str | None = None
    ) -> bool:
        rows = self.list_snapshots()
        if not any(row.get("name") == f"lp-{capture or current}" and not row.get("snapstate") for row in rows):
            raise GuestBackupError("Could not find the new release snapshot. Leaving older snapshots in place.")
        for row in rows:
            facts = self.release_snapshot(row, product, registration, older)
            if facts is None or facts.generation == current:
                continue
            if self.storage_busy():
                return False
            name = facts.snapshot_name
            captured = self.snapshot_config(name, facts.model_dump_json(exclude_unset=True))
            if captured.get("snaptime") != row["snaptime"]:
                raise GuestBackupError("The older snapshot changed before cleanup. Leaving it in place.")
            job = self.require_task(self.ask("DELETE", f"{self.guest}/snapshot/{name}"))
            self.confirm_removal(name, job)
        return True

    def confirm_removal(self, name: str, job: str) -> None:
        self.wait_for_snapshot_task(job, "vzdelsnapshot", "Still waiting for the older release snapshot to be removed.")
        if any(item.get("name") == name for item in self.list_snapshots()):
            raise GuestBackupError("Proxmox did not confirm removal of the older release snapshot.")

    def wait_for_snapshot_task(self, job: str, operation: str, waiting: str) -> None:
        deadline = monotonic() + REQUEST_TIMEOUT
        while True:
            task = self.task(job)
            if task.status == "stopped":
                if (task.type, task.id, task.exitstatus) != (operation, str(self.vmid), "OK"):
                    raise GuestBackupError("The container snapshot task did not complete successfully.")
                return
            if monotonic() >= deadline:
                raise GuestSnapshotPending(waiting)
            sleep(0.2)

    @staticmethod
    def release_snapshot(
        row: dict[str, object], product: str, registration: int, older: dict[str, ReleaseWindow]
    ) -> BackupFacts | None:
        description, captured = row.get("description"), row.get("snaptime")
        if not isinstance(description, str) or not isinstance(captured, int):
            return None
        try:
            facts = BackupFacts.model_validate_json(description)
        except ValueError:
            return None
        release = older.get(facts.generation)
        if (
            release
            and release.started <= captured <= release.ended
            and is_generation(facts.generation)
            and (facts.capture is None or is_generation(facts.capture))
            and row.get("name") == facts.snapshot_name
            and (facts.product, facts.registration, facts.lane, facts.release_build)
            == (product, registration, "production", release.build)
            and description.strip() == facts.model_dump_json(exclude_unset=True)
        ):
            if row.get("snapstate"):
                raise GuestBackupUnavailable("An older release snapshot is still changing. Check its Proxmox task.")
            return facts
        return None

    def check_snapshot(self, name: str, facts: BackupFacts, task_id: str | None = None) -> None:
        if task_id:
            self.wait_for_snapshot_task(task_id, "vzsnapshot", "Launchplane is waiting for the release snapshot to finish.")
        volumes = self.snapshot_volumes()
        captured = self.snapshot_config(name, facts.model_dump_json())
        if any(captured.get(key) != value for key, value in volumes.items()):
            raise GuestBackupError("The snapshot's volumes do not match the container's current volumes.")

    def snapshot_volumes(self) -> dict[str, object]:
        current = TypeAdapter(dict[str, object]).validate_python(self.ask("GET", f"{self.guest}/config"))
        if not current.get("rootfs"):
            raise GuestBackupError("Proxmox did not report the container's current root filesystem.")
        volumes = {key: value for key, value in current.items() if key == "rootfs" or key.startswith("mp")}
        if any(
            not isinstance(value, str) or ":" not in value.partition(",")[0] or value.startswith("/") for value in volumes.values()
        ):
            raise GuestBackupError("The container has a mount outside its managed snapshot storage.")
        return volumes

    def snapshot_config(self, name: str, expected: str) -> dict[str, object]:
        path = f"{self.guest}/snapshot/{quote(name, safe='')}/config"
        config = TypeAdapter(dict[str, object])
        captured = config.validate_python(self.ask("GET", path))
        if captured.get("snapstate") == "prepare":
            if any((task.type, task.id) == ("vzsnapshot", str(self.vmid)) for task in self.active_tasks()):
                raise GuestSnapshotPending("Launchplane is waiting for the LXC snapshot to finish.")
            captured = config.validate_python(self.ask("GET", path))
            if captured.get("snapstate") == "prepare":
                raise GuestBackupError("Proxmox reports a snapshot preparing with no running task. Check the LXC.")
        description = captured.get("description")
        if captured.get("snapstate") or not isinstance(description, str) or description.strip() != expected:
            raise GuestBackupError("Proxmox did not report the snapshot requested for this release.")
        return captured

    @staticmethod
    def require_task(task_id: object) -> str:
        if not isinstance(task_id, str) or not task_id.startswith("UPID:"):
            raise GuestBackupError("Proxmox did not return a task ID.")
        return task_id
