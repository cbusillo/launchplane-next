import fcntl
import json
import re
import signal
import subprocess
import sys
import time
from base64 import b64decode, b64encode
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType
from typing import Any
from uuid import UUID, uuid4

import requests
from pydantic import BaseModel

from launchplane.guest_backup import GuestBackup, GuestTask
from launchplane.storage import DATA
from tests.backup_fixture import ALLOCATION
from tests.bed_dns import write_guest_wrapper

TEST_GUESTS = range(410, 500)
PAIR_NUMBERS = TEST_GUESTS[::2]
# The test network hands out host numbers 50 to 199 itself.
HOST_NUMBERS = dict(zip(TEST_GUESTS, (*range(10, 50), *range(200, 250)), strict=True))
BED_TAG = "lp-throwaway"
OWNER = "Launchplane bed "
ACTIVE_PAIRS = 8
RESERVE_BYTES = 64 * 1024**3
PAIR_BUDGET_BYTES = 8 * 1024**3
BUSY_LOAD_PER_CPU = 0.6
GUEST_SETTINGS = {"unprivileged": 1, "features": "nesting=1", "swap": 1024, "cpuunits": 25, "onboot": 0}
CONTROL_SIZE = {"cores": 4, "memory": 8192}
SCRATCH_SIZE = {"cores": 6, "memory": 16384}
RETIREMENT_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
BOOKING_SIGNALS = (*RETIREMENT_SIGNALS, signal.SIGALRM)
# A test guest runs unfinished code, so of everything private it reaches only its partner and the name server.
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "::/0")
WALLS = {"enable": 1, "policy_in": "DROP", "policy_out": "ACCEPT", "macfilter": 1}
LOCK = Path.home() / ".launchplane-test-pool.lock"
GUEST_SECONDS = 300
# A wall refuses at once. Silence proves nothing, because the other end may keep silent by itself.
WALLS_STAND = """
partner=$1 runner=${SSH_CONNECTION%% *}
try() { timeout 3 bash -c "</dev/tcp/$1/22" 2>&1; }
for _ in $(seq 20); do
    if try "$runner" | grep -q refused && try "$partner" >&2; then echo "$runner"; exit 0; fi
    sleep 1
done
exit 1
"""
INSTALL = Path(__file__).resolve().parents[1] / "scripts/install-bed-guest"
FAILURES = (RuntimeError, ValueError, OSError, subprocess.SubprocessError)


class CapacityUnavailable(RuntimeError):
    pass


class PoolSettings(BaseModel, extra="forbid", frozen=True):
    origin: str
    node: str
    pool: str
    storage: str
    image: str
    network: str
    gateway: IPv4Interface
    ca: Path
    token_command: list[str]


@dataclass(frozen=True)
class Guest:
    number: int
    hostname: str
    address: str
    ssh_key: str


