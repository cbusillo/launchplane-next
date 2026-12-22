import json
import sys
from collections import Counter
from pathlib import Path

from deploy.odoo.production.bed_pass import unique_fields
from tests.nightly_results import group_plan_file

GROUPS = Path(__file__).parent / "answers" / "hosted-bed-groups.json"


def hosted_cases(collection_path: Path, group: str) -> list[str]:
    collection: dict[str, list[str]] = json.loads(collection_path.read_text(), object_pairs_hook=unique_fields)
    discovered: dict[str, list[str]] = json.loads(group_plan_file(collection_path).read_text(), object_pairs_hook=unique_fields)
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
    if group == "public-odoo":
        cases = [case for case in collection if case.startswith("tests/test_bed_odoo.py::")]
        if not cases or assigned_isolated.intersection(cases):
            raise ValueError("The public Odoo experiment needs a nonempty group without isolated cases.")
        if counts.keys() & set(cases):
            raise ValueError("The separate public Odoo experiment repeats a case in the hosted shards.")
        return cases
    return groups[group]


if __name__ == "__main__":
    collection, group, output = sys.argv[1:]
    Path(output).write_text("\n".join(hosted_cases(Path(collection), group)) + "\n")
