from itertools import chain

from tests.hosted_bed_plan import SCENARIOS, SHARDS, hosted_groups

COPY, MOVE, ODOO = (f"tests/test_bed_{module}.py" for module in ("copy", "move", "odoo"))


def test_every_shared_case_runs_in_one_shard_and_a_new_one_needs_no_list() -> None:
    cases = [f"{COPY}::test_{number}" for number in range(23)]
    for some in (cases, cases[:1]):
        shards = hosted_groups({COPY: some}, set())
        assert list(chain(*shards.values())) == some
        assert all(shards.values()), "A job without a case would run every case."
        assert len(shards) == min(SHARDS["ordinary"][0], len(some))


def test_an_isolated_scenario_keeps_a_machine_of_its_own_with_its_modules_fixture() -> None:
    groups = {f"{module}::test_two": [f"{module}::test_two[a]", f"{module}::test_two[b]"] for module in (COPY, MOVE)}
    first = f"{ODOO}::test_first_start_alone"
    hosted = hosted_groups({MOVE: [f"{MOVE}::test_one"], first: [first]} | groups, set())
    for cases in (*groups.values(), [first], [f"{MOVE}::test_one"]):
        assert cases in hosted.values()
    assert [job.startswith("public-odoo-") for job, cases in hosted.items() if cases == [first]] == [True]
    assert len(hosted) == 4


def test_cases_that_set_up_their_own_server_all_run_on_github_and_each_scenario_gets_a_fresh_one() -> None:
    for job, module in SCENARIOS.items():
        name = module.removesuffix("::")
        new, first, second, own = (f"{module}test_{case}" for case in ("new", "a", "b", "c"))
        groups = {name: [new], f"{module}one": [first, second], f"{module}two": [own]}
        hosted = hosted_groups(groups, {own})
        assert list(hosted.values()) == list(groups.values())
        assert all(each.startswith(f"{job}-") for each in hosted)


def test_a_case_marked_for_the_studio_and_a_module_github_cannot_run_stay_there() -> None:
    other = "tests/test_bed_providers.py"
    pair = [f"{COPY}::test_pair[a]", f"{COPY}::test_pair[b]"]
    groups = {MOVE: [f"{MOVE}::test_one", f"{MOVE}::test_two"], other: [f"{other}::test_a"], f"{COPY}::test_pair": pair}
    hosted = hosted_groups(groups, {f"{MOVE}::test_two", pair[0]})
    assert list(chain(*hosted.values())) == [f"{MOVE}::test_one"], "Cases that share one machine are never split."
