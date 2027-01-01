from itertools import chain

from tests.hosted_bed_plan import hosted_groups

COPY, MOVE, HOME = (f"tests/test_bed_{module}.py" for module in ("copy", "move", "home"))


def test_every_shared_case_runs_in_one_shard_and_a_new_one_needs_no_list() -> None:
    cases = [f"{COPY}::test_{number}" for number in range(23)]
    shards = hosted_groups({COPY: cases}, set())
    assert list(chain(*shards.values())) == cases
    assert len(shards) == 10 and {len(shard) for shard in shards.values()} == {2, 3}
    assert hosted_groups({COPY: cases[:1]}, set()) == {"ordinary-10": cases[:1]}, "An empty job would run every case."


def test_an_isolated_scenario_keeps_a_machine_of_its_own() -> None:
    groups = {MOVE: [f"{MOVE}::test_one"], f"{MOVE}::test_two": [f"{MOVE}::test_two[a]", f"{MOVE}::test_two[b]"]}
    assert hosted_groups(groups, set())["test_two"] == groups[f"{MOVE}::test_two"]


def test_a_case_marked_for_the_studio_and_a_module_github_cannot_run_stay_there() -> None:
    other = "tests/test_bed_providers.py"
    groups = {
        MOVE: [f"{MOVE}::test_one", f"{MOVE}::test_two"],
        f"{HOME}::pages": [f"{HOME}::test_page"],
        other: [f"{other}::test_a"],
    }
    hosted = hosted_groups(groups, {f"{MOVE}::test_two", f"{HOME}::test_page"})
    assert list(chain(*hosted.values())) == [f"{MOVE}::test_one"]
