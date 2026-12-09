import json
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
TASK = "UPID:bed-fixture:vzsnapshot"


class ReportedGuest(GuestBackup):
    def __init__(self, binding: GuestBinding, config: dict[str, str]) -> None:
        super().__init__(requests.Session(), binding.origin, binding.node, binding.storage, binding.vmid)
        self.config = config
        self.snapshots: dict[str, dict[str, str | int]] = {}

    def ask(self, method: str, path: str, **fields: str | int) -> object:
        snapshots = f"{self.guest}/snapshot"
        if (method, path) == ("POST", snapshots):
            self.snapshots[str(fields["snapname"])] = self.config | {"description": fields["description"]}
            return TASK
        if method != "GET":
            raise GuestBackupError(f"No Proxmox bed reply for {method} {path}.")
        if path == f"{self.guest}/config":
            return self.config
        if path == snapshots:
            return [{"name": name} for name in self.snapshots]
        if path.startswith(f"{snapshots}/") and path.endswith("/config"):
            return self.snapshots[path.removeprefix(f"{snapshots}/").removesuffix("/config")]
        if path == f"{self.node}/tasks/{quote(TASK, safe='')}/status":
            return {"type": "vzsnapshot", "id": str(self.vmid), "status": "stopped", "exitstatus": "OK"}
        if path in (f"{self.node}/tasks", f"{self.node}/storage/{self.storage}/content"):
            return []
        raise GuestBackupError(f"No Proxmox bed reply for {method} {path}.")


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
