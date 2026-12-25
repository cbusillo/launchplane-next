import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import FrameType
from typing import Any

from deploy.odoo.production.bed_pass import bed_modules, unique_fields
from tests.backup_fixture import Bed, allocated_control_url
from tests.bed_dns import write_guest_wrapper
from tests.bed_host import Guest
from tests.bed_job import JobLost, host_job, run_during_job
from tests.nightly_results import has_case_started, nightly_receipt, read_group_plan, shard_results
from tests.release_evidence import recorded_results

PAIR_READY_SECONDS = 30
QUALIFYING_WORKERS = 2
ROOM_CHECK_SECONDS = 15
ROOM_NOTICE_SECONDS = 300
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
class Job:
    connection: subprocess.Popen[str]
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
                return exchange(self.connection, command)
            except OSError as error:
                raise JobLost(f"Lost the test server job on the host during {command}.") from error

    def when_room(self, command: str) -> dict[str, Any] | None:
        with self.allocator:
            notice_at = time.monotonic()
            while not self.cancelled.is_set():
                if self.failed.is_set():
                    return None
                reply: dict[str, Any] = self.request(command)
                if not (reason := reply.get("busy")):
                    return reply
                if time.monotonic() >= notice_at:
                    sys.stderr.write(f"Waiting for room: {reason}\n")
                    notice_at = time.monotonic() + ROOM_NOTICE_SECONDS
                self.cancelled.wait(ROOM_CHECK_SECONDS)
            raise JobLost("The bed run stopped while waiting for room on the host.")


def exchange(connection: subprocess.Popen[str], command: str) -> Any:  # noqa: ANN401 the remote reply depends on the action
    assert connection.stdin is not None and connection.stdout is not None
    if connection.poll() is not None:
        raise RuntimeError(f"Lost the test server job on the host before {command}.")
    connection.stdin.write(command + "\n")
    connection.stdin.flush()
    if not (reply := connection.stdout.readline()):
        raise RuntimeError(f"The test server job on the host ended during {command}.")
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


def capture_guest_status(job: Job, bed: Bed, folder: Path) -> None:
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
                run_during_job(job.connection, [helper, command], output=stream.fileno(), timeout=40, cancelled=job.cancelled)
        except (OSError, subprocess.TimeoutExpired) as error:
            sys.stderr.write(f"Could not capture {role} guest diagnostics in {folder}: {error}\n")


@dataclass(frozen=True)
class Group:
    name: str
    cases: list[str]

    def run(self, job: Job, identity: Path, output: Path, number: int) -> int:
        assignment = output / f"bed-{number}.args"
        assignment.write_text("\n".join(self.cases) + "\n")
        folder = output / f"group-{number}"
        folder.mkdir()
        (folder / "name").write_text(self.name + "\n")
        status = run_attempt(job, identity, folder, assignment, number)
        if status is None:
            return 1
        if not status or has_case_started(assignment):
            return status
        if job.failed.is_set():
            sys.stderr.write(f"Bed group {number} failed before its first test. Run already failed. See {folder}.\n")
            return status

        first = folder.with_name(f"{folder.name}-first-attempt")
        folder.rename(first)
        report = assignment.with_suffix(".jsonl")
        if report.exists():
            report.rename(first / report.name)
        folder.mkdir()
        (folder / "name").write_text(self.name + "\n")
        status = run_attempt(job, identity, folder, assignment, number, previous=first)
        return status if status is not None else 1


