import json
import time
from collections.abc import Callable
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBinding

from .holds import HOLDS

BED_ORIGIN = "https://pve-bed.invalid"
BED_REPORT = "proxmox-bed.json"
REPORT = HOLDS / BED_REPORT
SNAPSHOT = "UPID:bed-fixture:vzsnapshot"
BACKUP = "UPID:bed-fixture:vzdump:"
# While this file exists, the server backs up another guest, as its scheduled job does.
OTHER_BACKUP = HOLDS / "other-backup"
BACKUP_SECONDS = 8


class Server:
    def __init__(self) -> None:
        self.archives: list[dict[str, str | int]] = []
        self.snapshots: dict[str, dict[str, str | int]] = {}

    def running(self) -> list[dict[str, str | int]]:
        now = time.time()
        own = [entry for entry in self.archives if now < int(entry["ctime"]) + BACKUP_SECONDS]
        tasks: list[dict[str, str | int]] = [{"type": "vzdump", "id": str(entry["vmid"]), "status": "running"} for entry in own]
        return [*tasks, {"type": "vzdump", "id": "", "status": "running"}] if OTHER_BACKUP.is_file() else tasks


# Every connection reaches the same server, so what one attempt started the next one finds.
SERVER = Server()


class ReportedGuest(GuestBackup):
    def __init__(self, binding: GuestBinding, config: dict[str, str]) -> None:
        super().__init__(requests.Session(), binding.origin, binding.node, binding.storage, binding.vmid)
        self.config = config

    def start(self, path: str, fields: dict[str, str | int]) -> str:
        if path == f"{self.guest}/snapshot":
            SERVER.snapshots[str(fields["snapname"])] = self.config | {"description": fields["description"]}
            return SNAPSHOT
        if path != f"{self.node}/vzdump":
            raise GuestBackupError(f"No Proxmox bed reply for POST {path}.")
        if SERVER.running():
            raise GuestBackupError("The bed's server was asked for two backups at once.")
        number = len(SERVER.archives)
        volume = f"{self.storage}:backup/ct/{self.vmid}/{number}"
        archive = {"vmid": self.vmid, "volid": volume, "ctime": int(time.time()), "size": 1024, "notes": fields["notes-template"]}
        SERVER.archives.append(archive)
        return f"{BACKUP}{number}"

    def ask(self, method: str, path: str, **fields: str | int) -> object:
        if method == "POST":
            return self.start(path, fields)
        snapshots, tasks = f"{self.guest}/snapshot", f"{self.node}/tasks"
        replies: dict[str, object] = {
            f"{self.guest}/config": self.config,
            snapshots: [{"name": name} for name in SERVER.snapshots],
            tasks: SERVER.running(),
            f"{self.node}/vzdump/extractconfig": "\n".join(f"{name}: {value}" for name, value in self.config.items()),
            f"{self.node}/storage/{self.storage}/content": [
                entry for entry in SERVER.archives if time.time() >= int(entry["ctime"]) + BACKUP_SECONDS
            ],
            f"{tasks}/{quote(SNAPSHOT, safe='')}/status": self.ended("vzsnapshot"),
        }
        replies |= {f"{snapshots}/{name}/config": config for name, config in SERVER.snapshots.items()}
        for number, entry in enumerate(SERVER.archives):
            done = time.time() >= int(entry["ctime"]) + BACKUP_SECONDS
            state = self.ended("vzdump") if done else {"type": "vzdump", "id": str(self.vmid), "status": "running"}
            replies[f"{tasks}/{quote(f'{BACKUP}{number}', safe='')}/status"] = state
        if method != "GET" or path not in replies:
            raise GuestBackupError(f"No Proxmox bed reply for {method} {path}.")
        return replies[path]

    def ended(self, kind: str) -> dict[str, str]:
        return {"type": kind, "id": str(self.vmid), "status": "stopped", "exitstatus": "OK"}


def reported_host(prepared: Callable[..., Any]) -> Callable[..., Any]:
    def read(_cls: type, name: str, number: int | None = None) -> Any:  # noqa: ANN401 uses the deployed Odoo type
        host = prepared(name, number)
        if host.guest is not None or not REPORT.is_file():
            return host
        report = json.loads(REPORT.read_text())
        if report["address"] != host.address:
            return host
        return replace(host, guest=GuestBinding.model_validate(report["guest"]))

    return read


def reported_connection(connect: Callable[..., GuestBackup]) -> Callable[..., GuestBackup]:
    def open_guest(_cls: type, origin: str, node: str, storage: str, vmid: int, token_file: Path, ca: Path) -> GuestBackup:
        if origin != BED_ORIGIN:
            return connect(origin, node, storage, vmid, token_file, ca)
        report = json.loads(REPORT.read_text())
        binding = GuestBinding.model_validate(report["guest"])
        if (binding.origin, binding.node, binding.storage, binding.vmid) != (origin, node, storage, vmid):
            raise GuestBackupError("The recorded Proxmox replies belong to a different bed.")
        return ReportedGuest(binding, report["config"])

    return open_guest


def install() -> None:
    host = import_module("odoo.addons.launchplane.hosts").Host
    guest = import_module("launchplane.guest_backup").GuestBackup
    host.prepared = classmethod(reported_host(host.prepared))
    guest.connect = classmethod(reported_connection(guest.connect))
