import fcntl
import json
import re
import signal
import subprocess
import sys
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from ipaddress import IPv4Address
from operator import attrgetter
from pathlib import Path
from socket import gethostname
from types import FrameType
from typing import Any
from uuid import UUID, uuid4

GIB = 1024**3
BED_TEMPLATES = CONTROL_TEMPLATE, SCRATCH_TEMPLATE = 290, 291
BED_GUESTS = range(300, 400)
DATASETS = "guests/lp-beds"
ALLOCATION_PROPERTY = "org.launchplane:allocation"
JOB_PROPERTY = "org.launchplane:job"
UNSET = "-"
LABEL = "/etc/launchplane-bed-allocation"
BED_TAG = "lp-throwaway"
SEED_TAG = "lp-run-template"
TEMPLATE_TAG = "lp-template"
# An older checkout holds this file for its whole run, so holding it proves no such run is alive.
CLAIM_LOCK = Path("/run/lock/lp-throwaway-beds.lock")
PROCESSES = Path("/proc")
PRESSURE = PROCESSES / "pressure"
MEMORY_RESERVE = 12 * GIB
PAIR_MEMORY = 8 * GIB
STORAGE_RESERVE = 200 * GIB
PAIR_STORAGE = 20 * GIB
PRESSURE_LIMIT = 30.0
PRESSURE_WINDOW_SECONDS = 60
RETIREMENT_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
JOB_SIGNALS = (*RETIREMENT_SIGNALS, signal.SIGALRM)
HOOK = "local:snippets/lp-bed-zfs-zone.sh"
PUBLIC_KEY = "/etc/ssh/ssh_host_ed25519_key.pub"
HOST_FAILURES = (RuntimeError, ValueError, subprocess.SubprocessError)


def host_call(*words: str, given: str | None = None) -> str:
    return subprocess.check_output(words, input=given, text=True, timeout=120).strip()  # noqa: S603


def guest_call(guest: int, *words: str, given: str | None = None) -> str:
    return host_call("pct", "exec", str(guest), "--", *words, given=given)


def inventory() -> list[dict[str, Any]]:
    resources: list[dict[str, Any]] = json.loads(
        host_call("pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json")
    )
    return [resource for resource in resources if "vmid" in resource]


def hosts_in_use() -> set[int]:
    return {int(guest["vmid"]) for guest in inventory()}


@dataclass(frozen=True)
class Claim:
    guest: int
    created: int
    label: str
    job: str


def claims() -> list[Claim]:
    columns = f"name,creation,{ALLOCATION_PROPERTY},{JOB_PROPERTY}"
    found: list[Claim] = []
    for line in host_call("zfs", "list", "-H", "-p", "-d", "1", "-o", columns, DATASETS).splitlines():
        name, created, label, job = line.split("\t")
        if number := re.fullmatch(rf"{re.escape(DATASETS)}/tb([0-9]+)", name):
            found.append(Claim(int(number[1]), int(created), label, job))
    return found


def guest_config(guest: int) -> dict[str, Any]:
    node = gethostname().partition(".")[0]
    result: dict[str, Any] = json.loads(host_call("pvesh", "get", f"/nodes/{node}/lxc/{guest}/config", "--output-format", "json"))
    return result


def tags(config: dict[str, Any]) -> set[str]:
    return {tag for tag in str(config.get("tags", "")).split(";") if tag}


class NoRoom(RuntimeError):
    pass


def available_memory() -> int:
    lines = Path("/proc/meminfo").read_text().splitlines()
    return 1024 * int(next(line.split()[1] for line in lines if line.startswith("MemAvailable:")))


def available_storage() -> int:
    return int(host_call("zfs", "list", "-H", "-p", "-o", "available", DATASETS))


def pressure(resource: str) -> float:
    some = (PRESSURE / resource).read_text().splitlines()[0]
    return float(dict(field.split("=") for field in some.split()[1:])["avg60"])


def pair_number(guest: int) -> int:
    return guest - guest % 2


