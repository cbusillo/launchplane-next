import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import FrameType
from typing import Any

from deploy.odoo.production.bed_pass import bed_modules, unique_fields
from launchplane.git_host import GitHostError
from tests.backup_fixture import Bed, allocated_control_url
from tests.bed_booking import BookingLost, hold_beds, run_while_booked
from tests.bed_dns import write_guest_wrapper
from tests.bed_host import ACTIVE_PAIRS, Guest
from tests.hosted_bed_plan import read_hosted_plan
from tests.merged_pass import without_dns
from tests.nightly_results import has_case_started, nightly_receipt, read_group_plan, shard_results
from tests.release_evidence import DNS_MODULE, GitHubHalf

PAIR_READY_SECONDS = 30
SHARED_PAIRS = 5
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
    failed: Event = field(default_factory=Event)

    def fail_group(self, number: int, status: int, folder: Path, *, started: bool) -> None:
        self.failed.set()
        phase = "after a test started" if started else "before any test started"
        setup_error = folder / "setup-error.txt"
        reason = setup_error.read_text().partition("\n")[0] if setup_error.exists() else f"exit {status}"
        sys.stderr.write(f"Bed group {number} failed {phase}: {reason}. No new groups will start. See {folder}.\n")

    def request(self, command: str) -> Any:  # noqa: ANN401 the reply depends on the operation
        with self.wire:
            try:
                return exchange(self.lock, command)
            except OSError as error:
                raise BookingLost(f"Lost the throwaway bed booking during {command}.") from error

    def allocate(self) -> dict[str, Any] | None:
        with self.allocator:
            waiting = False
            while not self.cancelled.is_set():
                if self.failed.is_set():
                    return None
                reply: dict[str, Any] = self.request("allocate")
                if not (reason := reply.get("busy")):
                    return reply
                if not waiting:
                    sys.stderr.write(f"Waiting to allocate the next bed: {reason}\n")
                    waiting = True
                self.cancelled.wait(5)
            raise BookingLost("The bed run stopped before allocating the next group.")