def run_attempt(
    job: Job, identity: Path, folder: Path, assignment: Path, number: int, *, previous: Path | None = None
) -> int | None:
    reply = job.when_room("allocate")
    if reply is None:
        sys.stderr.write(f"Bed group {number} did not start because the run already failed. See {previous or folder}.\n")
        return None
    if problem := reply.get("failed"):
        status = record_failure(folder, problem)
        if previous is not None:
            job.fail_group(number, status, folder, started=False)
        return status

    allocation = Allocation.from_reply(reply)
    try:
        (folder / "allocation.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
        if job.failed.is_set():
            sys.stderr.write(f"Bed group {number} will retire its unused pair because the run already failed. See {folder}.\n")
            return None
        if previous is not None:
            sys.stderr.write(f"Bed group {number} failed before its first test. Retrying on one fresh pair. See {previous}.\n")
        return exercise_allocation(job, identity, allocation, folder, assignment, number, final=previous is not None)
    finally:
        if job.request(f"retire {allocation.control.number} {allocation.label}") != "retired":
            raise JobLost(f"The host did not confirm retirement for group {number}.")


def exercise_allocation(
    job: Job, identity: Path, allocation: Allocation, folder: Path, assignment: Path, number: int, *, final: bool
) -> int:
    with TemporaryDirectory(dir=folder, prefix="connection-") as connection:
        bed = None
        reachable = False
        try:
            bed = make_bed(Path(connection), identity, allocation)
            wait_for_pair(job, bed, folder / "pytest.log")
            reachable = True
            status = exercise_group(job, bed, folder, assignment)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            status = record_failure(folder, str(error))
        started = has_case_started(assignment)
        if status and (final or started):
            job.fail_group(number, status, folder, started=started)
            if started:
                try:
                    shard_results(assignment)
                except ValueError as error:
                    sys.stderr.write(f"Studio group {number}: {error}\n")
        if reachable and bed is not None and job.connection.poll() is None and not job.cancelled.is_set():
            capture_guest_status(job, bed, folder)
        return status


def wait_for_pair(job: Job, bed: Bed, log: Path) -> None:
    deadline = time.monotonic() + PAIR_READY_SECONDS
    with log.open("w") as stream:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                if (
                    run_during_job(
                        job.connection,
                        [sys.executable, "-m", "tests.backup_fixture"],
                        env=dict(os.environ) | bed.environment(),
                        output=stream.fileno(),
                        timeout=remaining,
                        cancelled=job.cancelled,
                    )
                    == 0
                ):
                    return
            except subprocess.TimeoutExpired:
                break
            if job.cancelled.wait(1):
                raise JobLost("The bed run stopped while waiting for the new pair.")
    raise TimeoutError(f"Bed {bed.number} did not prove both allocated guests over SSH from the runner in time.")


def record_failure(folder: Path, problem: str) -> int:
    try:
        (folder / "setup-error.txt").write_text(problem + "\n")
    except OSError as error:
        sys.stderr.write(f"{folder}: {problem}. Could not record the setup failure: {error}.\n")
    return 1


def exercise_group(job: Job, bed: Bed, folder: Path, assignment: Path) -> int:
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
        return run_during_job(
            job.connection,
            command,
            env=env,
            output=stream.fileno(),
            cancelled=job.cancelled,
        )


def make_template(job: Job, identity: Path, output: Path) -> None:
    reply = job.when_room("seed")
    if reply is None:
        raise RuntimeError("The run failed before its image template was made.")
    allocation = Allocation.from_reply(reply)
    (output / "template.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
    with TemporaryDirectory(dir=output, prefix="template-connection-") as connection:
        bed = make_bed(Path(connection), identity, allocation)
        log_path = output / "template.log"
        try:
            wait_for_pair(job, bed, log_path)
        except TimeoutError as error:
            raise RuntimeError(f"Could not reach the run's image template. See {log_path}.") from error
        with log_path.open("a") as log:
            result = run_during_job(
                job.connection,
                [sys.executable, "-m", "tests.bed_seed"],
                output=log.fileno(),
                env=dict(os.environ) | bed.environment(),
            )
    if result or job.request("seal") != "sealed":
        raise RuntimeError(f"Could not prepare the run's image template. See {output / 'template.log'}.")


def run_one(job: Job, identity: Path, output: Path, number: int, group: Group) -> bool:
    if job.failed.is_set():
        return False
    sys.stderr.write(f"Bed group {number}: {group.name}\n")
    try:
        return group.run(job, identity, output, number) == 0
    except OSError as error:
        job.failed.set()
        sys.stderr.write(f"Bed group {number} could not preserve local evidence: {error}. No new groups will start.\n")
        return False


def run_queue(job: Job, identity: Path, output: Path, groups: list[Group], workers: int) -> bool:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        runs = [pool.submit(run_one, job, identity, output, number, group) for number, group in enumerate(groups, start=1)]
        try:
            outcomes = [run.result() for run in as_completed(runs)]
        except BaseException:
            job.cancelled.set()
            for run in runs:
                run.cancel()
            raise
    return all(outcomes)


def run_groups(host: str, identity: Path, output: Path, groups: list[Group], *, full: bool = False) -> bool:
    output.mkdir(mode=0o700)
    start = time.monotonic()
    with host_job(host) as connection:
        job = Job(connection)
        if full:
            make_template(job, identity, output)
            sys.stderr.write(f"Image template ready after {time.monotonic() - start:.1f} seconds.\n")
        passed = run_queue(job, identity, output, groups, QUALIFYING_WORKERS if full else 1)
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


def write_receipt(
    output: Path, collection: dict[str, list[str]], revision: str, run: str, group_count: int, github: dict[str, str | None]
) -> None:
    receipt = nightly_receipt(output, collection, revision, run, bed_modules(Path.cwd(), revision), group_count, github=github)
    backups = {node for node in collection if node.partition("::")[0] == BACKUP_MODULE}
    if not backups or not backups <= set(receipt["passed"]):
        raise ValueError("Every collected backup case must pass.")
    try:
        save_durations(output)
    except OSError as error:
        sys.stderr.write(f"Could not save group timings: {error}\n")
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")


def qualify(args: argparse.Namespace, groups: list[Group], collection: dict[str, list[str]]) -> bool:
    revision, run = args.qualify
    assignment = {group.name: group.cases for group in groups}
    github = recorded_results(args.github_results, revision, collection, assignment) if args.github_results else {}
    server = [
        Group(group.name, remaining) for group in groups if (remaining := [node for node in group.cases if node not in github])
    ]
    planned = qualification_groups(server, historical_durations(args.durations))
    if not run_groups(args.host, args.identity, args.output, planned, full=True):
        return False
    write_receipt(args.output, collection, revision, run, len(planned), github)
    return True


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


def retire_dead_jobs(host: str) -> None:
    with host_job(host) as connection:
        reply = Job(connection).when_room("retire-dead")
    if reply is None or reply["left"]:
        raise RuntimeError("\n".join(reply["left"]) if reply else "Could not look for servers left by dead jobs.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run each test group on its own throwaway pair when the host has room.")
    parser.add_argument("host")
    parser.add_argument("identity", type=Path, nargs="?")
    parser.add_argument("collection", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--group", action="append", help="Run a named group without producing a qualification receipt.")
    mode.add_argument("--qualify", nargs=2, metavar=("REVISION", "RUN"))
    mode.add_argument("--retire-dead", action="store_true", help="Remove the test servers of jobs that are gone.")
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--durations", type=Path)
    parser.add_argument("--github-results", type=Path, help="Use the verified GitHub results for this commit.")
    args = parser.parse_args()
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, interrupted)
    try:
        if args.retire_dead:
            retire_dead_jobs(args.host)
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
            return 0 if qualify(args, groups, collection) else 1
        if args.reverse:
            groups.reverse()
        return 0 if run_groups(args.host, args.identity, args.output, groups) else 1
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
