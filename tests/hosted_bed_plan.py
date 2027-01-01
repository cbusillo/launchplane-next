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
PRODUCTION_RELEASE: Final = ("tests/test_bed_emergency.py::", "tests/test_bed_self_release.py::")
HOSTED: Final = (
    *PRODUCTION_RELEASE,
    "tests/test_bed_home.py::",
    "tests/test_bed_stuck_site.py::",
    *(prefix for _, prefixes in SHARDS.values() for prefix in prefixes),
)


def hosted_plan_file(collection: Path) -> Path:
    return collection.with_suffix(".hosted.json")


def read_hosted_plan(collection: Path) -> dict[str, list[str]]:
    return json.loads(hosted_plan_file(collection).read_text(), object_pairs_hook=unique_fields)


def hosted_groups(groups: dict[str, list[str]], on_studio: set[str]) -> dict[str, list[str]]:
    hosted: dict[str, list[str]] = {}
    shared: list[str] = []
    for name, cases in groups.items():
        scenario = name.partition("::")[2]
        runs = [case for case in cases if case.startswith(HOSTED) and case not in on_studio]
        if not scenario:
            shared += runs
        elif runs == cases:
            hosted[f"production-release-{scenario}" if cases[0].startswith(PRODUCTION_RELEASE) else scenario] = cases
    for shard, (count, prefixes) in SHARDS.items():
        cases = [case for case in shared if case.startswith(prefixes)]
        for number in range(count):
            if part := cases[len(cases) * number // count : len(cases) * (number + 1) // count]:
                hosted[f"{shard}-{number + 1}"] = part
    return hosted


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
