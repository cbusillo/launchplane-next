import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Generator, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import FrameType
from typing import Any

from deploy.odoo.production.bed_pass import bed_modules, unique_fields
from tests.backup_fixture import Bed, allocated_control_url
from tests.bed_booking import BookingLost, book_beds, run_while_booked
from tests.bed_dns import write_guest_wrapper
from tests.bed_host import ACTIVE_PAIRS, Guest, Pair
from tests.nightly_results import group_plan_file, nightly_receipt

BACKUP_MODULE = "tests/test_bed_backup.py"


@dataclass(frozen=True)
class Allocation:
    label: str
    control: Guest
    scratch: Guest

    @classmethod
    def from_reply(cls, reply: dict[str, Any]) -> Allocation:
        return cls(reply["label"], Guest(**reply["control"]), Guest(**reply["scratch"]))


@dataclass(frozen=True)
class Booking:
    lock: subprocess.Popen[str]
    wire: Lock = field(default_factory=Lock)
    allocator: Lock = field(default_factory=Lock)
    cancelled: Event = field(default_factory=Event)

    def request(self, command: str) -> Any:  # noqa: ANN401 the reply depends on the operation
        with self.wire:
            return exchange(self.lock, command)

    def allocate(self) -> dict[str, Any]:
        with self.allocator:
            waiting = False
            while not self.cancelled.is_set():
                reply: dict[str, Any] = self.request("allocate")
                if not (reason := reply.get("busy")):
                    return reply
                if not waiting:
                    sys.stderr.write(f"Waiting to allocate the next bed: {reason}\n")
                    waiting = True
                self.cancelled.wait(5)
            raise BookingLost("The bed run stopped before allocating the next group.")


@contextmanager
def booking(host: str) -> Generator[subprocess.Popen[str]]:
    remote = Path(__file__).with_name("bed_host.py").read_text()
    with book_beds("ssh", host, ["python3", "-u", "-c", remote]) as lock:
        yield lock


def read_group_plan(collection: dict[str, list[str]], path: Path) -> dict[str, list[str]]:
    planned: dict[str, list[str]] = json.loads(group_plan_file(path).read_text(), object_pairs_hook=unique_fields)
    if Counter(case for group in planned.values() for case in group) != Counter(collection.keys()):
        raise ValueError("Bed groups must account for every independently collected case exactly once.")
    return planned


def exchange(lock: subprocess.Popen[str], command: str) -> Any:  # noqa: ANN401 the remote reply depends on the action
    assert lock.stdin is not None and lock.stdout is not None
    if lock.poll() is not None:
        raise RuntimeError(f"Lost the throwaway bed booking before {command}.")
    lock.stdin.write(command + "\n")
    lock.stdin.flush()
    if not (reply := lock.stdout.readline()):
        raise RuntimeError(f"The throwaway bed booking ended during {command}.")
    return json.loads(reply)


def make_bed(folder: Path, identity: Path, allocation: Allocation) -> Bed:
    control, scratch = allocation.control, allocation.scratch
    names = {role: f"{guest.hostname}.shiny" for role, guest in (("control", control), ("scratch", scratch))}
    known_hosts = folder / "known_hosts"
    shells: dict[str, str] = {}
    with known_hosts.open("x") as keys:
        for role, guest in (("control", control), ("scratch", scratch)):
            if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}", guest.ssh_key):
                raise ValueError(f"Missing a validated SSH host key for the {role} guest.")
            keys.write(f"{names[role]} {guest.ssh_key}\n")
            wrapper = folder / f"lp-{role}-tb{control.number}"
            write_guest_wrapper(wrapper, names[role], guest.address, identity, known_hosts)
            shells[role] = str(wrapper)
    return Bed(
        allocated_control_url(control.number),
        shells["control"],
        shells["scratch"],
        names["scratch"],
        allocation.label,
        control_ip=control.address,
        scratch_ip=scratch.address,
    )