@contextmanager
def booking(pool: Path, identity: Path) -> Generator[subprocess.Popen[str]]:
    command = [sys.executable, "-m", "tests.bed_host", str(pool), str(identity)]
    with hold_beds(command, f"Could not book the test servers described in {pool}.", release=300) as lock:
        yield lock
    if lock.returncode != 0:
        raise RuntimeError("The throwaway bed booking did not finish cleanly.")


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
        try:
            with (folder / f"{role}-services.log").open("w") as stream:
                run_while_booked(
                    lease.lock, [helper, command], output=stream.fileno(), heartbeat=True, timeout=40, cancelled=lease.cancelled
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            sys.stderr.write(f"Could not capture {role} guest diagnostics in {folder}: {error}\n")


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
        status = run_attempt(lease, identity, folder, assignment, number)
        if status is None:
            return 1
        if not status or has_case_started(assignment):
            return status
        if lease.failed.is_set():
            sys.stderr.write(f"Bed group {number} failed before its first test. Run already failed. See {folder}.\n")
            return status

        first = folder.with_name(f"{folder.name}-first-attempt")
        folder.rename(first)
        report = assignment.with_suffix(".jsonl")
        if report.exists():
            report.rename(first / report.name)
        folder.mkdir()
        (folder / "name").write_text(self.name + "\n")
        status = run_attempt(lease, identity, folder, assignment, number, previous=first)
        return status if status is not None else 1


def run_attempt(
    lease: Booking, identity: Path, folder: Path, assignment: Path, number: int, *, previous: Path | None = None
) -> int | None:
    reply = lease.allocate()
    if reply is None:
        sys.stderr.write(f"Bed group {number} did not start because the run already failed. See {previous or folder}.\n")
        return None
    if problem := reply.get("failed"):
        status = record_failure(folder, problem)
        if previous is not None:
            lease.fail_group(number, status, folder, started=False)
        return status

    allocation = Allocation.from_reply(reply)
    try:
        (folder / "allocation.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
        if lease.failed.is_set():
            sys.stderr.write(f"Bed group {number} will retire its unused pair because the run already failed. See {folder}.\n")
            return None
        if previous is not None:
            sys.stderr.write(f"Bed group {number} failed before its first test. Retrying on one fresh pair. See {previous}.\n")
        return exercise_allocation(lease, identity, allocation, folder, assignment, number, final=previous is not None)
    finally:
        if lease.request(f"retire {allocation.control.number} {allocation.label}") != "retired":
            raise BookingLost(f"The booking did not confirm retirement for group {number}.")


def exercise_allocation(
    lease: Booking, identity: Path, allocation: Allocation, folder: Path, assignment: Path, number: int, *, final: bool
) -> int:
    with TemporaryDirectory(dir=folder, prefix="connection-") as connection:
        bed = None
        reachable = False
        try:
            bed = make_bed(Path(connection), identity, allocation)
            wait_for_pair(lease, bed, folder / "pytest.log")
            reachable = True
            status = exercise_group(lease, bed, folder, assignment)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            status = record_failure(folder, str(error))
        started = has_case_started(assignment)
        if status and (final or started):
            lease.fail_group(number, status, folder, started=started)
            if started:
                try:
                    shard_results(assignment)
                except ValueError as error:
                    sys.stderr.write(f"Studio group {number}: {error}\n")
        if reachable and bed is not None and lease.lock.poll() is None and not lease.cancelled.is_set():
            capture_guest_status(lease, bed, folder)
        return status


def wait_for_pair(lease: Booking, bed: Bed, log: Path) -> None:
    deadline = time.monotonic() + PAIR_READY_SECONDS
    with log.open("w") as stream:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                if (
                    run_while_booked(
                        lease.lock,
                        [sys.executable, "-m", "tests.backup_fixture"],
                        env=dict(os.environ) | bed.environment(),
                        output=stream.fileno(),
                        heartbeat=True,
                        timeout=remaining,
                        cancelled=lease.cancelled,
                    )
                    == 0
                ):
                    return
            except subprocess.TimeoutExpired:
                break
            if lease.cancelled.wait(1):
                raise BookingLost("The bed run stopped while waiting for the new pair.")
    raise TimeoutError(f"Bed {bed.number} did not prove both allocated guests over SSH from the runner in time.")


def record_failure(folder: Path, problem: str) -> int:
    try:
        (folder / "setup-error.txt").write_text(problem + "\n")
    except OSError as error:
        sys.stderr.write(f"{folder}: {problem}. Could not record the setup failure: {error}.\n")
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
    with (folder / "pytest.log").open("a") as stream:
        return run_while_booked(
            lease.lock,
            command,
            env=env,
            output=stream.fileno(),
            heartbeat=True,
            cancelled=lease.cancelled,
        )


def make_template(lease: Booking, identity: Path, output: Path) -> None:
    allocation = Allocation.from_reply(lease.request("seed"))
    (output / "template.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
    with TemporaryDirectory(dir=output, prefix="template-connection-") as connection:
        bed = make_bed(Path(connection), identity, allocation)
        log_path = output / "template.log"
        try:
            wait_for_pair(lease, bed, log_path)
        except TimeoutError as error:
            raise RuntimeError(f"Could not reach the run's image template. See {log_path}.") from error
        with log_path.open("a") as log:
            result = run_while_booked(
                lease.lock,
                [sys.executable, "-m", "tests.bed_seed"],
                output=log.fileno(),
                env=dict(os.environ) | bed.environment(),
                heartbeat=True,
                cancelled=lease.cancelled,
            )
    if result or lease.request("seal") != "sealed":
        raise RuntimeError(f"Could not prepare the run's image template. See {output / 'template.log'}.")


def run_one(lease: Booking, identity: Path, output: Path, number: int, group: Group) -> bool:
    if lease.failed.is_set():
        return False
    sys.stderr.write(f"Bed group {number}: {group.name}\n")
    try:
        return group.run(lease, identity, output, number) == 0
    except OSError as error:
        lease.failed.set()
        sys.stderr.write(f"Bed group {number} could not preserve local evidence: {error}. No new groups will start.\n")
        return False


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


def run_groups(
    pool: Path, identity: Path, output: Path, groups: list[Group], *, workers: int = 1, cancelled: Event | None = None
) -> bool:
    output.mkdir(mode=0o700)
    start = time.monotonic()
    with booking(pool, identity) as lock:
        lease = Booking(lock, cancelled=cancelled or Event())
        make_template(lease, identity, output)
        sys.stderr.write(f"Image template ready after {time.monotonic() - start:.1f} seconds.\n")
        passed = run_queue(lease, identity, output, groups, workers)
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
    loads = [0.0] * SHARED_PAIRS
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


def write_receipt(
    output: Path,
    collection: dict[str, list[str]],
    revision: str,
    run: str,
    group_count: int,
    github: dict[str, str | None],
    *,
    early: bool,
) -> None:
    modules = [module for module in bed_modules(Path.cwd(), revision) if not (early and module == DNS_MODULE)]
    receipt = nightly_receipt(output, collection, revision, run, modules, group_count, github=github)
    backups = {node for node in collection if node.partition("::")[0] == BACKUP_MODULE}
    if not backups or not backups <= set(receipt["passed"]):
        raise ValueError("Every collected backup case must pass.")
    try:
        save_durations(output)
    except OSError as error:
        sys.stderr.write(f"Could not save group timings: {error}\n")
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")


def run_beside_github(github: GitHubHalf, run_studio: Callable[[Event], bool]) -> bool:
    cancelled = Event()

    def watch() -> None:
        try:
            github.watch(cancelled)
        except BaseException:
            if not cancelled.is_set():
                sys.stderr.write("GitHub's half failed. Stopping the test servers.\n")
            cancelled.set()
            raise

    with ThreadPoolExecutor(max_workers=1) as pool:
        watching = pool.submit(watch)
        try:
            passed = run_studio(cancelled)
            if passed or watching.done():
                watching.result()
            return passed
        except RuntimeError as error:
            if watching.done() and (cause := watching.exception()):
                raise RuntimeError(f"{error} {cause}") from None
            raise
        finally:
            cancelled.set()


def qualify(args: argparse.Namespace, groups: list[Group], collection: dict[str, list[str]]) -> bool:
    revision, run = args.qualify
    hosted = read_hosted_plan(args.collection) if args.github_reader else {}
    github = GitHubHalf(revision, collection, hosted, args.github_reader, early=args.early) if args.github_reader else None
    elsewhere = github.cases if github else set[str]()
    server = [
        Group(group.name, remaining) for group in groups if (remaining := [node for node in group.cases if node not in elsewhere])
    ]
    planned = qualification_groups(server, historical_durations(args.durations))

    def run_studio(cancelled: Event) -> bool:
        return run_groups(args.pool, args.identity, args.output, planned, workers=ACTIVE_PAIRS, cancelled=cancelled)

    if not (run_beside_github(github, run_studio) if github else run_studio(Event())):
        return False
    results: dict[str, str | None] = {}
    if github and args.early:
        collection, results = without_dns(collection), github.keep_asking(github.reports, Event())
    elif github:
        results, build = github.keep_asking(github.verify, Event())
        (args.output / "image.txt").write_text(f"{build.run} {build.attempt} {build.image}\n")
    write_receipt(args.output, collection, revision, run, len(planned), results, early=args.early)
    return True


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run each test group on its own throwaway pair under one host booking.")
    parser.add_argument("pool", type=Path, help="Settings of the Proxmox pool that holds the throwaway pairs.")
    parser.add_argument("identity", type=Path)
    parser.add_argument("collection", type=Path)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--group", action="append", help="Run a named group without producing a qualification receipt.")
    mode.add_argument("--qualify", nargs=2, metavar=("REVISION", "RUN"))
    parser.add_argument("--early", action="store_true", help="The commit is a pull request's head. Leave the DNS cases to main.")
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--durations", type=Path)
    parser.add_argument("--github-reader", type=Path, help="Count the cases GitHub runs for this commit, read with this client.")
    args = parser.parse_args()
    if args.early and not (args.qualify and args.github_reader):
        parser.error("--early needs --qualify and --github-reader.")
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, interrupted)
    try:
        collection: dict[str, list[str]] = json.loads(args.collection.read_text(), object_pairs_hook=unique_fields)
        planned = read_group_plan(collection, args.collection)
        names = args.group or list(planned)
        if len(set(names)) != len(names) or set(names) - planned.keys() or not names:
            parser.error("Choose distinct groups named by the full bed collection.")
        groups = [Group(name, planned[name]) for name in names]
        if args.qualify:
            return 0 if qualify(args, groups, collection) else 1
        if args.reverse:
            groups.reverse()
        return 0 if run_groups(args.pool, args.identity, args.output, groups) else 1
    except (GitHostError, RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
