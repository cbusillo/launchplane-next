import json
import sys
from pathlib import Path
from typing import Final

from deploy.odoo.production.bed_pass import unique_fields

# The cases GitHub's machines can run, by the start of their names. Any other case runs on the Studio.
SHARDS: Final = {
    "ordinary": (
        10,
        tuple(
            f"tests/test_bed_{module}.py::"
            for module in (
                "copy",
                "data_set",
                "gate",
                "host_answers",
                "hosts",
                "interruptions",
                "keys",
                "lanes",
                "maintenance",
                "move",
                "odoo_executor",
                "people",
                "requests",
                "retire",
                "storage",
                "what_is_running",
            )
        ),
    ),
    "public-odoo": (3, ("tests/test_bed_odoo.py::test_first_start",)),
}
# These set up a server of their own, which the Studio can't, so every one of their cases runs on GitHub.
SCENARIOS: Final = {
    "production-release-emergency": "tests/test_bed_emergency.py::",
    "production-release-self": "tests/test_bed_self_release.py::",
    "home": "tests/test_bed_home.py::",
    "stuck-site": "tests/test_bed_stuck_site.py::",
}


def hosted_plan_file(collection: Path) -> Path:
    return collection.with_suffix(".hosted.json")


def read_hosted_plan(collection: Path) -> dict[str, list[str]]:
    return json.loads(hosted_plan_file(collection).read_text(), object_pairs_hook=unique_fields)


def hosted_groups(groups: dict[str, list[str]], on_studio: set[str]) -> dict[str, list[str]]:
    hosted: dict[str, list[str]] = {}
    for job, module in SCENARIOS.items():
        own_servers = [cases for cases in groups.values() if cases[0].startswith(module)]
        hosted |= {f"{job}-{number}": cases for number, cases in enumerate(own_servers, start=1)}
    for shard, (count, prefixes) in SHARDS.items():
        shared: list[str] = []
        alone: list[list[str]] = []
        for name, cases in groups.items():
            own = [case for case in cases if case.startswith(prefixes) and case not in on_studio]
            if "::" not in name:
                shared += own
            elif own == cases:
                alone.append(own)
        # GitHub cuts a long job name short, and the release suite finds each job by its whole name.
        hosted |= {f"{shard}-alone-{number}": cases for number, cases in enumerate(alone, start=1)}
        for number in range(count):
            hosted[f"{shard}-{number + 1}"] = shared[len(shared) * number // count : len(shared) * (number + 1) // count]
    # A job without a case of its own would run every case.
    return {job: cases for job, cases in hosted.items() if cases}


def main() -> None:
    collected, name, output = sys.argv[1:]
    hosted = read_hosted_plan(Path(collected))
    path = Path(output)
    path.write_text("\n".join(hosted[name]) + "\n")
    assigned = {case for cases in hosted.values() for case in cases}
    outside = sorted(json.loads(Path(collected).read_text()).keys() - assigned)
    path.with_name("unassigned.txt").write_text("".join(f"{case}\n" for case in outside))


if __name__ == "__main__":
    main()
