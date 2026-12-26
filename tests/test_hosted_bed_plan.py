import json
from pathlib import Path

import pytest

from tests import hosted_bed_plan
from tests.nightly_results import group_plan_file

ORDINARY = "tests/test_bed_example.py::test_one"
ISOLATED = "tests/test_bed_example.py::test_two"


def plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, groups: dict[str, list[str]]) -> Path:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(groups))
    monkeypatch.setattr(hosted_bed_plan, "GROUPS", manifest)
    collection = tmp_path / "collection.json"
    collection.write_text(json.dumps({case: [] for case in (ORDINARY, ISOLATED)}))
    group_plan_file(collection).write_text(json.dumps({"tests/test_bed_example.py": [ORDINARY], ISOLATED: [ISOLATED]}))
    return collection


def test_hosted_plan_rejects_a_case_that_disappeared_from_the_tested_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": ["tests/test_bed_example.py::test_deleted"]})
    with pytest.raises(ValueError, match="absent from the tested commit"):
        hosted_bed_plan.hosted_plan(collection, "shard")


def test_hosted_plan_rejects_an_isolated_case_sharing_a_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": [ORDINARY, ISOLATED]})
    with pytest.raises(ValueError, match="on its own pair"):
        hosted_bed_plan.hosted_plan(collection, "shard")


def test_hosted_plan_rejects_a_case_assigned_to_two_shards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"first": [ORDINARY], "second": [ORDINARY]})
    with pytest.raises(ValueError, match="repeat collected cases"):
        hosted_bed_plan.hosted_plan(collection, "first")


def test_new_case_outside_the_hosted_plan_is_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    collection = plan(tmp_path, monkeypatch, {"shard": [ORDINARY]})
    cases, omitted = hosted_bed_plan.hosted_plan(collection, "shard")
    assert cases == [ORDINARY]
    assert omitted == [ISOLATED]