def unused_pair_memory(guests: list[dict[str, Any]], claimed: list[Claim]) -> int:
    beds = [guest for guest in guests if int(guest["vmid"]) in BED_GUESTS]
    sealed = {pair_number(int(guest["vmid"])) for guest in beds if guest.get("template")}
    used = {number: 0 for claim in claimed if (number := pair_number(claim.guest)) not in sealed}
    for guest in beds:
        if not guest.get("template"):
            number = pair_number(int(guest["vmid"]))
            used[number] = used.get(number, 0) + int(guest.get("mem") or 0)
    return sum(max(0, PAIR_MEMORY - amount) for amount in used.values())


def shortages(guests: list[dict[str, Any]], claimed: list[Claim]) -> list[str]:
    short: list[str] = []
    memory, memory_needed = available_memory() - unused_pair_memory(guests, claimed), MEMORY_RESERVE + PAIR_MEMORY
    if memory < memory_needed:
        short.append(
            f"memory ({memory / GIB:.1f} GiB left after what test servers may still use, {memory_needed / GIB:.0f} GiB needed)"
        )
    storage, storage_needed = available_storage(), STORAGE_RESERVE + PAIR_STORAGE * (len(claimed) + 1)
    if storage < storage_needed:
        short.append(f"storage ({storage / GIB:.0f} GiB free, {storage_needed / GIB:.0f} GiB needed)")
    for resource, name in (("cpu", "processor"), ("io", "disk")):
        if (reading := pressure(resource)) > PRESSURE_LIMIT:
            short.append(f"{name} time (work waited {reading:.0f}% of the last minute, limit {PRESSURE_LIMIT:.0f}%)")
    if any(time.time() - claim.created < PRESSURE_WINDOW_SECONDS for claim in claimed):
        short.append("a full minute of readings since the last pair started")
    return short


def require_bed_templates() -> None:
    for template in BED_TEMPLATES:
        config = guest_config(template)
        if config.get("template") != 1 or TEMPLATE_TAG not in tags(config):
            raise RuntimeError(f"CT {template} is not an approved bed template.")


def scratch_dataset(guest: int) -> str:
    return f"{DATASETS}/tb{guest}"


