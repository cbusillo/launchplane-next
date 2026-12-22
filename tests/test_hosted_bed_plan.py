import json
from pathlib import Path

import pytest

from tests import hosted_bed_plan
from tests.nightly_results import group_plan_file

ORDINARY = "tests/test_bed_example.py::test_one"
ISOLATED = "tests/test_bed_example.py::test_two"
PUBLIC_ODOO = "tests/test_bed_odoo.py::test_three"


def plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, groups: dict[str, list[str]]) -> Path:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(groups))
    monkeypatch.setattr(hosted_bed_plan, "GROUPS", manifest)
    collection = tmp_path / "collection.json"
    collection.write_text(json.dumps({case: [] for case in (ORDINARY, ISOLATED, PUBLIC_ODOO)}))
    group_plan_file(collection).write_text(
        json.dumps({"tests/test_bed_example.py": [ORDINARY], ISOLATED: [ISOLATED], "tests/test_bed_odoo.py": [PUBLIC_ODOO]})
    )
    return collection


def test_hosted_plan_rejects_a_case_that_disappeared_from_the_tested_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": ["tests/test_bed_example.py::test_deleted"]})
    with pytest.raises(ValueError, match="absent from the tested commit"):
        hosted_bed_plan.hosted_cases(collection, "shard")


def test_hosted_plan_rejects_an_isolated_case_sharing_a_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": [ORDINARY, ISOLATED]})
    with pytest.raises(ValueError, match="on its own pair"):
        hosted_bed_plan.hosted_cases(collection, "shard")


def test_public_odoo_trial_uses_the_independent_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": [ORDINARY], "isolate": [ISOLATED]})
    cases = hosted_bed_plan.hosted_cases(collection, "public-odoo")
    assert cases == [PUBLIC_ODOO]
