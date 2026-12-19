import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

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


def shard_counts(shard: Path) -> Counter[str]:
    phases: dict[str, list[tuple[str, str]]] = defaultdict(list)
    finished = False
    with shard.with_suffix(".jsonl").open() as stream:
        for line in stream:
            report = json.loads(line)
            if report["$report_type"] == "TestReport":
                outcome = "xfail" if "wasxfail" in report else report["outcome"]
                phases[report["nodeid"]].append((report["when"], outcome))
            elif report["$report_type"] == "SessionFinish":
                finished = report["exitstatus"] == 0
    expected = Counter(shard.read_text().splitlines())
    if not finished or expected != Counter(phases.keys()):
        raise ValueError(f"{shard.name} did not complete every assigned case.")
    counts: Counter[str] = Counter()
    for node, results in phases.items():
        if results == PASS:
            counts["passed"] += 1
        elif results in SKIPS:
            counts["skipped"] += 1
        else:
            raise ValueError(f"{shard.name}: {node} did not pass or report an allowed skip: {results}")
    return counts


def nightly_counts(out: Path) -> Counter[str]:
    shards = sorted(out.glob("bed-*.args"))
    if len(shards) != 2:
        raise ValueError("The nightly did not report both bed shards.")
    counts = shard_counts(shards[0]) + shard_counts(shards[1])
    if not counts["passed"]:
        raise ValueError("The nightly reported no passing bed cases.")
    return counts


def main() -> None:
    try:
        counts = nightly_counts(Path(sys.argv[1]))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    sys.stdout.write(f"{sys.argv[2]} {sys.argv[3]} {counts.total()} {counts['passed']} {counts['skipped']} 0\n")


if __name__ == "__main__":
    main()
