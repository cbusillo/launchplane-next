import json
import sys
from collections import Counter
from pathlib import Path

from deploy.odoo.production.bed_pass import unique_fields
from tests.nightly_results import read_group_plan

GROUPS = Path(__file__).parent / "answers" / "hosted-bed-groups.json"


def hosted_groups(collection: dict[str, list[str]], discovered: dict[str, list[str]]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = json.loads(GROUPS.read_text(), object_pairs_hook=unique_fields)
    counts = Counter(case for cases in groups.values() for case in cases)
    if duplicates := sorted(case for case, count in counts.items() if count != 1):
        problem = f"Hosted shards repeat collected cases: {duplicates}."
        raise ValueError(problem)
    if missing := counts.keys() - collection.keys():
        problem = f"Hosted shards name cases absent from the tested commit: {sorted(missing)}."
        raise ValueError(problem)
    dedicated = {frozenset(cases) for name, cases in discovered.items() if "::" in name}
    assigned_isolated = {case for cases in dedicated for case in cases}
    for name, cases in groups.items():
        if not cases or (assigned_isolated.intersection(cases) and frozenset(cases) not in dedicated):
            problem = f"Hosted shard {name} must keep an isolated scenario on its own pair."
            raise ValueError(problem)
    return groups


def hosted_plan(collection_path: Path, group: str) -> tuple[list[str], list[str]]:
    collection: dict[str, list[str]] = json.loads(collection_path.read_text(), object_pairs_hook=unique_fields)
    discovered = read_group_plan(collection, collection_path)
    groups = hosted_groups(collection, discovered)
    assigned = {case for cases in groups.values() for case in cases}
    return groups[group], sorted(collection.keys() - assigned)


def main() -> None:
    collected, name, output = sys.argv[1:]
    cases, outside_plan = hosted_plan(Path(collected), name)
    path = Path(output)
    path.write_text("\n".join(cases) + "\n")
    path.with_name("unassigned.txt").write_text("".join(f"{case}\n" for case in outside_plan))


if __name__ == "__main__":
    main()
