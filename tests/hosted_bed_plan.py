import json
import sys
from collections import Counter
from pathlib import Path

from deploy.odoo.production.bed_pass import unique_fields
from tests.nightly_results import group_plan_file

GROUPS = Path(__file__).parent / "answers" / "hosted-bed-groups.json"


def hosted_groups(collection: dict[str, list[str]], discovered: dict[str, list[str]]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = json.loads(GROUPS.read_text(), object_pairs_hook=unique_fields)
    counts = Counter(case for cases in groups.values() for case in cases)
    if duplicates := sorted(case for case, count in counts.items() if count != 1):
        raise ValueError(f"Hosted shards repeat collected cases: {duplicates}.")
    if missing := counts.keys() - collection.keys():
        raise ValueError(f"Hosted shards name cases absent from the tested commit: {sorted(missing)}.")
    dedicated = {frozenset(cases) for name, cases in discovered.items() if "::" in name}
    assigned_isolated = {case for cases in dedicated for case in cases}
    for name, cases in groups.items():
        if not cases or (assigned_isolated.intersection(cases) and frozenset(cases) not in dedicated):
            raise ValueError(f"Hosted shard {name} must keep an isolated scenario on its own pair.")
    return groups


def hosted_plan(collection_path: Path, group: str) -> tuple[list[str], list[str]]:
    collection: dict[str, list[str]] = json.loads(collection_path.read_text(), object_pairs_hook=unique_fields)
    discovered: dict[str, list[str]] = json.loads(group_plan_file(collection_path).read_text(), object_pairs_hook=unique_fields)
    groups = hosted_groups(collection, discovered)
    assigned_isolated = {case for name, cases in discovered.items() if "::" in name for case in cases}
    public_odoo = [case for case in collection if case.startswith("tests/test_bed_odoo.py::")]
    assigned = {case for cases in groups.values() for case in cases}
    if assigned.intersection(public_odoo):
        raise ValueError("The separate public Odoo experiment repeats a case in the hosted shards.")
    if group.startswith("public-odoo-") and (not public_odoo or assigned_isolated.intersection(public_odoo)):
        raise ValueError("The public Odoo experiment needs a nonempty group without isolated cases.")
    first_start = [case for case in public_odoo if "::test_first_start_" in case]
    middle = (len(first_start) + 1) // 2
    public_groups = {
        "public-odoo-story": [case for case in public_odoo if case not in first_start],
        "public-odoo-start-1": first_start[:middle],
        "public-odoo-start-2": first_start[middle:],
    }
    omitted = sorted(collection.keys() - assigned - set(public_odoo))
    selected = (groups | public_groups)[group]
    if not selected:
        raise ValueError(f"Hosted shard {group} has no cases.")
    return selected, omitted


def main() -> None:
    collected, name, output = sys.argv[1:]
    cases, outside_plan = hosted_plan(Path(collected), name)
    path = Path(output)
    path.write_text("\n".join(cases) + "\n")
    path.with_name("unassigned.txt").write_text("".join(f"{case}\n" for case in outside_plan))


if __name__ == "__main__":
    main()