def free_pair(taken: set[int]) -> int:
    for number in BED_GUESTS[::2]:
        if not {number, number + 1} & taken:
            return number
    raise NoRoom("Waiting for a free test server number.")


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
    seed: bool = False

    def __post_init__(self) -> None:
        if self.control not in BED_GUESTS[::2] or str(UUID(self.label)) != self.label:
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
        host_call(
            "pct",
            "clone",
            str(template),
            vmid,
            "--hostname",
            self.hostname(guest),
            "--description",
            self.description,
            "--full",
            "1" if self.seed else "0",
        )
        host_call("pct", "set", vmid, "--tags", SEED_TAG if self.seed else BED_TAG, "--cpuunits", "25", "--onboot", "0", *options)

    def claim(self, job: str, templates: tuple[int, int]) -> None:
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
            "-o",
            f"{JOB_PROPERTY}={job}",
            self.dataset,
        )
        self.clone(templates[0], self.control)
        self.clone(templates[1], self.scratch, "--hookscript", HOOK)
        if "lxc.mount.entry: /dev/zfs" not in host_call("pct", "config", str(self.scratch)):
            raise RuntimeError(f"CT {self.scratch} is missing its delegated ZFS device.")

    def start(self) -> dict[str, object]:
        for guest in (self.control, self.scratch):
            host_call("pct", "start", str(guest))
        control = ready_guest(self.control, self.hostname(self.control))
        scratch = ready_guest(self.scratch, self.hostname(self.scratch), "docker")
        self.configure(control, scratch)
        return {"label": self.label, "control": asdict(control), "scratch": asdict(scratch)}

    def configure(self, control: Guest, scratch: Guest) -> None:
        for guest in (control, scratch):
            guest_call(guest.number, "sh", "-ec", f"umask 077; cat > {LABEL}", given=self.label + "\n")
        if not self.seed:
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

    def seal(self) -> None:
        for guest in (self.control, self.scratch):
            self.check_owned(guest, guest_config(guest))
            guest_call(
                guest,
                "sh",
                "-ec",
                f"""
test -z "$(docker ps -aq)"
test -z "$(docker volume ls -q)"
test ! -e /opt/launchplane-odoo/deploy/odoo/.env
test ! -e /root/.docker/config.json
systemctl stop docker.socket docker.service containerd.service
rm -f {LABEL} /etc/ssh/ssh_host_* /var/lib/dbus/machine-id /var/lib/systemd/random-seed /var/lib/docker/engine-id
rm -f /var/lib/dhcp/*.leases /var/lib/dhcp/*.leases~
truncate -s 0 /etc/machine-id
""",
            )
            host_call("pct", "stop", str(guest))
            host_call("pct", "template", str(guest))
            if guest_config(guest).get("template") != 1:
                raise RuntimeError(f"CT {guest} did not become a stopped run template.")

    def check_owned(self, guest: int, config: dict[str, Any]) -> None:
        expected_tags = {SEED_TAG, TEMPLATE_TAG} if self.seed else {BED_TAG, SEED_TAG, TEMPLATE_TAG}
        if (
            str(config.get("description", "")).removesuffix("\n") != self.description
            or config.get("hostname") != self.hostname(guest)
            or (not self.seed and config.get("template"))
            or tags(config) - expected_tags
            or (self.seed and config.get("template") and SEED_TAG not in tags(config))
        ):
            raise RuntimeError(f"Refusing to retire CT {guest}: allocation ownership could not be proved.")

    def retire(self) -> None:
        with finish_retirement():
            self.remove_owned_resources()

    def remove_owned_resources(self) -> None:
        in_use = hosts_in_use()
        guests = [guest for guest in (self.control, self.scratch) if guest in in_use]
        dataset = self.scratch in {claim.guest for claim in claims()}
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
        if {self.control, self.scratch} & hosts_in_use():
            raise RuntimeError(f"Could not verify that the guests of bed {self.control} are gone.")
        if dataset:
            host_call("zfs", "destroy", "-r", self.dataset)
        if self.label in {claim.label for claim in claims()}:
            raise RuntimeError(f"Could not verify that the dataset of bed {self.control} is gone.")


@contextmanager
def finish_retirement() -> Generator[None]:
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, RETIREMENT_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def running_arguments() -> set[str]:
    arguments: set[str] = set()
    for process in PROCESSES.glob("[0-9]*"):
        with suppress(FileNotFoundError, ProcessLookupError):
            arguments.update((process / "cmdline").read_bytes().decode(errors="replace").split("\0"))
    return arguments


def pair_left_by(claim: Claim) -> Pair:
    guests = {claim.guest - 1, claim.guest} & hosts_in_use()
    return Pair(claim.guest - 1, claim.label, seed=any(SEED_TAG in tags(guest_config(guest)) for guest in guests))


def retire_dead_jobs(job: str) -> list[str]:
    running = running_arguments()
    if job not in running:
        raise RuntimeError("Could not see this job's own process on the host, so no other job was judged dead.")
    dead = [claim for claim in claims() if claim.label != UNSET and (claim.job == UNSET or claim.job not in running)]
    left: list[str] = []
    for claim in sorted(dead, key=attrgetter("created"), reverse=True):
        try:
            pair_left_by(claim).retire()
        except HOST_FAILURES as error:
            left.append(f"Could not remove bed {claim.guest - 1}, left by a job that is gone: {error}")
        else:
            sys.stderr.write(f"Verified bed {claim.guest - 1} retired. Its job is gone.\n")
    return left


@contextmanager
def claiming(job: str) -> Generator[list[str]]:
    with CLAIM_LOCK.open("a") as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise NoRoom("Another job is taking or removing test servers.") from error
        yield retire_dead_jobs(job)