class Pool:
    def __init__(self, settings: PoolSettings, identity: Path, folder: Path) -> None:
        self.settings, self.identity, self.folder = settings, identity, folder
        self.node = f"/nodes/{settings.node}"
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = str(settings.ca)
        token = subprocess.check_output(settings.token_command, text=True, timeout=30).strip()  # noqa: S603
        self.session.headers["Authorization"] = f"PVEAPIToken={token.removeprefix('PVEAPIToken=')}"
        self.host = GuestBackup(self.session, settings.origin, settings.node, settings.storage, PAIR_NUMBERS.start)
        # Where this run comes from, once a guest has seen a sign-in. Until then the whole test network may try to sign in.
        self.runner = ""

    def ask(self, method: str, path: str, **fields: str | int) -> Any:  # noqa: ANN401 the reply depends on the path
        return self.host.ask(method, path, **fields)

    def finish(self, *jobs: str) -> None:
        for job in jobs:
            deadline = time.monotonic() + 120
            while (task := self.host.task(job)).status != "stopped":
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Proxmox did not finish {task.type} for CT {task.id} in time.")
                time.sleep(0.3)
            if task.exitstatus != "OK" and not self.runs_after_all(task):
                raise RuntimeError(f"Proxmox could not finish {task.type} for CT {task.id}: {task.exitstatus}")

    # Proxmox can lose track of a server it just started, and then reports a failed start while the server runs.
    def runs_after_all(self, task: GuestTask) -> bool:
        if task.type != "vzstart" or not str(task.exitstatus).startswith("unable to get PID for CT"):
            return False
        time.sleep(3)
        runs = self.ask("GET", f"{self.node}/lxc/{task.id}/status/current")["status"] == "running"
        if runs:
            sys.stderr.write(f"Proxmox reported a failed start for CT {task.id}, but it runs: {task.exitstatus} Check the host.\n")
        return runs

    def log(self, job: str) -> list[str]:
        return [line["t"] for line in self.ask("GET", f"{self.node}/tasks/{job}/log", limit=500)]

    # Proxmox names a clone's task after the template, so this waits for every test server, not one pair.
    def settle(self) -> None:
        ours = {str(guest) for guest in TEST_GUESTS}
        deadline = time.monotonic() + 120
        while ours & {task.id for task in self.host.active_tasks()}:
            if time.monotonic() >= deadline:
                raise RuntimeError("Proxmox is still working on the test servers.")
            time.sleep(0.5)

    def members(self) -> set[int]:
        listed = self.ask("GET", f"/pools/{self.settings.pool}")["members"]
        return {int(member["vmid"]) for member in listed if "vmid" in member}

    def config(self, guest: int) -> dict[str, Any]:
        return self.ask("GET", f"{self.node}/lxc/{guest}/config")

    def ensure_room(self) -> None:
        status = self.ask("GET", f"{self.node}/status")
        available, load = status["memory"]["available"], float(status["loadavg"][0])
        if available < RESERVE_BYTES + PAIR_BUDGET_BYTES:
            raise CapacityUnavailable(f"The host has only {available / 1024**3:.0f} GiB of memory available.")
        if load > status["cpuinfo"]["cpus"] * BUSY_LOAD_PER_CPU:
            raise CapacityUnavailable(f"The host is busy, with a load of {load:.0f}.")

    def free_pair(self) -> int:
        self.ensure_room()
        used = self.members()
        for number in PAIR_NUMBERS:
            if not {number, number + 1} & used:
                return number
        raise RuntimeError("No free throwaway bed pair.")

    def shell(self, guest: Guest) -> list[str]:
        wrapper = self.folder / str(guest.number)
        known = self.folder / f"{guest.number}.known"
        known.write_text(f"{guest.hostname} {guest.ssh_key}\n")
        write_guest_wrapper(wrapper, guest.hostname, guest.address, self.identity, known)
        return [str(wrapper)]

    def tell(self, guest: Guest, command: str, given: str | None = None) -> None:
        subprocess.run(  # noqa: S603
            [*self.shell(guest), command], input=given, stdout=subprocess.DEVNULL, text=True, check=True, timeout=GUEST_SECONDS
        )

    def address(self, guest: int) -> str:
        return str(self.settings.gateway.network[HOST_NUMBERS[guest]])

    # Proxmox gives a guest without a name server the host's own, which the test network cannot reach.
    def network(self, guest: int) -> dict[str, str]:
        gateway = self.settings.gateway
        card = f"{self.settings.network},hwaddr=02:00:00:00:{guest // 100:02}:{guest % 100:02}"
        address = f"ip={self.address(guest)}/{gateway.network.prefixlen},gw={gateway.ip}"
        return {"net0": f"{card},{address}", "nameserver": str(gateway.ip)}

    # The first rule that fits decides. Proxmox puts each new rule on top, so they go in from the last to the first.
    def wall_in(self, guest: int, partner: int) -> None:
        firewall = f"{self.node}/lxc/{guest}/firewall"
        beside, names = self.address(partner), str(self.settings.gateway.ip)
        ours: dict[str, str | int] = (
            {"source": self.runner} if self.runner else {"source": str(self.settings.gateway.network), "dport": 22}
        )
        rules: list[dict[str, str | int]] = [
            {"type": "out", "action": "ACCEPT", "dest": beside},
            *({"type": "out", "action": "ACCEPT", "dest": names, "proto": proto, "dport": 53} for proto in ("udp", "tcp")),
            *({"type": "out", "action": "REJECT", "dest": network} for network in PRIVATE),
            {"type": "in", "action": "ACCEPT", "source": beside},
            {"type": "in", "action": "ACCEPT", "proto": "tcp", **ours},
        ]
        for rule in sorted(self.ask("GET", f"{firewall}/rules"), key=lambda rule: -rule["pos"]):
            self.ask("DELETE", f"{firewall}/rules/{rule['pos']}")
        for rule in reversed(rules):
            self.ask("POST", f"{firewall}/rules", enable=1, **rule)
        self.ask("PUT", f"{firewall}/options", **WALLS)

    # Proxmox needs some seconds to put up new walls. Nothing is installed or run before both guests have shown theirs.
    def prove_walls(self, *pair: Guest) -> None:
        for guest, partner in zip(pair, reversed(pair), strict=True):
            proof = [*self.shell(guest), f"bash -s {partner.address}"]
            shown = subprocess.run(proof, input=WALLS_STAND, capture_output=True, text=True, check=False, timeout=GUEST_SECONDS)  # noqa: S603
            if shown.returncode:
                raise RuntimeError(
                    f"The firewall of CT {guest.number} does not work, so it runs nothing. {shown.stderr.strip()}".strip()
                )
            self.runner = str(IPv4Address(shown.stdout.strip()))

    def ready_guest(self, number: int, hostname: str, key: str) -> Guest:
        guest = Guest(number, hostname, self.address(number), key)
        proof = [*self.shell(guest), f'test "$(hostname)" = {hostname}']
        deadline = time.monotonic() + 60
        while (tried := subprocess.run(proof, capture_output=True, text=True, check=False, timeout=30)).returncode:  # noqa: S603
            if time.monotonic() >= deadline:
                raise RuntimeError(f"CT {number} did not answer over SSH as {hostname}: {tried.stderr.strip()}")
            time.sleep(0.5)
        return guest


