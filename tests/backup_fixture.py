import os
import re
import shlex
import socket
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from launchplane.docker_answers import DATA_SET_LABEL, LANE_LABEL, PRODUCT_LABEL
from launchplane.storage import DATA

DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
ALLOCATION = "/etc/launchplane-bed-allocation"
BED_ADDRESSES = "LAUNCHPLANE_TEST_BED_ADDRESSES"
BED_ALLOCATION = "LAUNCHPLANE_BED_ALLOCATION"
BED_BEARER_FILE = "LAUNCHPLANE_TEST_BEARER_FILE"
MANAGED_BED = "LAUNCHPLANE_MANAGED_BED_TESTS"


def on_bed(shell: Sequence[str], command: str, *, given: str | None = None) -> str:
    return subprocess.check_output([*shell, command], input=given, text=True).strip()  # noqa: S603


def resolve_bed_address(name: str) -> str:
    try:
        return socket.gethostbyname(name)
    except socket.gaierror as error:
        raise ValueError(f"Could not resolve {name} while verifying the bed.") from error


def people_site() -> str:
    return os.environ.get("LAUNCHPLANE_TEST_WEBSITE") or "people-watch-site"


def has_previous_fixtures(scratch: list[str], website: str) -> bool:
    label = shlex.quote(f"label={DATA_SET_LABEL}")
    root = shlex.quote(str(DATA))
    data = on_bed(
        scratch,
        f"set -e; docker ps -aq --filter {label}; docker network ls -q --filter {label}; "
        f"docker volume ls -q --filter {label}; "
        f"if test -d {root}; then find {root} -mindepth 1 -maxdepth 1 -print -quit; fi",
    )
    if data:
        return True
    template = '{{.Label "' + PRODUCT_LABEL + '"}} {{.Label "' + LANE_LABEL + '"}}'
    lanes = on_bed(scratch, shlex.join(["docker", "ps", "-a", "--filter", f"label={PRODUCT_LABEL}", "--format", template]))
    return any(lane != f"{website} website" for lane in lanes.splitlines())


def require_clean_bed(control: list[str], scratches: list[list[str]], website: str) -> None:
    hold = shlex.quote(f"{DEPLOY}/holds/publisher/url")
    if on_bed(control, f"if test -e {hold} || test -L {hold}; then echo present; fi"):
        raise RuntimeError(
            "This bed has a recorded-publisher hold. Stop the recorded publisher on the assigned bed or use a fresh pair."
        )
    for scratch in scratches:
        if has_previous_fixtures(scratch, website):
            raise RuntimeError("This scratch still has fixtures from another run. Use a fresh throwaway pair.")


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
            env.get(BED_ALLOCATION, ""),
        )

    @property
    def number(self) -> int:
        found = re.fullmatch(r"lp-tb(3[0-9][02468])\.shiny", urlsplit(self.url).hostname or "")
        if not found:
            raise ValueError(f"Not an allocated throwaway bed: {self.url}")
        return int(found[1])

    @property
    def root(self) -> str:
        return str(DATA)

    def environment(self) -> dict[str, str]:
        return {
            "LAUNCHPLANE_URL": self.url,
            "LAUNCHPLANE_CONTROL_SHELL": self.control,
            "LAUNCHPLANE_SCRATCH_SHELL": self.scratch,
            "LAUNCHPLANE_SCRATCH_ADDRESS": self.address,
            "LAUNCHPLANE_STORAGE_DATASET": self.root,
            BED_ALLOCATION: self.label,
        }

    def verify(self) -> dict[str, str]:
        number = self.number
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", self.label):
            raise ValueError(f"Missing or invalid allocation label for bed {number}. Use a fresh allocated bed row.")
        host = f"lp-tb{number}"
        if self.url != f"http://{host}.shiny:8701" or self.address != f"{host}-host.shiny":
            raise ValueError(f"Addresses do not match bed {number}.")
        guests = (("control", self.control, host), ("scratch", self.scratch, f"{host}-host"))
        for role, helper, _ in guests:
            if Path(helper).name != f"lp-{role}-tb{number}" or len(shlex.split(helper)) != 1:
                raise ValueError(f"Use the allocated {role} helper for bed {number}.")
        addresses: dict[str, str] = {}
        for role, helper, hostname in guests:
            label = on_bed([helper], f"if test -f {ALLOCATION}; then cat {ALLOCATION}; fi")
            if label != self.label:
                raise ValueError(f"{role} {helper} has a missing or different allocation label for bed {number}.")
            command = "hostname -s; hostname -I"
            if role == "control":
                command = f"if grep -q '^LAUNCHPLANE_PRODUCTION_REVISION=' {DEPLOY}/.env 2>/dev/null; then exit 1; fi; " + command
            proof = on_bed([helper], command).splitlines()
            if len(proof) < 2 or proof[0] != hostname:
                raise ValueError(f"{role} {helper} did not prove bed {number}.")
            name = f"{hostname}.shiny"
            address = resolve_bed_address(name)
            if address not in proof[1].split():
                raise ValueError(f"{role} {helper} did not prove bed {number}.")
            addresses[name] = address
        return addresses

    def recover_pending_upgrade(self) -> None:
        deploy = shlex.quote(DEPLOY)
        on_bed(
            [self.control],
            f"if test -f {deploy}/offline-backups/pending; then "
            f"cd {deploy} && LAUNCHPLANE_UPGRADE_LOCK_WAIT=60 ./upgrade-offline --restore; fi",
        )
