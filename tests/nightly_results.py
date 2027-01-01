import json
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from deploy.odoo.production.bed_pass import BedPass, bed_modules, check_pass, unique_fields
from tests.backup_fixture import MANAGED_BED
from tests.hosted_bed_plan import hosted_groups, hosted_plan_file

PASS = [("setup", "passed"), ("call", "passed"), ("teardown", "passed")]
SKIPS = [
    [("setup", "skipped"), ("teardown", "passed")],
    [("setup", "passed"), ("call", "skipped"), ("teardown", "passed")],
]


def shard_report_args(command: list[str], *, enabled: bool) -> list[str]:
    if not enabled:
        return command
    shards = [Path(arg[1:]) for arg in command if arg.startswith("@")]
    if len(shards) != 1:
        raise ValueError("The nightly pytest command must name one shard argument file.")
    return [*command, f"--report-log={shards[0].with_suffix('.jsonl')}"]


def case_start_file(shard: Path) -> Path:
    return shard.with_suffix(".started")


def has_case_started(shard: Path) -> bool:
    try:
        case_start_file(shard).stat()
    except FileNotFoundError:
        return False
    return True


def group_plan_file(collection: Path) -> Path:
    return collection.with_suffix(".groups.json")


def read_group_plan(collection: dict[str, list[str]], path: Path) -> dict[str, list[str]]:
    planned: dict[str, list[str]] = json.loads(group_plan_file(path).read_text(), object_pairs_hook=unique_fields)
    if Counter(case for group in planned.values() for case in group) != Counter(collection.keys()):
        raise ValueError("Bed groups must account for every independently collected case exactly once.")
    return planned


class FullCollection:
    cases: dict[str, list[str]]
    groups: dict[str, list[str]]
    hosted: dict[str, list[str]]

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.cases = {
            item.nodeid: sorted(
                {mark.kwargs["reason"] for mark in item.iter_markers("skipif") if mark.kwargs.get("optional_bed_fixture")}
            )
            for item in session.items
        }
        if len(self.cases) != len(session.items):
            raise ValueError("The full bed collection contains duplicate cases.")
        self.groups = {}
        for item in session.items:
            node = item.nodeid
            module = node.partition("::")[0]
            isolated = item.get_closest_marker("isolated_bed")
            shared = isolated and isolated.kwargs.get("shared_as")
            if isolated:
                name = f"{module}::{shared}" if shared else node.partition("[")[0]
            else:
                name = node.replace("::", " ", 1) if item.get_closest_marker("independent") else module
            self.groups.setdefault(name, []).append(node)
        on_studio = {item.nodeid for item in session.items if item.get_closest_marker("studio_only")}
        self.hosted = hosted_groups(self.groups, on_studio)


def case_result(node: str, reports: list[tuple[str, str]], skipped: dict[str, str], source: str) -> str | None:
    if reports == PASS:
        return None
    if reports in SKIPS and node in skipped:
        return skipped[node]
    raise ValueError(f"{source}: {node!r} did not pass or report an allowed skip: {reports}")


def report_results(lines: Iterable[str], expected: Iterable[str], source: str) -> dict[str, str | None]:
    phases: dict[str, list[tuple[str, str]]] = defaultdict(list)
    skipped: dict[str, str] = {}
    exit_status: int | None = None
    for line in lines:
        report: dict[str, Any] = json.loads(line, object_pairs_hook=unique_fields)
        if report["$report_type"] == "TestReport":
            node = report["nodeid"]
            if exit_status is not None:
                raise ValueError(f"{node!r} was reported after the session finished.")
            outcome = "xfail" if "wasxfail" in report else report["outcome"]
            phases[node].append((report["when"], outcome))
            if outcome == "skipped" and (reason := report["longrepr"]):
                skipped[node] = reason[2].removeprefix("Skipped: ")
        elif report["$report_type"] == "SessionFinish":
            status = report["exitstatus"]
            if exit_status is not None or type(status) is not int:
                raise ValueError("Expected one valid pytest session exit status.")
            exit_status = status
    assigned = set(expected)
    if unexpected := phases.keys() - assigned:
        raise ValueError(f"Unexpected cases: {sorted(unexpected)}.")
    results = {node: case_result(node, reports, skipped, source) for node, reports in phases.items()}
    if not assigned or assigned != results.keys():
        raise ValueError(f"The report did not complete every assigned case. Missing: {sorted(assigned - results.keys())}.")
    if exit_status != 0:
        raise ValueError(f"Pytest did not finish successfully (exit: {exit_status}).")
    return results


def shard_results(shard: Path) -> dict[str, str | None]:
    try:
        expected = shard.read_text().splitlines()
        if repeated := [node for node, count in Counter(expected).items() if count != 1]:
            raise ValueError(f"Duplicate assignments: {repeated}.")
        with shard.with_suffix(".jsonl").open() as stream:
            return report_results(stream, expected, shard.name)
    except (IndexError, KeyError, TypeError, ValueError, OSError) as error:
        raise ValueError(f"{shard.name}: {error}") from None


def check_named_skips(results: dict[str, str | None], collection: dict[str, list[str]], source: str) -> None:
    for node, reason in results.items():
        if reason is not None and reason not in collection[node]:
            raise ValueError(f"{source}: {node!r} skipped without its named optional fixture ({reason!r}).")


def nightly_receipt(
    out: Path,
    collection: dict[str, list[str]],
    revision: str,
    run: str,
    modules: Iterable[str],
    expected_groups: int,
    *,
    github: dict[str, str | None] | None = None,
) -> BedPass:
    assignments = sorted(out.glob("bed-*.args"))
    if len(assignments) != expected_groups:
        raise ValueError(f"The nightly planned {expected_groups} bed groups but found {len(assignments)} assignments.")
    if {file.with_suffix(".jsonl") for file in assignments} != set(out.glob("bed-*.jsonl")):
        raise ValueError("The nightly needs one report per assigned bed group.")
    results = dict(github or {})
    for assignment in assignments:
        group = shard_results(assignment)
        if repeated := group.keys() & results.keys():
            raise ValueError(f"Studio {assignment.name} reported the same case as another source: {sorted(repeated)}.")
        if unexpected := group.keys() - collection.keys():
            raise ValueError(f"Unexpected cases from Studio {assignment.name}: {sorted(unexpected)}.")
        check_named_skips(group, collection, f"Studio {assignment.name}")
        results.update(group)
    if missing := collection.keys() - results.keys():
        raise ValueError(f"Expected one result for every collected case. Missing from Studio: {sorted(missing)}.")
    receipt: BedPass = {
        "revision": revision,
        "run": run,
        "collection": collection,
        "passed": sorted(node for node, reason in results.items() if reason is None),
        "skipped": {node: reason for node, reason in results.items() if reason is not None},
    }
    check_pass(receipt, revision, modules)
    return receipt


def main() -> None:
    command, filename, revision = sys.argv[1:]
    if command != "--collect":
        sys.exit("Use --collect COLLECTION REVISION.")
    os.environ[MANAGED_BED] = "1"
    collection = FullCollection()
    modules = bed_modules(Path.cwd(), revision)
    if not modules:
        sys.exit("The nightly could not find any bed test modules.")
    status = pytest.main(["--collect-only", "-p", "no:cacheprovider", "-q", *modules], plugins=[collection])
    if status != pytest.ExitCode.OK:
        sys.exit(status)
    path = Path(filename)
    path.write_text(json.dumps(collection.cases))
    group_plan_file(path).write_text(json.dumps(collection.groups))
    hosted_plan_file(path).write_text(json.dumps(collection.hosted))


if __name__ == "__main__":
    main()
