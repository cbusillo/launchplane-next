import json
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from deploy.odoo.production.bed_pass import BedPass, bed_modules, check_pass
from tests.backup_fixture import MANAGED_BED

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


class FullCollection:
    cases: dict[str, list[str]]

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.cases = {
            item.nodeid: sorted(
                {mark.kwargs["reason"] for mark in item.iter_markers("skipif") if mark.kwargs.get("optional_bed_fixture")}
            )
            for item in session.items
        }
        if len(self.cases) != len(session.items):
            raise ValueError("The full bed collection contains duplicate cases.")


def shard_results(shard: Path) -> dict[str, str | None]:
    phases: dict[str, list[tuple[str, str]]] = defaultdict(list)
    skipped: dict[str, str] = {}
    finished = False
    with shard.with_suffix(".jsonl").open() as stream:
        for line in stream:
            report: dict[str, Any] = json.loads(line)
            if report["$report_type"] == "TestReport":
                outcome = "xfail" if "wasxfail" in report else report["outcome"]
                node = report["nodeid"]
                phases[node].append((report["when"], outcome))
                if outcome == "skipped" and (reason := report["longrepr"]):
                    skipped[node] = reason[2].removeprefix("Skipped: ")
            elif report["$report_type"] == "SessionFinish":
                finished = report["exitstatus"] == 0
    expected = Counter(shard.read_text().splitlines())
    if not finished or not expected or expected != Counter(phases.keys()):
        raise ValueError(f"{shard.name} did not complete every assigned case.")
    results: dict[str, str | None] = {}
    for node, reports in phases.items():
        if reports == PASS:
            results[node] = None
        elif reports in SKIPS and node in skipped:
            results[node] = skipped[node]
        else:
            raise ValueError(f"{shard.name}: {node} did not pass or report an allowed skip: {reports}")
    return results


def nightly_receipt(out: Path, collection: dict[str, list[str]], revision: str, run: str, modules: Iterable[str]) -> BedPass:
    shards = sorted(out.glob("bed-*.args"))
    if len(shards) != 2:
        raise ValueError("The nightly did not report both bed shards.")
    first, second = (shard_results(shard) for shard in shards)
    if first.keys() & second.keys():
        raise ValueError("Both nightly shards reported the same case.")
    results = first | second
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
    if sys.argv[1] == "--collect":
        os.environ[MANAGED_BED] = "1"
        collection = FullCollection()
        modules = bed_modules(Path.cwd(), sys.argv[3])
        if not modules:
            sys.exit("The nightly could not find any bed test modules.")
        status = pytest.main(["--collect-only", "-p", "no:cacheprovider", "-q", *modules], plugins=[collection])
        if status != pytest.ExitCode.OK:
            sys.exit(status)
        Path(sys.argv[2]).write_text(json.dumps(collection.cases))
        return
    out, collected, revision, run = sys.argv[1:]
    try:
        receipt = nightly_receipt(
            Path(out), json.loads(Path(collected).read_text()), revision, run, bed_modules(Path.cwd(), revision)
        )
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
