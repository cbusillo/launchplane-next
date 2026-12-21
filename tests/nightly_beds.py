import argparse
import json
import os
import re
import signal
import subprocess
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType
from typing import Any

from deploy.odoo.production.bed_pass import bed_modules, unique_fields
from tests.backup_fixture import Bed, allocated_control_url
from tests.bed_booking import BookingLost, book_beds, run_while_booked
from tests.bed_dns import write_guest_wrapper
from tests.bed_host import Guest, Pair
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


def capture_guest_status(lock: subprocess.Popen[str], bed: Bed, folder: Path) -> None:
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
                run_while_booked(lock, [helper, command], output=stream.fileno(), heartbeat=True, timeout=40)
            except (OSError, subprocess.TimeoutExpired) as error:
                stream.write(f"Guest diagnostics did not complete: {error}\n")


@dataclass(frozen=True)
class Group:
    name: str
    cases: list[str]

    def run(self, lock: subprocess.Popen[str], identity: Path, output: Path, number: int) -> int:
        assignment = output / f"bed-{number}.args"
        assignment.write_text("\n".join(self.cases) + "\n")
        folder = output / f"group-{number}"
        folder.mkdir()
        (folder / "name").write_text(self.name + "\n")
        reply = exchange(lock, "allocate")
        if problem := reply.get("failed"):
            return record_failure(folder, problem)
        try:
            allocation = Allocation.from_reply(reply)
            (folder / "allocation.json").write_text(json.dumps({"number": allocation.control.number, "label": allocation.label}))
            with TemporaryDirectory(dir=folder, prefix="connection-") as connection:
                bed = make_bed(Path(connection), identity, allocation)
                return exercise_group(lock, bed, folder, assignment)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return record_failure(folder, str(error))
        finally:
            if exchange(lock, "retire") != "retired":
                raise BookingLost(f"The booking did not confirm retirement for {self.name}.")


def record_failure(folder: Path, problem: str) -> int:
    (folder / "setup-error.txt").write_text(problem + "\n")
    return 1


def exercise_group(lock: subprocess.Popen[str], bed: Bed, folder: Path, assignment: Path) -> int:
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
            return run_while_booked(lock, command, env=env, output=stream.fileno(), heartbeat=True)
    finally:
        if lock.poll() is None:
            capture_guest_status(lock, bed, folder)


def run_groups(host: str, identity: Path, output: Path, groups: list[Group]) -> bool:
    output.mkdir(mode=0o700)
    passed = True
    with booking(host) as lock:
        for number, group in enumerate(groups, start=1):
            sys.stderr.write(f"Bed group {number}: {group.name}\n")
            status = group.run(lock, identity, output, number)
            if status:
                sys.stderr.write(f"Bed group {number} failed with exit {status}. See {output / f'group-{number}'}.\n")
                passed = False
    return passed


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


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
    parser.add_argument("--reverse", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, interrupted)
    try:
        if args.retire:
            number, label = args.retire
            pair = Pair(int(number), label)
            with booking(args.host) as lock:
                if exchange(lock, f"retire {pair.control} {pair.label}") != "retired":
                    raise BookingLost("Could not verify retirement.")
            return 0
        if not (args.identity and args.collection and args.output):
            parser.error("Provide the identity path, collected cases and output directory.")
        collection: dict[str, list[str]] = json.loads(args.collection.read_text(), object_pairs_hook=unique_fields)
        planned = read_group_plan(collection, args.collection)
        names = args.group or list(planned)
        if len(set(names)) != len(names) or set(names) - planned.keys() or not names:
            parser.error("Choose distinct groups named by the full bed collection.")
        groups = [Group(name, planned[name]) for name in (reversed(names) if args.reverse else names)]
        if not run_groups(args.host, args.identity, args.output, groups):
            return 1
        if args.qualify:
            revision, run = args.qualify
            receipt = nightly_receipt(args.output, collection, revision, run, bed_modules(Path.cwd(), revision), len(groups))
            backups = {node for node in collection if node.partition("::")[0] == BACKUP_MODULE}
            if not backups or not backups <= set(receipt["passed"]):
                raise ValueError("Every collected backup case must pass.")
            sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
