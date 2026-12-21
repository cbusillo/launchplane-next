import json
import signal
import subprocess
import sys
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from socket import gethostname
from types import FrameType
from typing import Any
from uuid import UUID, uuid4

CONTROL_TEMPLATE, SCRATCH_TEMPLATE = 290, 291
PAIR_NUMBERS = range(300, 400, 2)
DATASETS = "guests/lp-beds"
ALLOCATION_PROPERTY = "org.launchplane:allocation"
LABEL = "/etc/launchplane-bed-allocation"
BED_TAG = "lp-throwaway"
TEMPLATE_TAG = "lp-template"
MINIMUM_FREE_KIB = 20 * 1024 * 1024
BOOKING_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGALRM)
HOOK = "local:snippets/lp-bed-zfs-zone.sh"
PUBLIC_KEY = "/etc/ssh/ssh_host_ed25519_key.pub"


def host_call(*words: str, given: str | None = None) -> str:
    return subprocess.check_output(words, input=given, text=True, timeout=120).strip()  # noqa: S603


def guest_call(guest: int, *words: str, given: str | None = None) -> str:
    return host_call("pct", "exec", str(guest), "--", *words, given=given)


def hosts_in_use() -> set[int]:
    entries: list[dict[str, Any]] = json.loads(
        host_call("pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json")
    )
    return {int(entry["vmid"]) for entry in entries if "vmid" in entry}


def datasets_in_use() -> set[str]:
    return set(host_call("zfs", "list", "-H", "-o", "name", "-r", DATASETS).splitlines())


def guest_config(guest: int) -> dict[str, Any]:
    node = gethostname().partition(".")[0]
    result: dict[str, Any] = json.loads(host_call("pvesh", "get", f"/nodes/{node}/lxc/{guest}/config", "--output-format", "json"))
    return result


def tags(config: dict[str, Any]) -> set[str]:
    return {tag for tag in str(config.get("tags", "")).split(";") if tag}


def ensure_capacity() -> None:
    available = next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:"))
    if int(available) < MINIMUM_FREE_KIB:
        raise RuntimeError("The host has less than the 20 GiB available required to allocate a bed.")
    for template in (CONTROL_TEMPLATE, SCRATCH_TEMPLATE):
        config = guest_config(template)
        if config.get("template") != 1 or TEMPLATE_TAG not in tags(config):
            raise RuntimeError(f"CT {template} is not an approved bed template.")


def scratch_dataset(guest: int) -> str:
    return f"{DATASETS}/tb{guest}"


def free_pair() -> int:
    ensure_capacity()
    guests, datasets = hosts_in_use(), datasets_in_use()
    for number in PAIR_NUMBERS:
        if all(guest not in guests and scratch_dataset(guest) not in datasets for guest in (number, number + 1)):
            return number
    raise RuntimeError("No free throwaway bed pair.")


@dataclass(frozen=True)
class Guest:
    number: int
    hostname: str
    address: str
    ssh_key: str


def ready_guest(number: int, hostname: str, *services: str) -> Guest:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            info = guest_call(number, "ip", "-4", "-o", "addr", "show", "dev", "eth0", "scope", "global")
            if info:
                [line] = info.splitlines()
                address = str(IPv4Address(line.split()[3].partition("/")[0]))
                key = " ".join(guest_call(number, "cat", PUBLIC_KEY).split()[:2])
                if key.startswith("ssh-ed25519 ") and all(
                    guest_call(number, "systemctl", "is-active", service) == "active" for service in ("ssh", *services)
                ):
                    return Guest(number, hostname, address, key)
        except subprocess.CalledProcessError:
            time.sleep(1)
            continue
        time.sleep(1)
    raise RuntimeError(f"CT {number} did not acquire an address and start SSH.")