@contextmanager
def room(job: str) -> Generator[set[int]]:
    with claiming(job) as left:
        guests, claimed = inventory(), claims()
        if short := shortages(guests, claimed):
            raise NoRoom(". ".join([f"The host is short of {', '.join(short)}", *left]))
        for problem in left:
            sys.stderr.write(problem + "\n")
        yield {int(guest["vmid"]) for guest in guests} | {claim.guest for claim in claimed}


def claim_pair(job: str, templates: tuple[int, int], *, seed: bool = False) -> Pair:
    with room(job) as taken:
        if templates == BED_TEMPLATES:
            require_bed_templates()
        pair = Pair(free_pair(taken), seed=seed)
        try:
            pair.claim(job, templates)
        except BaseException:
            pair.retire()
            raise
    sys.stderr.write(f"Claimed bed {pair.control} ({pair.label}).\n")
    return pair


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


def make_pair(job: str, active: dict[int, Pair], templates: tuple[int, int]) -> None:
    pair: Pair | None = None
    try:
        pair = claim_pair(job, templates)
        active[pair.control] = pair
        emit(pair.start())
    except NoRoom as short:
        emit({"busy": str(short)})
    except HOST_FAILURES as error:
        if pair is not None:
            pair.retire()
            active.pop(pair.control)
        emit({"failed": str(error)})


def make_seed(job: str) -> Pair | None:
    try:
        return claim_pair(job, BED_TEMPLATES, seed=True)
    except NoRoom as short:
        emit({"busy": str(short)})
        return None


def retire_pair(active: dict[int, Pair], number: int, label: str) -> None:
    pair = active.get(number)
    if pair is None or pair.label != label:
        raise RuntimeError("Refusing to retire a pair this job did not claim.")
    pair.retire()
    active.pop(number)
    sys.stderr.write(f"Verified bed {pair.control} retired.\n")
    emit("retired")


def report_dead_jobs(job: str) -> None:
    try:
        with claiming(job) as left:
            emit({"left": left})
    except NoRoom as busy:
        emit({"busy": str(busy)})


def serve(job: str) -> None:
    for sig in JOB_SIGNALS:
        signal.signal(sig, interrupted)
    active: dict[int, Pair] = {}
    seed: Pair | None = None
    templates = BED_TEMPLATES
    sys.stdout.write("ready\n")
    sys.stdout.flush()
    try:
        for command in commands():
            match command.split():
                case ["ping"]:
                    continue
                case ["seed"] if not active and seed is None:
                    seed = make_seed(job)
                    if seed is not None:
                        emit(seed.start())
                case ["seal"] if seed is not None and templates == BED_TEMPLATES:
                    seed.seal()
                    templates = (seed.control, seed.scratch)
                    emit("sealed")
                case ["allocate"] if seed is None or templates[0] == seed.control:
                    make_pair(job, active, templates)
                case ["retire", number, label]:
                    retire_pair(active, int(number), label)
                case ["retire-dead"]:
                    report_dead_jobs(job)
                case _:
                    raise RuntimeError("The job does not allow that bed operation.")
    finally:
        signal.alarm(0)
        with finish_retirement():
            retire_run(active, seed)


def clone_guest(job: str, options: list[str]) -> None:
    try:
        with room(job):
            host_call("pct", "clone", *options)
    except NoRoom as short:
        emit({"busy": str(short)})
    else:
        emit({"cloned": True})


def retire_run(active: dict[int, Pair], seed: Pair | None) -> None:
    problems: list[Exception] = []
    for pair in active.values():
        try:
            pair.retire()
        except HOST_FAILURES as error:
            problems.append(error)
    if problems:
        raise ExceptionGroup("Could not retire all throwaway pairs.", problems)
    if seed is not None:
        seed.retire()
        sys.stderr.write(f"Verified run template {seed.control} retired.\n")


def main() -> None:
    match sys.argv[1:]:
        case ["serve", job]:
            serve(job)
        case ["clone", job, *options]:
            clone_guest(job, options)
        case _:
            raise SystemExit("Name the job and what it needs.")


if __name__ == "__main__":
    main()
