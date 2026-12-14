import json
import re
import shlex
import shutil
import socket
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit

from launchplane.guest_backup import HEAVY_TASKS, Archive
from tests.bed import CONTROL_SHELL, LAUNCHPLANE_URL, SCRATCH_SHELL, odoo_directory, on_control, on_scratch
from tests.journey_api import Receipt

RANGE = range(300, 400)
TAG = "lp-throwaway"
LOCK = "/run/lock/lp-throwaway-beds.lock"


class BedHost:
    def __init__(self, settings: dict[str, Any], receipt: Receipt) -> None:
        self.settings = settings
        self.receipt = receipt
        self.host = str(settings["ssh"])
        self.origin = str(settings["origin"])
        self.node = str(settings["node"])
        self.cc = int(settings["control"])
        self.scratch = self.cc + 1
        self.guest = int(settings["guest"])
        self.template = int(settings["scratch_template"])
        self.pool = str(settings["pool"])
        self.storage = str(settings["storage"])
        self.pbs = int(settings["pbs_guest"])
        self.datastore = str(settings["datastore"])
        self.namespace = str(settings["namespace"])
        self.ssh = shutil.which("ssh")
        self.checked: set[int] = set()
        self.started: dict[int, float] = {}
        self.owns_guest = False
        self.name = ""
        self.binding_prepared = False
        self.lock: subprocess.Popen[str] | None = None
        if (
            self.cc % 2
            or self.ssh is None
            or not {self.cc, self.scratch, self.guest} <= set(RANGE)
            or self.guest in (self.cc, self.scratch)
            or self.pbs in {self.cc, self.scratch, self.guest, 104, 117}
            or self.template in {104, 117}
            or urlsplit(self.origin).scheme != "https"
            or not all(
                re.fullmatch(r"[a-zA-Z0-9._-]+", item) and not item.startswith("-")
                for item in (self.host, self.node, self.pool, self.storage, self.datastore, self.namespace)
            )
        ):
            raise ValueError("Supply the booking and the existing scoped PVE/PBS configuration.")
        if (
            len(CONTROL_SHELL) != 1
            or Path(CONTROL_SHELL[0]).name != f"lp-control-tb{self.cc}"
            or len(SCRATCH_SHELL) != 1
            or Path(SCRATCH_SHELL[0]).name != f"lp-scratch-tb{self.cc}"
            or urlsplit(LAUNCHPLANE_URL).hostname != f"lp-tb{self.cc}.{settings['guest_domain']}"
        ):
            raise ValueError("Use the wrappers and URL of the same tagged control and scratch pair.")

    def remote(self, *words: str, given: str | None = None) -> str:
        result = subprocess.run(  # noqa: S603
            [str(self.ssh), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.host, shlex.join(words)],
            input=given,
            capture_output=True,
            text=True,
            check=False,
            timeout=150,
        )
        if result.returncode:
            raise RuntimeError(f"{words[0]} failed on the assigned Proxmox host: {result.stderr.strip()}")
        return result.stdout

    def inventory(self) -> list[dict[str, Any]]:
        return json.loads(self.remote("pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"))

    def archives(self) -> list[dict[str, Any]]:
        return json.loads(
            self.remote(
                "pvesh",
                "get",
                f"/nodes/{self.node}/storage/{self.storage}/content",
                "--content",
                "backup",
                "--vmid",
                str(self.guest),
                "--output-format",
                "json",
            )
        )

    def active_tasks(self) -> list[dict[str, Any]]:
        return json.loads(self.remote("pvesh", "get", f"/nodes/{self.node}/tasks", "--source", "active", "--output-format", "json"))

    def require_booking(self) -> None:
        if self.lock is None or self.lock.poll() is not None:
            raise RuntimeError("The nightly bed lock is no longer held.")

    def confirm_wrappers(self) -> None:
        command = "hostname -s; hostname -I"
        installed = shlex.quote(f"{odoo_directory()}/.env")
        control = f"if grep -q '^LAUNCHPLANE_PRODUCTION_REVISION=' {installed} 2>/dev/null; then exit 1; fi; {command}"
        name = f"lp-tb{self.cc}"
        for host, proof in ((name, on_control(control)), (f"{name}-host", on_scratch(command))):
            lines = proof.splitlines()
            address = socket.gethostbyname(f"{host}.{self.settings['guest_domain']}")
            if len(lines) != 2 or lines[0] != host or address not in lines[1].split():
                raise RuntimeError("The assigned helper did not identify the booked bed.")

    def preflight(self) -> None:
        if self.remote("hostname", "-s").strip() != self.node:
            raise RuntimeError("The assigned Proxmox machine did not identify itself.")
        guests = {int(row["vmid"]): row for row in self.inventory() if row.get("node") == self.node}
        store = json.loads(self.remote("pvesh", "get", f"/storage/{self.storage}", "--output-format", "json"))
        if (store.get("type"), store.get("datastore"), store.get("namespace")) != ("pbs", self.datastore, self.namespace):
            raise RuntimeError("The configured backup storage does not name the assigned throwaway PBS namespace.")
        seen = set(self.settings["reviewed_running_guests"])
        running = {vmid for vmid, row in guests.items() if row["status"] == "running"}
        if unknown := running - seen:
            raise RuntimeError(f"Check the live product placement of newly running guests {sorted(unknown)} before booking.")
        if self.guest in guests or self.archives():
            raise RuntimeError("The temporary guest or its scoped archives already exist.")
        for vmid in (self.cc, self.scratch):
            row = guests.get(vmid, {})
            if TAG not in (row.get("tags") or "").split(";") or row.get("pool") != self.pool or row.get("status") != "running":
                raise RuntimeError("The booked control and scratch must be running tagged beds in the scoped pool.")
        template = guests.get(self.template, {})
        if not template.get("template") or "lp-template" not in (template.get("tags") or "").split(";"):
            raise RuntimeError("The assigned scratch template did not identify itself.")
        pbs = guests.get(self.pbs, {})
        if pbs.get("name") != self.settings["pbs_name"] or pbs.get("status") != "running":
            raise RuntimeError("The assigned PBS container is absent or has a different identity.")
        if any(task.get("type") in HEAVY_TASKS for task in self.active_tasks()):
            raise RuntimeError("Proxmox is running a storage job. The bed was not changed.")
        self.confirm_wrappers()
        self.receipt.record("host inventory", {"node": self.node, "beds": [self.cc, self.scratch], "running": sorted(running)})

    @contextmanager
    def booking(self) -> Generator[None]:
        command = shlex.join(["flock", "-n", LOCK, "sh", "-c", "printf 'booked\n'; cat >/dev/null"])
        with subprocess.Popen(  # noqa: S603
            [
                str(self.ssh),
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=2",
                self.host,
                command,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as lock:
            if lock.stdout is None or lock.stdin is None or lock.stdout.readline().strip() != "booked":
                raise RuntimeError("The nightly bed lock could not be booked.")
            self.receipt.record("bed lock held", {"control": self.cc, "scratch": self.scratch})
            self.lock = lock
            try:
                self.preflight()
                yield
            finally:
                lock.stdin.close()
                lock.wait(timeout=15)
                self.lock = None
                self.receipt.record("bed lock released", {"control": self.cc, "scratch": self.scratch})

    def create(self, marker: str, private: Path) -> None:
        self.require_booking()
        self.preflight()
        if not re.fullmatch(r"lp-journey-[a-z0-9-]{8,34}", marker):
            raise ValueError("Name the temporary guest with this run's Journey marker.")
        self.name = f"lp-tb{self.guest - 1}-{marker}-host"
        self.owns_guest = True
        self.remote(
            "pct",
            "clone",
            str(self.template),
            str(self.guest),
            "--hostname",
            self.name,
            "--pool",
            self.pool,
            "--full",
            "0",
        )
        self.remote("pct", "set", str(self.guest), "--tags", TAG, "--cores", "2", "--memory", "3072", "--onboot", "0")
        self.remote("pct", "start", str(self.guest))
        address = f"{self.name}.{self.settings['guest_domain']}"
        self.await_address(address)
        scratch = private / f"lp-scratch-tb{self.guest - 1}"
        remote = shlex.join(["pct", "exec", str(self.guest), "--", "bash", "-lc"])
        scratch.write_text(
            f"#!/bin/bash\nset -eu\nprintf -v command '%s %q' {shlex.quote(remote)} \"$1\"\n"
            f'exec ssh -o BatchMode=yes {shlex.quote(self.host)} "$command"\n'
        )
        scratch.chmod(0o700)
        if len(CONTROL_SHELL) != 1:
            raise RuntimeError("The documented attachment helper needs one named control wrapper.")
        self.binding_prepared = True
        subprocess.run(  # noqa: S603
            ["./scripts/prepare-bed-host", CONTROL_SHELL[0], str(scratch), marker, address, "2"],
            check=True,
            timeout=180,
        )
        self.stage_binding(marker)
        on_control(f"cd {shlex.quote(odoo_directory())} && ./upgrade-offline --guard python3 host_access.py attach {marker}")
        self.receipt.record("throwaway production attachment", {"vmid": self.guest, "hostname": self.name, "host": marker})

    def await_address(self, address: str) -> None:
        deadline = monotonic() + 120
        waiting = "eth0 has no IPv4 address"
        while monotonic() < deadline:
            interfaces = json.loads(
                self.remote("pct", "exec", str(self.guest), "--", "ip", "-j", "-4", "address", "show", "dev", "eth0")
            )
            addresses = [lease["local"] for interface in interfaces for lease in interface.get("addr_info", [])]
            waiting = "eth0 has no IPv4 address"
            for guest_ip in addresses:
                waiting = "the IPv4 address has no reverse DNS name"
                try:
                    canonical, aliases, _ = socket.gethostbyaddr(guest_ip)
                    waiting = "the reverse DNS record names another guest"
                    if address not in {name.rstrip(".").lower() for name in [canonical, *aliases]}:
                        continue
                    waiting = "the full hostname has no forward DNS address"
                    resolved = socket.gethostbyname(address)
                except socket.herror, socket.gaierror:
                    continue
                waiting = "the forward DNS address belongs to another guest"
                if resolved == guest_ip:
                    self.receipt.record(
                        "temporary guest DNS verified", {"hostname": address, "vmid": self.guest, "address": guest_ip}
                    )
                    return
            sleep(2)
        raise TimeoutError(f"DNS did not confirm temporary guest {self.guest} ({address}) because {waiting}.")

    def stage_binding(self, marker: str) -> None:
        folder = f"{odoo_directory()}/tls/hosts/{marker}"
        binding = {"origin": self.origin, "node": self.node, "storage": self.storage, "vmid": self.guest, "hostname": self.name}
        on_control(f"test -d {shlex.quote(folder)} && cat > {shlex.quote(folder + '/guest.json')}", given=json.dumps(binding))
        ca = self.remote("cat", "/etc/pve/pve-root-ca.pem")
        on_control(f"cat > {shlex.quote(folder + '/proxmox-ca.pem')}", given=ca)

    def pbs_change(self, method: str, endpoint: str, time: int) -> None:
        self.require_booking()
        self.remote(
            "pct",
            "exec",
            str(self.pbs),
            "--",
            "proxmox-backup-debug",
            "api",
            method,
            f"/admin/datastore/{self.datastore}/{endpoint}",
            "--ns",
            self.namespace,
            "--backup-type",
            "ct",
            "--backup-id",
            str(self.guest),
            "--backup-time",
            str(time),
            "--output-format",
            "json",
        )

    def verify_archives(self) -> None:
        if any(
            task.get("type") == "vzdump" and str(task.get("id") or self.guest) == str(self.guest) for task in self.active_tasks()
        ):
            return
        for row in map(Archive.model_validate, self.archives()):
            epoch = row.ctime
            if row.size <= 1:
                continue
            if row.verification and row.verification.state == "failed":
                raise RuntimeError("PBS reported a verification failure for this fixture archive.")
            if row.verification and row.verification.state == "ok":
                if epoch not in self.checked:
                    self.receipt.record(
                        "exact PBS archive verified",
                        {"vmid": self.guest, "volume": row.volid, "verification": "PBS verifier requested by the Journey command"},
                    )
                    self.checked.add(epoch)
            elif self.verifier_idle(epoch):
                self.pbs_change("create", "verify", epoch)
                self.started[epoch] = monotonic()

    def verifier_idle(self, epoch: int) -> bool:
        if epoch not in self.started:
            return True
        if monotonic() - self.started[epoch] < 45:
            return False
        tasks = json.loads(
            self.remote("pct", "exec", str(self.pbs), "--", "proxmox-backup-manager", "task", "list", "--output-format", "json")
        )
        name = f"{self.datastore}:ns/{self.namespace}/ct/{self.guest}/{epoch:08X}"
        return not any(task.get("worker_type") == "verify_snapshot" and task.get("worker_id") == name for task in tasks)

    def detach(self, marker: str) -> None:
        if not self.binding_prepared:
            return
        self.require_booking()
        install = shlex.quote(odoo_directory())
        on_control(
            f"cd {install} && if test -L tls/hosts/{marker}/current; then "
            f"./upgrade-offline --guard python3 host_access.py revoke {marker} "
            f'"$(basename "$(readlink tls/hosts/{marker}/current)")"; fi'
        )
        on_control(
            f"cd {install} && rm -rf -- tls/hosts/{marker} executor-tls/{marker} && "
            f"test ! -e tls/hosts/{marker} && test ! -e executor-tls/{marker}"
        )
        self.receipt.record("attachment certificate readback", {"attachment": marker, "directories": []})
        self.binding_prepared = False

    def remove(self) -> None:
        if not self.owns_guest:
            return
        deadline = monotonic() + 900
        while True:
            self.require_booking()
            self.wait_for_storage()
            if self.remove_unlocked_guest():
                return
            if monotonic() >= deadline:
                raise RuntimeError("PBS still holds the fixture snapshot lock. Retry cleanup of the guest and remaining backups.")
            sleep(5)

    def wait_for_storage(self) -> None:
        deadline = monotonic() + 120
        while any(task.get("type") in HEAVY_TASKS for task in self.active_tasks()):
            if monotonic() >= deadline:
                raise RuntimeError("Storage work is still active. The guest and its archive were kept.")
            sleep(3)

    def remove_unlocked_guest(self) -> bool:
        self.require_booking()
        matches = [row for row in self.inventory() if row["vmid"] == self.guest]
        if not matches and not self.archives():
            self.owns_guest = False
            self.receipt.record("guest and backup readback", {"guest": self.guest, "left": []})
            return True
        if len(matches) != 1 or (
            matches[0].get("name") != self.name or matches[0].get("pool") != self.pool or matches[0].get("template")
        ):
            raise RuntimeError("The resource no longer identifies as this run's tagged throwaway guest.")
        if TAG not in (matches[0].get("tags") or "").split(";"):
            self.remote("pct", "set", str(self.guest), "--tags", TAG)
        for row in self.archives():
            try:
                self.pbs_change("delete", "snapshots", int(row["ctime"]))
            except RuntimeError as error:
                if "unable to acquire snapshot lock" not in str(error):
                    raise
                return False
        if matches[0]["status"] == "running":
            self.remote("pct", "shutdown", str(self.guest), "--timeout", "30", "--forceStop", "1")
        self.remote("pct", "destroy", str(self.guest))
        if any(row["vmid"] == self.guest for row in self.inventory()) or self.archives():
            raise RuntimeError("The temporary guest, snapshots or PBS archives remain.")
        self.receipt.record("guest and backup readback", {"guest": self.guest, "left": []})
        self.owns_guest = False
        self.checked.clear()
        self.started.clear()
        return True
