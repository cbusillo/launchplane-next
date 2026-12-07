import re
import shlex
import shutil
import socket
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import gettempdir
from urllib.parse import urlsplit

import requests

DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
LEASE = "/var/lib/launchplane-backup-fixture"
ALLOCATION = "/etc/launchplane-bed-allocation"
PORT = 2397
MISSING_PAIR = (
    "Two-host backup fixture unavailable. Assign a second delegated-ZFS bed with --backup-peer to run tests/test_bed_backup.py."
)


def on_bed(shell: Sequence[str], command: str, *, given: str | None = None) -> str:
    return subprocess.check_output([*shell, command], input=given, text=True).strip()  # noqa: S603


@dataclass(frozen=True)
class Bed:
    url: str
    control: str
    scratch: str
    address: str
    label: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Bed:
        return cls(
            env["LAUNCHPLANE_URL"],
            env["LAUNCHPLANE_CONTROL_SHELL"],
            env["LAUNCHPLANE_SCRATCH_SHELL"],
            env["LAUNCHPLANE_SCRATCH_ADDRESS"],
            env.get("LAUNCHPLANE_BED_ALLOCATION", ""),
        )

    @property
    def number(self) -> int:
        found = re.fullmatch(r"lp-tb(3[0-9][02468])\.shiny", urlsplit(self.url).hostname or "")
        if not found:
            raise ValueError(f"Not an allocated throwaway bed: {self.url}")
        return int(found[1])

    @property
    def root(self) -> str:
        return f"guests/lp-beds/tb{self.number + 1}"

    @property
    def endpoint(self) -> str:
        return f"tcp://{self.address}:{PORT}"

    def environment(self) -> dict[str, str]:
        return {
            "LAUNCHPLANE_URL": self.url,
            "LAUNCHPLANE_CONTROL_SHELL": self.control,
            "LAUNCHPLANE_SCRATCH_SHELL": self.scratch,
            "LAUNCHPLANE_SCRATCH_ADDRESS": self.address,
            "LAUNCHPLANE_STORAGE_DATASET": self.root,
            "LAUNCHPLANE_BED_ALLOCATION": self.label,
        }

    def verify(self, *, control_zfs: bool = True) -> None:
        number = self.number
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", self.label):
            raise ValueError(f"Missing or invalid allocation label for bed {number}. Use a fresh allocated bed row.")
        host = f"lp-tb{number}"
        if self.url != f"http://{host}.shiny:8701" or self.address != f"{host}-host.shiny":
            raise ValueError(f"Addresses do not match bed {number}.")
        for role, helper, hostname, dataset in (
            ("control", self.control, host, f"guests/lp-beds/tb{number}" if control_zfs else ""),
            ("scratch", self.scratch, f"{host}-host", self.root),
        ):
            if Path(helper).name != f"lp-{role}-tb{number}" or len(shlex.split(helper)) != 1:
                raise ValueError(f"Use the allocated {role} helper for bed {number}.")
            label = on_bed([helper], f"if test -f {ALLOCATION}; then cat {ALLOCATION}; fi")
            if label != self.label:
                raise ValueError(f"{role} {helper} has a missing or different allocation label for bed {number}.")
            command = "hostname -s; hostname -I; zfs list -H -o name -t filesystem 2>/dev/null || true"
            if role == "control":
                command = f"if grep -q '^LAUNCHPLANE_PRODUCTION_REVISION=' {DEPLOY}/.env 2>/dev/null; then exit 1; fi; " + command
            proof = on_bed([helper], command).splitlines()
            if (
                len(proof) < 2
                or proof[0] != hostname
                or socket.gethostbyname(f"{hostname}.shiny") not in proof[1].split()
                or (dataset and dataset not in proof[2:])
            ):
                raise ValueError(f"{role} {helper} did not prove bed {number} and its delegated root {dataset}.")


def verify_pair(primary: Bed, peer: Bed) -> None:
    if primary.number == peer.number:
        raise ValueError("Assign two distinct throwaway beds.")
    if primary.label != peer.label:
        raise ValueError("The two bed rows have different allocation labels. Use beds from the same allocation.")
    for bed in (primary, peer):
        bed.verify()


