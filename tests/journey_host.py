import json
import os
import re
import shlex
import shutil
import socket
import subprocess
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any, cast
from urllib.parse import urlsplit

from launchplane.guest_backup import HEAVY_TASKS, Archive
from tests.backup_fixture import DEPLOY, Bed, on_bed
from tests.bed import CONTROL_SHELL, LAUNCHPLANE_URL, SCRATCH_SHELL, odoo_directory, odoo_exec, on_control
from tests.bed_booking import book_beds
from tests.bed_host import Pair
from tests.journey_api import Receipt

RANGE = range(300, 400)
TAG = "lp-throwaway"
TEMPLATE_TAG = "lp-template"
EXECUTOR = "executor"
EXPIRED = 1
EXECUTOR_BACKSTOP_SECONDS = 6 * 60 * 60


class BedHost:
    def __init__(self, settings: dict[str, Any], receipt: Receipt, *, control: Bed | None = None) -> None:
        self.settings = settings
        self.receipt = receipt
        self.host = str(settings["ssh"])
        self.origin = str(settings["origin"])
        self.node = str(settings["node"])
        self.cc = control.number if control is not None else int(settings["control"])
        self.scratch = self.cc + 1
        self.guest = self.cc if control is not None else int(settings["guest"])
        self.attachment = f"lp-journey-guest-{self.guest}"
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
        self.name = f"lp-tb{self.cc}" if control is not None else ""
        self.binding_prepared = False
        self.executor_active = False
        self.executor_expiry = EXPIRED
        self.lock: subprocess.Popen[str] | None = None
        if (
            self.cc % 2
            or self.ssh is None
            or not {self.cc, self.scratch, self.guest} <= set(RANGE)
            or (control is None and self.guest in (self.cc, self.scratch))
            or self.pbs in {self.cc, self.scratch, self.guest, 104, 117}
            or self.template in {104, 117}
            or urlsplit(self.origin).scheme != "https"
            or not all(
                re.fullmatch(r"[a-zA-Z0-9._-]+", item) and not item.startswith("-")
                for item in (self.host, self.node, self.pool, self.storage, self.datastore, self.namespace)
            )
        ):
            raise ValueError("Supply the booking and the existing scoped PVE/PBS configuration.")
        if control is None and (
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
            reason = "The nightly bed lock is no longer held."
            raise RuntimeError(reason)
        if self.guest == self.cc and self.lock.stdin is not None:
            self.lock.stdin.write("ping\n")
            self.lock.stdin.flush()

    @staticmethod
    def confirm_wrappers() -> None:
        Bed.from_env(dict(os.environ)).verify(control_deploy=odoo_directory())

    def check_storage(self) -> dict[int, dict[str, Any]]:
        if self.remote("hostname", "-s").strip() != self.node:
            raise RuntimeError("The assigned Proxmox machine did not identify itself.")
        guests = {int(row["vmid"]): row for row in self.inventory() if row.get("node") == self.node}
        store = json.loads(self.remote("pvesh", "get", f"/storage/{self.storage}", "--output-format", "json"))
        if (store.get("type"), store.get("datastore"), store.get("namespace")) != ("pbs", self.datastore, self.namespace):
            raise RuntimeError("The configured backup storage does not name the assigned throwaway PBS namespace.")
        pbs = guests.get(self.pbs, {})
        if pbs.get("name") != self.settings["pbs_name"] or pbs.get("status") != "running":
            reason = "The assigned PBS container is absent or has a different identity."
            raise RuntimeError(reason)
        if any(task.get("type") in HEAVY_TASKS for task in self.active_tasks()):
            reason = "Proxmox is running a storage job. The bed was not changed."
            raise RuntimeError(reason)
        return guests

    def preflight(self) -> None:
        guests = self.check_storage()
        if self.guest in guests or self.archives():
            raise RuntimeError("The temporary guest or its scoped archives already exist.")
        for vmid in (self.cc, self.scratch):
            row = guests.get(vmid, {})
            if TAG not in (row.get("tags") or "").split(";") or row.get("pool") != self.pool or row.get("status") != "running":
                raise RuntimeError("The booked control and scratch must be running tagged beds in the scoped pool.")
        template = guests.get(self.template, {})
        if not template.get("template") or TEMPLATE_TAG not in (template.get("tags") or "").split(";"):
            raise RuntimeError("The assigned scratch template did not identify itself.")
        self.confirm_wrappers()
        install = shlex.quote(odoo_directory())
        host = self.attachment
        on_control(
            f"cd {install} && test ! -e private/guest-access/{host} && test ! -L private/guest-access/{host}"
            f" && test ! -e tls/hosts/{host} && test ! -e executor-tls/{host} || "
            f"{{ echo 'Clear the retired attachment for {host} before making the fixture.' >&2; exit 1; }}"
        )

    @contextmanager
    def booking(self) -> Generator[None]:
        try:
            with book_beds(str(self.ssh), self.host) as lock:
                self.lock = lock
                self.receipt.record("bed lock held", {"control": self.cc, "scratch": self.scratch})
                try:
                    self.preflight()
                    yield
                finally:
                    self.revoke_executor()
        finally:
            if self.lock is not None:
                self.lock = None
                self.receipt.record("bed lock released", {"control": self.cc, "scratch": self.scratch})

    @contextmanager
    def control_backup(
        self, bed: Bed, booking: subprocess.Popen[str], image: str, *, prepare: Callable[[], object] | None = None
    ) -> Generator[None]:
        if self.lock is not None or (bed.number, self.guest) != (self.cc, self.cc):
            reason = "Use the allocator's booking of this disposable control and scratch pair."
            raise RuntimeError(reason)
        root = Path(DEPLOY) / "executor-tls"
        directory = root / "control"
        token = root / "proxmox.token"
        with ExitStack() as cleanup:
            self.lock = booking
            cleanup.callback(setattr, self, "lock", None)
            self.require_booking()
            bed.verify()
            self.check_control_pool(bed)
            if prepare is not None:
                prepare()
                self.check_control_pool(bed)
            owner = self.control_backup_owner(bed, image)
            on_bed(
                [bed.control],
                f"set -eu; umask 077; test ! -L {root}; mkdir -p {root}; "
                f"test ! -e {token} && test ! -L {token} && mkdir {directory}",
            )
            cleanup.callback(self.remove_control_binding, bed, directory, token)
            cleanup.callback(self.remove_control_from_pool, bed)
            self.remote("pvesh", "set", f"/pools/{self.pool}", "--vms", str(self.cc))
            denied = self.verify_executor_guests()
            self.write_control_input(bed, directory / "guest.json", self.binding_json())
            self.write_control_input(bed, directory / "proxmox-ca.pem", self.remote("cat", "/etc/pve/pve-root-ca.pem"))
            cleanup.callback(self.remove_control_archives, bed)
            cleanup.callback(self.expire_executor)
            self.write_control_input(bed, token, self.rotate_executor())
            files = (directory, directory / "guest.json", directory / "proxmox-ca.pem", token)
            on_bed([bed.control], shlex.join(["chown", owner, *(str(path) for path in files)]))
            self.verify_control_backup_access(bed, image, token, directory, denied)
            self.receipt.record("scoped control executor verified", {"guest": self.cc, "denied": list(denied)})
            yield
        self.executor_active = False

    def check_control_pool(self, bed: Bed) -> None:
        self.require_booking()
        self.check_booked_pair(bed)
        self.check_storage()
        if self.pool_guests() or self.archives():
            reason = "The disposable backup pool and this control guest's archive list must be empty."
            raise RuntimeError(reason)
        self.require_retired_executor()

    def check_booked_pair(self, bed: Bed) -> None:
        pair = Pair(bed.number, bed.label)
        for vmid in (pair.control, pair.scratch):
            path = f"/nodes/{self.node}/lxc/{vmid}/config"
            config = json.loads(self.remote("pvesh", "get", path, "--output-format", "json"))
            pair.check_owned(vmid, config)
            if TAG not in (config.get("tags") or "").split(";"):
                reason = "The booked control and scratch must both be tagged throwaway guests."
                raise RuntimeError(reason)

    def pool_guests(self) -> set[int]:
        pool = json.loads(self.remote("pvesh", "get", f"/pools/{self.pool}", "--output-format", "json"))["members"]
        if any("vmid" not in row and row.get("storage") != self.storage for row in pool):
            reason = "The disposable executor pool includes unexpected storage."
            raise RuntimeError(reason)
        return {row["vmid"] for row in pool if "vmid" in row}

    def remove_control_from_pool(self, bed: Bed) -> None:
        self.require_booking()
        current = self.pool_guests()
        if not current:
            return
        self.check_booked_pair(bed)
        if current != {self.cc}:
            reason = "The pool changed during the fixture. It was left for the storage operator."
            raise RuntimeError(reason)
        self.remote("pvesh", "set", f"/pools/{self.pool}", "--vms", str(self.cc), "--delete", "1")
        if self.pool_guests():
            reason = "The disposable control guest is still in the backup pool."
            raise RuntimeError(reason)
        self.receipt.record("control guest removed from backup pool", {"pool_guests": []})

    def remove_control_archives(self, bed: Bed) -> None:
        self.require_booking()
        self.check_booked_pair(bed)
        self.wait_to_retire(self.remove_archives)
        if self.archives():
            reason = "The disposable control guest's PBS archives were not retired."
            raise RuntimeError(reason)
        self.receipt.record("control backup archive readback", {"guest": self.cc, "archives": []})

    @staticmethod
    def write_control_input(bed: Bed, path: Path, value: str) -> None:
        on_bed([bed.control], f"umask 077; set -C; cat > {shlex.quote(str(path))}", given=value)

    def remove_control_binding(self, bed: Bed, directory: Path, token: Path) -> None:
        on_bed(
            [bed.control],
            f"set -e; test ! -L {directory}; rm -f {token} {directory}/guest.json {directory}/proxmox-ca.pem; "
            f"rmdir {directory}; test ! -e {token} && test ! -L {token} && test ! -e {directory}",
        )
        self.receipt.record("control backup binding removed", {"file_removed": True})

    @staticmethod
    def control_backup_owner(bed: Bed, image: str) -> str:
        command = shlex.join(
            [
                "docker",
                "run",
                "--rm",
                "--pull",
                "never",
                "--entrypoint",
                "/bin/sh",
                image,
                "-ec",
                'printf "%s:%s" "$(id -u)" "$(id -g)"',
            ]
        )
        owner = on_bed([bed.control], command)
        if not re.fullmatch(r"[0-9]+:[0-9]+", owner):
            reason = "The installed backup image did not report its user and group."
            raise RuntimeError(reason)
        return owner

    def verify_control_backup_access(self, bed: Bed, image: str, token: Path, directory: Path, denied: tuple[int, ...]) -> None:
        mounted_token, mounted_binding = "/release-backup/proxmox.token", "/release-backup/control"
        argv = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--pull",
            "never",
            "--mount",
            f"type=bind,source={token},target={mounted_token},readonly",
            "--mount",
            f"type=bind,source={directory},target={mounted_binding},readonly",
            "--entrypoint",
            "/venv/bin/python",
            image,
            "-",
        ]
        source = self.executor_probe(denied, mounted_token, f"{mounted_binding}/proxmox-ca.pem")
        on_bed([bed.control], shlex.join(argv), given=source)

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
            ["./scripts/prepare-bed-host", CONTROL_SHELL[0], str(scratch), self.attachment, address, "2"],
            check=True,
            timeout=180,
        )
        self.stage_binding()
        self.activate_executor()
        on_control(
            f"cd {shlex.quote(odoo_directory())} && ./upgrade-offline --guard python3 host_access.py attach {self.attachment}"
        )
        self.receipt.record("throwaway production attachment", {"vmid": self.guest, "hostname": self.name, "host": self.attachment})

    def executor_account(self) -> str:
        return f"{self.pool}@pve"

    def executor_metadata(self) -> dict[str, Any]:
        rows = json.loads(self.remote("pveum", "user", "token", "list", self.executor_account(), "--output-format", "json"))
        matches = [row for row in rows if row.get("tokenid") == EXECUTOR]
        if len(matches) != 1:
            raise RuntimeError("The throwaway pool must already have one executor token.")
        return matches[0]

    def verify_executor_scope(self) -> tuple[int, ...]:
        self.require_retired_executor()
        return self.verify_executor_guests()

    def require_retired_executor(self) -> None:
        self.require_booking()
        token = f"{self.executor_account()}!{EXECUTOR}"
        acls = json.loads(self.remote("pveum", "acl", "list", "--output-format", "json"))
        if {row["path"] for row in acls if row["ugid"] == token} != {f"/pool/{self.pool}"}:
            raise RuntimeError("The executor's only existing grant must be on the throwaway pool.")
        metadata = self.executor_metadata()
        expiry = metadata.get("expire")
        if metadata.get("privsep") != 1 or type(expiry) is not int or not 0 < expiry <= int(time()):
            raise RuntimeError("The privilege-separated throwaway executor must read back retired before rotation.")

    def verify_executor_guests(self) -> tuple[int, ...]:
        nodes = {row["vmid"]: row for row in self.inventory() if row.get("node") == self.node}
        owned = {self.cc, self.scratch, self.guest}
        eligible = {self.cc} if self.guest == self.cc else owned
        tagged = {vmid for vmid in owned if TAG in nodes.get(vmid, {}).get("tags", "").split(";")}
        if self.pool_guests() != eligible or tagged != owned or nodes[self.guest].get("name") != self.name:
            raise RuntimeError("Only this run's tagged guests may be in the executor's pool.")
        configured = self.settings.get("executor_denied_guests")
        denied = cast(list[object], configured) if isinstance(configured, list) else []
        if (
            len(denied) < 2
            or any(type(vmid) is not int or vmid in RANGE or vmid not in nodes for vmid in denied)
            or len(set(denied)) != len(denied)
        ):
            raise RuntimeError("Name the existing out-of-pool negative-control guests in the private bed settings.")
        denied_guests = tuple(cast(list[int], denied))
        return (*denied_guests, self.scratch) if self.guest == self.cc else denied_guests

    def activate_executor(self) -> None:
        denied = self.verify_executor_scope()
        uid, gid = (int(odoo_exec("worker", "id", flag)) for flag in ("-u", "-g"))
        root = Path(odoo_directory()) / "private/guest-access" / self.attachment
        token = self.rotate_executor(lambda: on_control(f"mkdir -m 0700 -- {shlex.quote(str(root))}"))
        file = shlex.quote(str(root / "proxmox.token"))
        on_control(
            f"umask 077 && cat > {file} && chown {uid}:{gid} {file} && chown {uid}:{gid} {shlex.quote(str(root))}",
            given=token,
        )
        self.verify_executor_access(denied)

    def rotate_executor(self, prepare: Callable[[], object] | None = None) -> str:
        self.executor_expiry = int(time()) + EXECUTOR_BACKSTOP_SECONDS
        self.executor_active = True
        if prepare is not None:
            prepare()
        reply = self.remote(
            "pveum",
            "user",
            "token",
            "modify",
            self.executor_account(),
            EXECUTOR,
            "--regenerate",
            "1",
            "--expire",
            str(self.executor_expiry),
            "--output-format",
            "json",
        )
        secret = json.loads(reply).get("value")
        if not isinstance(secret, str) or not secret or any(char.isspace() for char in secret):
            raise RuntimeError("The native rotation did not return the replacement secret.")
        return f"{self.executor_account()}!{EXECUTOR}={secret}\n"

    def verify_executor_access(self, denied: tuple[int, ...]) -> None:
        token_file = f"/run/launchplane/guest-access/{self.attachment}/proxmox.token"
        ca_file = f"/run/launchplane/tls/hosts/{self.attachment}/proxmox-ca.pem"
        odoo_exec("worker", "/venv/bin/python", "-", given=self.executor_probe(denied, token_file, ca_file))
        self.receipt.record("scoped token verified", {"bed": 200, "outside_pool": [403] * len(denied)})

    def executor_probe(self, denied: tuple[int, ...], token: str, ca: str) -> str:
        return f"""
from pathlib import Path
from requests import Session

token = Path({token!r}).read_text().strip()
with Session() as checks:
    checks.trust_env = False
    checks.verify = {ca!r}
    checks.headers["Authorization"] = "PVEAPIToken=" + token
    for vmid, expected in {[(self.guest, 200), *((guest, 403) for guest in denied)]!r}:
        address = {self.origin.rstrip("/")!r} + f"/api2/json/nodes/{self.node}/lxc/{{vmid}}/config"
        with checks.get(address, timeout=15, allow_redirects=False, stream=True) as response:
            status = response.status_code
        if status != expected:
            raise SystemExit(f"Expected executor scope HTTP {{expected}}, received HTTP {{status}}.")
"""

    def revoke_executor(self) -> None:
        if not self.executor_active:
            return
        if self.lock is not None and self.lock.poll() is None:
            self.retire_executor()
        else:
            with book_beds(str(self.ssh), self.host):
                self.retire_executor()

    def retire_executor(self) -> None:
        root = shlex.quote(str(Path(odoo_directory()) / "private/guest-access" / self.attachment))
        try:
            self.expire_executor()
        finally:
            on_control(
                f"test ! -L {root} && rm -f -- {root}/proxmox.token && "
                f"if test -d {root}; then rmdir -- {root}; fi && test ! -e {root}"
            )
        self.executor_active = False
        self.receipt.record("bed executor token retired", {"expired": True, "file_removed": True})

    def expire_executor(self) -> None:
        if not self.executor_active:
            return
        expiry = self.executor_metadata().get("expire")
        if expiry == self.executor_expiry:
            self.remote(
                "pveum",
                "user",
                "token",
                "modify",
                self.executor_account(),
                EXECUTOR,
                "--expire",
                str(EXPIRED),
                "--output-format",
                "json",
            )
            expiry = self.executor_metadata().get("expire")
        if expiry != EXPIRED:
            reason = "The disposable executor did not read back retired. A different activation was kept."
            raise RuntimeError(reason)
        self.receipt.record("bed executor expiry verified", {"expired": True})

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

    def binding_json(self) -> str:
        return json.dumps(
            {"origin": self.origin, "node": self.node, "storage": self.storage, "vmid": self.guest, "hostname": self.name}
        )

    def stage_binding(self) -> None:
        folder = f"{odoo_directory()}/tls/hosts/{self.attachment}"
        on_control(f"test -d {shlex.quote(folder)} && cat > {shlex.quote(folder + '/guest.json')}", given=self.binding_json())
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

    def detach(self) -> None:
        if not self.binding_prepared:
            return
        self.require_booking()
        install = shlex.quote(odoo_directory())
        on_control(
            f"cd {install} && if test -L tls/hosts/{self.attachment}/current; then "
            f"./upgrade-offline --guard python3 host_access.py revoke {self.attachment} "
            f'"$(basename "$(readlink tls/hosts/{self.attachment}/current)")"; fi'
        )
        on_control(
            f"cd {install} && rm -rf -- tls/hosts/{self.attachment} executor-tls/{self.attachment} && "
            f"test ! -e tls/hosts/{self.attachment} && test ! -e executor-tls/{self.attachment}"
        )
        self.receipt.record("attachment certificate readback", {"attachment": self.attachment, "directories": []})
        self.binding_prepared = False

    def remove(self) -> None:
        try:
            self.revoke_executor()
        finally:
            self.remove_guest()

    def remove_guest(self) -> None:
        if self.owns_guest:
            self.wait_to_retire(self.remove_unlocked_guest)

    def wait_to_retire(self, retire: Callable[[], bool]) -> None:
        deadline = monotonic() + 900
        while True:
            self.require_booking()
            storage_busy = any(task.get("type") in HEAVY_TASKS for task in self.active_tasks())
            if not storage_busy and retire():
                return
            if monotonic() >= deadline:
                reason = "Storage still holds the fixture. Retry cleanup of this guest and its remaining backups."
                raise RuntimeError(reason)
            sleep(5)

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
        if not self.remove_archives():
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

    def remove_archives(self) -> bool:
        for row in self.archives():
            try:
                self.pbs_change("delete", "snapshots", int(row["ctime"]))
            except RuntimeError as error:
                if "unable to acquire snapshot lock" not in str(error):
                    raise
                return False
        return True