# Proxmox prints the fingerprint of each host key it creates in the task log, which arrives over the verified API connection.
def created_key(address: str, log: list[str]) -> str:
    prints = {found[0] for line in log if (found := re.search(r"SHA256:\S+", line))}
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        scan = subprocess.run(  # noqa: S603
            ["ssh-keyscan", "-T", "5", "-t", "ed25519", address],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        if found := re.search(r"ssh-ed25519 ([A-Za-z0-9+/]+=*)", scan):
            key = found[0]
            shown = b64encode(sha256(b64decode(found[1])).digest()).decode().rstrip("=")
            if f"SHA256:{shown}" not in prints:
                raise RuntimeError(f"The guest at {address} does not hold the SSH host key Proxmox created.")
            return key
        time.sleep(0.5)
    raise RuntimeError(f"The guest at {address} did not start SSH.")


@dataclass(frozen=True)
class Pair:
    control: int
    label: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        if str(UUID(self.label)) != self.label:
            raise ValueError("Use the pair's exact allocation ID.")

    @property
    def scratch(self) -> int:
        return self.control + 1

    @property
    def guests(self) -> tuple[int, int]:
        return self.control, self.scratch

    def hostname(self, guest: int) -> str:
        return f"lp-tb{self.control}" + ("-host" if guest == self.scratch else "")

    def identity(self, guest: int) -> dict[str, str]:
        return {"hostname": self.hostname(guest), "description": OWNER + self.label}

    def build(self, pool: Pool) -> dict[str, object]:
        settings = pool.settings
        public = subprocess.check_output(["ssh-keygen", "-y", "-f", str(pool.identity)], text=True)  # noqa: S603, S607
        jobs = [
            pool.ask(
                "POST",
                f"{pool.node}/lxc",
                vmid=guest,
                pool=settings.pool,
                ostemplate=settings.image,
                rootfs=f"{settings.storage}:60",
                **self.identity(guest),
                **GUEST_SETTINGS,
                **size,
                **{"ssh-public-keys": public},
            )
            for guest, size in zip(self.guests, (CONTROL_SIZE, SCRATCH_SIZE), strict=True)
        ]
        pool.finish(*jobs)
        self.start(pool)
        guests = [
            pool.ready_guest(guest, self.hostname(guest), created_key(pool.address(guest), pool.log(job)))
            for guest, job in zip(self.guests, jobs, strict=True)
        ]
        pool.prove_walls(*guests)
        with ThreadPoolExecutor() as installs:
            installed = [installs.submit(pool.tell, guest, "bash -s", INSTALL.read_text()) for guest in guests]
        for guest in installed:
            guest.result()
        pool.tell(guests[1], "cat > /etc/docker/daemon.json && systemctl restart docker", given='{"live-restore": true}\n')
        return self.configure(pool, *guests)

    def clone(self, pool: Pool, sources: list[Guest]) -> dict[str, object]:
        pool.finish(
            *(
                pool.ask(
                    "POST", f"{pool.node}/lxc/{source.number}/clone", newid=guest, pool=pool.settings.pool, **self.identity(guest)
                )
                for source, guest in zip(sources, self.guests, strict=True)
            )
        )
        self.start(pool)
        # A clone keeps the host key of the guest it came from.
        control, scratch = (
            pool.ready_guest(guest, self.hostname(guest), source.ssh_key) for source, guest in zip(sources, self.guests, strict=True)
        )
        pool.prove_walls(control, scratch)
        return self.configure(pool, control, scratch)

    def start(self, pool: Pool) -> None:
        # Proxmox allows the tag only once the guest is a pool member.
        for guest in self.guests:
            pool.ask("PUT", f"{pool.node}/lxc/{guest}/config", tags=BED_TAG, **pool.network(guest))
            pool.wall_in(guest, self.scratch if guest == self.control else self.control)
        pool.finish(*(pool.ask("POST", f"{pool.node}/lxc/{guest}/status/start") for guest in self.guests))

    def configure(self, pool: Pool, control: Guest, scratch: Guest) -> dict[str, object]:
        label = f"umask 077; cat > {ALLOCATION}"
        pool.tell(control, label, given=self.label + "\n")
        pool.tell(control, "cat >> /etc/hosts", given=f"\n{scratch.address} {scratch.hostname}.shiny\n")
        pool.tell(scratch, label, given=self.label + "\n")
        pool.tell(scratch, f"install -d -m 0700 {DATA} && systemctl start docker")
        return {"label": self.label, "control": asdict(control), "scratch": asdict(scratch)}

    def seal(self, pool: Pool, guests: list[Guest]) -> None:
        for guest in guests:
            pool.tell(
                guest,
                f"""
set -e
test -z "$(docker ps -aq)"
test -z "$(docker volume ls -q)"
test ! -e /opt/launchplane-odoo/deploy/odoo/.env
test ! -e /root/.docker/config.json
systemctl stop docker.socket docker.service containerd.service
rm -f {ALLOCATION} /var/lib/dbus/machine-id /var/lib/systemd/random-seed /var/lib/docker/engine-id
truncate -s 0 /etc/machine-id
""",
            )
        pool.finish(*(pool.ask("POST", f"{pool.node}/lxc/{guest}/status/stop") for guest in self.guests))
        for guest in self.guests:
            pool.ask("POST", f"{pool.node}/lxc/{guest}/template")
        deadline = time.monotonic() + 60
        while any(pool.config(guest).get("template") != 1 for guest in self.guests):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Bed {self.control} did not become a run template.")
            time.sleep(0.5)

    def check_owned(self, guest: int, config: dict[str, Any]) -> None:
        if {name: str(config.get(name, "")).strip() for name in ("hostname", "description")} != self.identity(guest):
            raise RuntimeError(f"Refusing to retire CT {guest}: allocation ownership could not be proved.")

    def retire(self, pool: Pool) -> None:
        if self.control not in PAIR_NUMBERS:
            raise ValueError(f"CT {self.control} is not one of the pool's test servers.")
        with finish_retirement():
            pool.settle()
            guests = [guest for guest in self.guests if guest in pool.members()]
            for guest in guests:
                self.check_owned(guest, pool.config(guest))
            running = [g for g in guests if pool.ask("GET", f"{pool.node}/lxc/{g}/status/current")["status"] != "stopped"]
            pool.finish(*(pool.ask("POST", f"{pool.node}/lxc/{guest}/status/stop") for guest in running))
            pool.finish(*(pool.ask("DELETE", f"{pool.node}/lxc/{guest}") for guest in guests))
            disks = f"{pool.node}/storage/{pool.settings.storage}/content"
            if set(self.guests) & pool.members() or any(pool.ask("GET", disks, vmid=guest) for guest in self.guests):
                raise RuntimeError(f"Could not verify retirement of bed {self.control}.")


# The caller holds the only booking, so every marked pair already in the pool was left by a run that died.
def retire_abandoned(pool: Pool) -> None:
    pool.settle()
    found: dict[tuple[bool, int], Pair] = {}
    for guest in sorted(pool.members() & set(TEST_GUESTS)):
        config = pool.config(guest)
        owner = str(config.get("description", "")).strip()
        if owner.startswith(OWNER):
            control = guest - guest % 2
            found[bool(config.get("template")), control] = Pair(control, owner.removeprefix(OWNER))
    for (_, control), pair in sorted(found.items()):
        pair.retire(pool)
        sys.stderr.write(f"Retired bed {control}, left by an earlier run.\n")


@contextmanager
def finish_retirement() -> Generator[None]:
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, RETIREMENT_SIGNALS)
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