def capture_guest_status(lease: Booking, bed: Bed, folder: Path) -> None:
    fields = "__REALTIME_TIMESTAMP,_SYSTEMD_UNIT,PRIORITY"
    for role, helper, services in (
        ("control", bed.control, "docker.service launchplane-host-renewal.service"),
        ("scratch", bed.scratch, "docker.service launchplane-docker-tls.service launchplane-host-trust.service"),
    ):
        units = " ".join(f"-u {unit}" for unit in services.split())
        command = (
            f"timeout 15 journalctl --no-pager -n 100 -o json --output-fields={fields} {units}; "
            "docker ps -a --format '{{.Names}} {{.State}} {{.Status}}'"
        )
        with (folder / f"{role}-services.log").open("w") as stream:
            try:
                run_while_booked(
                    lease.lock, [helper, command], output=stream.fileno(), heartbeat=True, timeout=40, cancelled=lease.cancelled
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                stream.write(f"Guest diagnostics did not complete: {error}\n")


@dataclass(frozen=True)
class Group:
    name: str
    cases: list[str]

    def run(self, lease: Booking, identity: Path, output: Path, number: int) -> int:
        assignment = output / f"bed-{number}.args"
        assignment.write_text("\n".join(self.cases) + "\n")
        folder = output / f"group-{number}"
        folder.mkdir()
        (folder / "name").write_text(self.name + "\n")
        reply = lease.allocate()
        if problem := reply.get("failed"):
            return record_failure(folder, problem)
        allocation = Allocation.from_reply(reply)
        try:
            (folder / "allocation.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
            with TemporaryDirectory(dir=folder, prefix="connection-") as connection:
                bed = make_bed(Path(connection), identity, allocation)
                return exercise_group(lease, bed, folder, assignment)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return record_failure(folder, str(error))
        finally:
            if lease.request(f"retire {allocation.control.number} {allocation.label}") != "retired":
                raise BookingLost(f"The booking did not confirm retirement for {self.name}.")


def record_failure(folder: Path, problem: str) -> int:
    (folder / "setup-error.txt").write_text(problem + "\n")
    return 1


def exercise_group(lease: Booking, bed: Bed, folder: Path, assignment: Path) -> int:
    command = [
        "./scripts/setup-bed-tests",
        "--",
        "uv",
        "run",
        "pytest",
        "-p",
        "no:cacheprovider",
        f"@{assignment}",
        "-v",
        "-x",
        "--durations=0",
        "--tb=short",
    ]
    env = dict(os.environ) | bed.environment() | {"LAUNCHPLANE_NIGHTLY_REPORTS": "1"}
    try:
        with (folder / "pytest.log").open("w") as stream:
            return run_while_booked(
                lease.lock,
                command,
                env=env,
                output=stream.fileno(),
                heartbeat=True,
                cancelled=lease.cancelled,
            )
    finally:
        if lease.lock.poll() is None and not lease.cancelled.is_set():
            capture_guest_status(lease, bed, folder)


def make_template(lease: Booking, identity: Path, output: Path) -> None:
    allocation = Allocation.from_reply(lease.request("seed"))
    (output / "template.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
    with TemporaryDirectory(dir=output, prefix="template-connection-") as connection:
        bed = make_bed(Path(connection), identity, allocation)
        with (output / "template.log").open("w") as log:
            result = run_while_booked(
                lease.lock,
                [sys.executable, "-m", "tests.bed_seed"],
                output=log.fileno(),
                env=dict(os.environ) | bed.environment(),
                heartbeat=True,
            )
    if result or lease.request("seal") != "sealed":
        raise RuntimeError(f"Could not prepare the run's image template. See {output / 'template.log'}.")


def run_one(lease: Booking, identity: Path, output: Path, number: int, group: Group) -> bool:
    sys.stderr.write(f"Bed group {number}: {group.name}\n")
    status = group.run(lease, identity, output, number)
    if status:
        sys.stderr.write(f"Bed group {number} failed with exit {status}. See {output / f'group-{number}'}.\n")
    return status == 0


def run_queue(lease: Booking, identity: Path, output: Path, groups: list[Group], workers: int) -> bool:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(run_one, lease, identity, output, number, group) for number, group in enumerate(groups, start=1)]
        try:
            outcomes = [job.result() for job in as_completed(jobs)]
        except BaseException:
            lease.cancelled.set()
            for job in jobs:
                job.cancel()
            raise
    return all(outcomes)


def run_groups(host: str, identity: Path, output: Path, groups: list[Group], *, full: bool = False) -> bool:
    output.mkdir(mode=0o700)
    start = time.monotonic()
    with booking(host) as lock:
        lease = Booking(lock)
        if full:
            make_template(lease, identity, output)
            sys.stderr.write(f"Image template ready after {time.monotonic() - start:.1f} seconds.\n")
        passed = run_queue(lease, identity, output, groups, ACTIVE_PAIRS if full else 1)
    sys.stderr.write(f"Bed setup, tests and verified retirement took {time.monotonic() - start:.1f} seconds.\n")
    return passed


def historical_durations(path: Path | None) -> dict[str, float]:
    readings: dict[str, float] = {}
    if path is None or not path.is_file():
        return readings
    for line in path.read_text().splitlines():
        if match := re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)s\s+(?:setup|call|teardown)\s+(.+?)\s*", line):
            seconds, node = match.groups()
            readings[node] = readings.get(node, 0.0) + float(seconds)
    return readings


def estimated_duration(group: Group, durations: dict[str, float]) -> float:
    return sum(durations.get(case, 30.0) for case in group.cases)


def longest_first(groups: Iterable[Group], durations: dict[str, float]) -> list[Group]:
    return sorted(groups, key=lambda group: -estimated_duration(group, durations))


def qualification_groups(groups: list[Group], durations: dict[str, float]) -> list[Group]:
    isolated: list[Group] = []
    assignment: dict[str, int] = {}
    loads = [0.0, 0.0]
    for group in longest_first(groups, durations):
        if "::" in group.name:
            isolated.append(group)
            continue
        slot = loads.index(min(loads))
        assignment[group.name] = slot
        loads[slot] += estimated_duration(group, durations)

    batches: list[list[str]] = [[] for _ in loads]
    for group in groups:
        if group.name in assignment:
            batches[assignment[group.name]].extend(group.cases)

    ordinary = (Group(f"ordinary batch {number}", cases) for number, cases in enumerate(batches, start=1) if cases)
    return longest_first([*ordinary, *isolated], durations)


def save_durations(output: Path) -> None:
    with (output / "durations.txt").open("w") as stream:
        for report in sorted(output.glob("bed-*.jsonl")):
            with report.open() as events:
                for line in events:
                    entry: dict[str, Any] = json.loads(line)
                    if entry["$report_type"] == "TestReport":
                        stream.write(f"{entry['duration']:.2f}s {entry['when']} {entry['nodeid']}\n")


def write_receipt(output: Path, collection: dict[str, list[str]], revision: str, run: str, group_count: int) -> None:
    receipt = nightly_receipt(output, collection, revision, run, bed_modules(Path.cwd(), revision), group_count)
    backups = {node for node in collection if node.partition("::")[0] == BACKUP_MODULE}
    if not backups or not backups <= set(receipt["passed"]):
        raise ValueError("Every collected backup case must pass.")
    try:
        save_durations(output)
    except OSError as error:
        sys.stderr.write(f"Could not save group timings: {error}\n")
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


def recover(host: str, pair: Pair, *, template: bool) -> None:
    verb = "retire-seed" if template else "retire"
    with booking(host) as lock:
        if exchange(lock, f"{verb} {pair.control} {pair.label}") != "retired":
            raise BookingLost("Could not verify retirement.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run each test group on its own throwaway pair under one host booking.")
    parser.add_argument("host")
    parser.add_argument("identity", type=Path, nargs="?")
    parser.add_argument("collection", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--group", action="append", help="Run a named group without producing a qualification receipt.")
    mode.add_argument("--qualify", nargs=2, metavar=("REVISION", "RUN"))
    mode.add_argument("--retire", nargs=2, metavar=("BED_NUMBER", "ALLOCATION_ID"))
    mode.add_argument("--retire-template", nargs=2, metavar=("BED_NUMBER", "ALLOCATION_ID"))
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--durations", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, interrupted)
    try:
        if recovery := args.retire or args.retire_template:
            number, label = recovery
            recover(args.host, Pair(int(number), label), template=bool(args.retire_template))
            return 0
        if not (args.identity and args.collection and args.output):
            parser.error("Provide the identity path, collected cases and output directory.")
        collection: dict[str, list[str]] = json.loads(args.collection.read_text(), object_pairs_hook=unique_fields)
        planned = read_group_plan(collection, args.collection)
        names = args.group or list(planned)
        if len(set(names)) != len(names) or set(names) - planned.keys() or not names:
            parser.error("Choose distinct groups named by the full bed collection.")
        groups = [Group(name, planned[name]) for name in names]
        if args.qualify:
            groups = qualification_groups(groups, historical_durations(args.durations))
        elif args.reverse:
            groups.reverse()
        if not run_groups(args.host, args.identity, args.output, groups, full=bool(args.qualify)):
            return 1
        if args.qualify:
            revision, run = args.qualify
            write_receipt(args.output, collection, revision, run, len(groups))
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