def leaf(name: str, *, server: bool = False) -> str:
    purpose = "serverAuth" if server else "clientAuth"
    san = f" -addext {shlex.quote(f'subjectAltName=DNS:{name}')}" if server else ""
    return (
        "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1 "
        f"-subj {shlex.quote('/CN=' + name)} -keyout key.pem -out cert.pem "
        "-addext basicConstraints=critical,CA:FALSE -addext keyUsage=critical,digitalSignature "
        f"-addext extendedKeyUsage={purpose}{san}"
    )


def listener_config(bed: Bed) -> str:
    address = socket.gethostbyname(bed.address)
    return f"""global
    user haproxy
    group docker
    ssl-load-extra-files key
defaults
    mode http
    timeout connect 5s
    timeout client 30m
    timeout server 30m
listen backup-fixture
    bind {address}:{PORT} ssl crt {LEASE}/cert.pem ca-file {LEASE}/clients.pem verify required ssl-min-ver TLSv1.2 no-tls-tickets
    server docker /run/docker.sock
"""


@dataclass(frozen=True)
class BackupPair:
    primary: Bed
    peer: Bed
    directory: Path
    discard: bool
    acquired: set[str] = field(default_factory=set[str], init=False, compare=False)
    configured: set[str] = field(default_factory=set[str], init=False, compare=False)

    @property
    def beds(self) -> tuple[Bed, Bed]:
        return self.primary, self.peer

    @property
    def owner(self) -> str:
        return self.directory.name

    def __post_init__(self) -> None:
        if self.directory.resolve().parent != Path(gettempdir()).resolve() or not re.fullmatch(
            r"launchplane-backup-[a-z0-9_]+", self.owner
        ):
            raise ValueError("Not a backup fixture's temporary directory.")

    def acquire(self) -> None:
        for bed in sorted(self.beds, key=lambda item: item.number):
            for helper in (bed.control, bed.scratch):
                on_bed([helper], f"umask 077; mkdir {LEASE} && printf '%s' {shlex.quote(self.owner)} > {LEASE}/owner")
                self.acquired.add(helper)
            on_bed(
                [bed.control],
                f"if test -d {DEPLOY}; then cd {DEPLOY}; "
                "test ! -e tls/production && test ! -L tls/production && test ! -e executor-tls/production && "
                "test ! -L executor-tls/production && "
                "! grep -Eq '^(LAUNCHPLANE_BACKUP_SOURCE(_DATASET)?=.+|LAUNCHPLANE_PRODUCTION_REVISION=)' .env; fi",
            )

    def certificates(self) -> None:
        subprocess.run(  # noqa: S603
            ["sh", "-ec", f"umask 077; {leaf(self.owner)}"],  # noqa: S607
            cwd=self.directory,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for bed in self.beds:
            for helper, command in (
                (bed.control, leaf(f"{self.owner}-tb{bed.number}")),
                (bed.scratch, leaf(bed.address, server=True)),
            ):
                on_bed([helper], f"cd {LEASE} && umask 077 && {command}")
            on_bed([bed.scratch], f"mv {LEASE}/key.pem {LEASE}/cert.pem.key")
            (self.directory / f"{bed.number}.pem").write_text(on_bed([bed.scratch], f"cat {LEASE}/cert.pem") + "\n")
        for bed, other in (self.beds, self.beds[::-1]):
            self.start_listener(bed, other)

    def start_listener(self, bed: Bed, other: Bed) -> None:
        runner = (self.directory / "cert.pem").read_text()
        client = on_bed([other.control], f"cat {LEASE}/cert.pem")
        on_bed([bed.scratch], f"cat > {LEASE}/clients.pem", given=runner + "\n" + client + "\n")
        on_bed([bed.scratch], f"cat > {LEASE}/haproxy.cfg", given=listener_config(bed))
        on_bed(
            [bed.scratch],
            f"haproxy -c -f {LEASE}/haproxy.cfg && systemd-run --unit={self.owner} "
            f"--property=RuntimeMaxSec=86400 /usr/sbin/haproxy -db -f {LEASE}/haproxy.cfg",
        )

    def configure(self, bed: Bed, other: Bed, worker: str) -> None:
        on_bed([bed.control], f"cat > {LEASE}/ca.pem", given=(self.directory / f"{other.number}.pem").read_text())
        command = f"""set -eu
cd {DEPLOY}
test ! -e executor-tls/production
uid_gid=$(docker exec {shlex.quote(worker)} sh -ec 'printf "%s:%s" "$(id -u)" "$(id -g)"')
cp .env {LEASE}/previous
install -d -m 0700 -o "${{uid_gid%:*}}" -g "${{uid_gid#*:}}" executor-tls/production
install -m 0400 -o "${{uid_gid%:*}}" -g "${{uid_gid#*:}}" {LEASE}/{{ca,cert,key}}.pem executor-tls/production/
sed -i -E '/^LAUNCHPLANE_BACKUP_SOURCE(_DATASET)?=/d' .env
printf '\\nLAUNCHPLANE_BACKUP_SOURCE=%s\\nLAUNCHPLANE_BACKUP_SOURCE_DATASET=%s\\n' {other.endpoint} {other.root} >> .env
"""
        on_bed([bed.control], f"cd {DEPLOY} && ./upgrade-offline --guard bash -se", given=command)
        self.configured.add(bed.control)

    def verify_listener(self, bed: Bed) -> None:
        address = f"https://{bed.address}:{PORT}/_ping"
        ca = str(self.directory / f"{bed.number}.pem")
        cert = tuple(str(self.directory / name) for name in ("cert.pem", "key.pem"))
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(address, verify=ca, cert=(cert[0], cert[1]), timeout=15)
            response.raise_for_status()
            if response.text != "OK":
                raise RuntimeError(f"Not a Docker listener on bed {bed.number}.")
        with requests.Session() as session:
            session.trust_env = False
            try:
                session.get(address, verify=ca, timeout=5)
            except requests.exceptions.SSLError:
                return
        raise RuntimeError(f"Bed {bed.number} listener accepted a client without a certificate.")

    def clean_guest(self, bed: Bed, helper: str, restore: Callable[[Bed], object], *, require_previous: bool) -> None:
        owned = f'test "$(cat {LEASE}/owner 2>/dev/null)" = {shlex.quote(self.owner)}'
        state = on_bed([helper], f"if {owned}; then echo owned; elif test ! -e {LEASE} && test ! -L {LEASE}; then echo cleaned; fi")
        if state == "cleaned":
            return
        if state != "owned":
            raise RuntimeError(f"Missing or different backup fixture ownership record at {LEASE}/owner.")
        if helper == bed.scratch:
            on_bed(
                [helper], f"systemctl stop {self.owner}.service 2>/dev/null || ! systemctl is-active --quiet {self.owner}.service"
            )
        else:
            saved = on_bed([helper], f"test ! -f {LEASE}/previous || echo configured")
            if require_previous and not saved:
                raise RuntimeError(f"Missing saved backup fixture settings at {LEASE}/previous.")
            if saved:
                if not self.discard:
                    on_bed([helper], f"cd {DEPLOY} && ./upgrade-offline --guard cp {LEASE}/previous .env")
                on_bed([helper], f"cd {DEPLOY} && ./upgrade-offline --guard rm -rf executor-tls/production")
                if not self.discard:
                    restore(bed)
        on_bed([helper], f"rm -rf {LEASE}")

    def clean(self, restore: Callable[[Bed], object], *, partial: bool = False) -> None:
        failures: list[str] = []
        for bed in self.beds:
            for helper in (bed.scratch, bed.control):
                if partial and helper not in self.acquired:
                    continue
                try:
                    self.clean_guest(bed, helper, restore, require_previous=not partial or helper in self.configured)
                except (OSError, subprocess.CalledProcessError, RuntimeError) as error:
                    failures.append(f"{helper}: {error}")
        if self.directory.exists():
            shutil.rmtree(self.directory)
        if failures:
            raise RuntimeError("Backup fixture cleanup failed: " + "; ".join(failures))