@dataclass
class Run:
    pool: Pool
    active: dict[int, Pair] = field(default_factory=dict[int, Pair])
    seed: Pair | None = None
    guests: list[Guest] = field(default_factory=list[Guest])
    sealed: bool = False

    def prepare_seed(self) -> None:
        self.seed = seed = Pair(self.pool.free_pair())
        sys.stderr.write(f"Preparing image template {seed.control} ({seed.label}).\n")
        reply = seed.build(self.pool)
        self.guests = [Guest(**reply[role]) for role in ("control", "scratch")]  # pyright: ignore[reportCallIssue]
        emit(reply)

    def make_pair(self) -> None:
        try:
            pair = Pair(self.pool.free_pair())
        except CapacityUnavailable as error:
            if not self.active:
                raise
            emit({"busy": str(error)})
            return
        self.active[pair.control] = pair
        sys.stderr.write(f"Allocating bed {pair.control} ({pair.label}) under the booking.\n")
        try:
            emit(pair.clone(self.pool, self.guests))
        except FAILURES as error:
            pair.retire(self.pool)
            self.active.pop(pair.control)
            emit({"failed": str(error)})

    def retire_pair(self, number: int, label: str) -> None:
        pair = self.active.get(number)
        if pair is None or pair.label != label:
            raise RuntimeError("Refusing to retire a pair outside this booking's active allocations.")
        pair.retire(self.pool)
        self.active.pop(number)
        sys.stderr.write(f"Verified bed {number} retired.\n")
        emit("retired")

    def answer(self, command: str) -> None:
        match command.split():
            case ["ping"]:
                return
            case ["seed"] if self.seed is None:
                self.prepare_seed()
            case ["seal"] if self.seed is not None and not self.sealed:
                self.seed.seal(self.pool, self.guests)
                self.sealed = True
                emit("sealed")
            case ["allocate"] if self.sealed and len(self.active) < ACTIVE_PAIRS:
                self.make_pair()
            case ["retire", number, label]:
                self.retire_pair(int(number), label)
            case _:
                raise RuntimeError("The booking does not allow that bed operation.")

    def retire(self) -> None:
        problems: list[Exception] = []
        for pair in (*self.active.values(), *([self.seed] if self.seed else [])):
            try:
                pair.retire(self.pool)
            except FAILURES as error:
                problems.append(error)
        if problems:
            raise ExceptionGroup("Could not retire all throwaway pairs. The next run retires them.", problems)


def serve(pool: Pool) -> None:
    for sig in BOOKING_SIGNALS:
        signal.signal(sig, interrupted)
    retire_abandoned(pool)
    run = Run(pool)
    sys.stdout.write("booked\n")
    sys.stdout.flush()
    try:
        for command in commands():
            run.answer(command)
    finally:
        signal.alarm(0)
        with finish_retirement():
            run.retire()


def main() -> None:
    settings, identity = (Path(argument) for argument in sys.argv[1:])
    with LOCK.open("a") as booking, TemporaryDirectory(prefix="lp-beds-") as folder:
        try:
            fcntl.flock(booking, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another run holds the test servers.")
        serve(Pool(PoolSettings.model_validate_json(settings.read_text()), identity, Path(folder)))


if __name__ == "__main__":
    main()