@dataclass(frozen=True)
class Pair:
    control: int
    label: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        if self.control not in PAIR_NUMBERS or str(UUID(self.label)) != self.label:
            raise ValueError("Use a throwaway bed number and its exact allocation ID.")

    @property
    def scratch(self) -> int:
        return self.control + 1

    @property
    def dataset(self) -> str:
        return scratch_dataset(self.scratch)

    @property
    def description(self) -> str:
        return f"Launchplane bed {self.label}"

    def hostname(self, guest: int) -> str:
        return f"lp-tb{self.control}" + ("-host" if guest == self.scratch else "")

    def clone(self, template: int, guest: int, *options: str) -> None:
        vmid = str(guest)
        host_call("pct", "clone", str(template), vmid, "--hostname", self.hostname(guest), "--description", self.description)
        host_call("pct", "set", vmid, "--tags", BED_TAG, "--cpuunits", "25", "--onboot", "0", *options)

    def allocate(self) -> dict[str, object]:
        host_call(
            "zfs",
            "create",
            "-o",
            "zoned=on",
            "-o",
            "quota=300G",
            "-o",
            "mountpoint=none",
            "-o",
            f"{ALLOCATION_PROPERTY}={self.label}",
            self.dataset,
        )
        self.clone(CONTROL_TEMPLATE, self.control)
        self.clone(SCRATCH_TEMPLATE, self.scratch, "--hookscript", HOOK)
        if "lxc.mount.entry: /dev/zfs" not in host_call("pct", "config", str(self.scratch)):
            raise RuntimeError(f"CT {self.scratch} is missing its delegated ZFS device.")
        for guest in (self.control, self.scratch):
            host_call("pct", "start", str(guest))
        control = ready_guest(self.control, self.hostname(self.control))
        scratch = ready_guest(self.scratch, self.hostname(self.scratch), "docker")
        self.configure(control, scratch)
        return {"label": self.label, "control": asdict(control), "scratch": asdict(scratch)}

    def configure(self, control: Guest, scratch: Guest) -> None:
        for guest in (control, scratch):
            guest_call(guest.number, "sh", "-ec", f"umask 077; cat > {LABEL}", given=self.label + "\n")
        guest_call(
            control.number,
            "sh",
            "-ec",
            "cat >> /etc/hosts",
            given=f"\n{scratch.address} {scratch.hostname}.shiny\n",
        )
        guest_call(
            scratch.number,
            "python3",
            "-c",
            'import json; p="/etc/docker/daemon.json"; d=json.load(open(p)); d["live-restore"]=True; json.dump(d, open(p, "w"))',
        )
        guest_call(scratch.number, "systemctl", "reload", "docker")
        guest_call(scratch.number, "zfs", "list", "-H", "-o", "name", self.dataset)

    def check_owned(self, guest: int, config: dict[str, Any]) -> None:
        if (
            str(config.get("description", "")).removesuffix("\n") != self.description
            or config.get("hostname") != self.hostname(guest)
            or config.get("template")
            or tags(config) - {BED_TAG, TEMPLATE_TAG}
        ):
            raise RuntimeError(f"Refusing to retire CT {guest}: allocation ownership could not be proved.")

    def retire(self) -> None:
        with finish_retirement():
            self.remove_owned_resources()

    def remove_owned_resources(self) -> None:
        in_use = hosts_in_use()
        guests = [guest for guest in (self.control, self.scratch) if guest in in_use]
        dataset = self.dataset in datasets_in_use()
        for guest in guests:
            self.check_owned(guest, guest_config(guest))
        if dataset and host_call("zfs", "get", "-H", "-o", "value,source", ALLOCATION_PROPERTY, self.dataset).split() != [
            self.label,
            "local",
        ]:
            raise RuntimeError("Refusing to retire a dataset owned by another allocation.")
        for guest in guests:
            vmid = str(guest)
            if host_call("pct", "status", vmid) != "status: stopped":
                host_call("pct", "stop", vmid)
            host_call("pct", "destroy", vmid)
        if dataset:
            host_call("zfs", "destroy", "-r", self.dataset)
        if {self.control, self.scratch} & hosts_in_use() or self.dataset in datasets_in_use():
            raise RuntimeError(f"Could not verify retirement of bed {self.control}.")


@contextmanager
def finish_retirement() -> Generator[None]:
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, BOOKING_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


def emit(record: object) -> None:
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def commands() -> Iterator[str]:
    while True:
        signal.alarm(90)
        command = sys.stdin.readline()
        signal.alarm(0)
        if not command:
            return
        yield command.rstrip("\n")


def serve() -> None:
    for sig in BOOKING_SIGNALS:
        signal.signal(sig, interrupted)
    pair: Pair | None = None
    sys.stdout.write("booked\n")
    sys.stdout.flush()
    try:
        for command in commands():
            match command:
                case "ping":
                    continue
                case "allocate" if pair is None:
                    allocated = Pair(free_pair())
                    pair = allocated
                    sys.stderr.write(f"Allocating bed {allocated.control} ({allocated.label}) under the booking.\n")
                    try:
                        emit(allocated.allocate())
                    except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
                        pair = None
                        allocated.retire()
                        emit({"failed": str(error)})
                case "retire" if pair is not None:
                    retiring, pair = pair, None
                    retiring.retire()
                    sys.stderr.write(f"Verified bed {retiring.control} retired.\n")
                    emit("retired")
                case request if pair is None and request.startswith("retire "):
                    _, number, label = request.split()
                    Pair(int(number), label).retire()
                    emit("retired")
                case _:
                    raise RuntimeError("The booking does not allow that bed operation.")
    finally:
        if pair is not None:
            pair.retire()


if __name__ == "__main__":
    serve()
