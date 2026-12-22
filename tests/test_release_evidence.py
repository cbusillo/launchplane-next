import io
import json
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import httpx2
import pytest
from githubkit import GitHub

from tests import hosted_bed_plan, release_evidence
from tests.nightly_results import group_plan_file
from tests.recorded_git_host import RUN, answers, publishing_job
from tests.release_evidence import CI_WORKFLOW, DNS_MODULE, HOSTED_WORKFLOW, REPOSITORY, verified_results

HOSTED = "tests/test_bed_example.py::test_hosted"
DNS = f"{DNS_MODULE}::test_dns"
SERVER = "tests/test_bed_real.py::test_real"
SHA = "4" * 40


def passed(node: str) -> list[dict[str, Any]]:
    return [
        {"$report_type": "TestReport", "nodeid": node, "when": phase, "outcome": "passed"} for phase in ("setup", "call", "teardown")
    ]


def archive(events: list[dict[str, Any]]) -> bytes:
    contents = [*events, {"$report_type": "SessionFinish", "exitstatus": 0}]
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zipped:
        zipped.writestr("reports.jsonl", "\n".join(map(json.dumps, contents)))
    return data.getvalue()


class Actions(NamedTuple):
    client: GitHub[Any]
    collection: Path
    runs: dict[str, dict[str, Any]]
    jobs: dict[int, list[dict[str, Any]]]
    artifacts: dict[int, dict[str, Any]]
    reports: dict[int, bytes]


@pytest.fixture
def actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Actions]:
    assignment = tmp_path / "hosted.json"
    assignment.write_text(json.dumps({"ordinary": [HOSTED]}))
    monkeypatch.setattr(hosted_bed_plan, "GROUPS", assignment)
    collection = tmp_path / "collected.json"
    cases: dict[str, list[str]] = {HOSTED: [], DNS: [], SERVER: []}
    collection.write_text(json.dumps(cases))
    group_plan_file(collection).write_text(json.dumps({node.partition("::")[0]: [node] for node in cases}))

    runs: dict[str, dict[str, Any]] = {}
    jobs: dict[int, list[dict[str, Any]]] = {}
    artifacts: dict[int, dict[str, Any]] = {}
    reports: dict[int, bytes] = {}
    for number, (workflow, name, node) in enumerate(
        [(HOSTED_WORKFLOW, "hosted-bed-trial (ordinary)", HOSTED), (CI_WORKFLOW, "checks", DNS)], start=1
    ):
        run = answers()[RUN]["run"]
        repo = run["repository"] | {"full_name": REPOSITORY}
        run.update(
            id=number,
            head_sha=SHA,
            head_branch="main",
            event="push",
            path=workflow,
            status="completed",
            repository=repo,
            head_repository=repo,
            run_attempt=1,
        )
        runs[workflow] = run
        job = publishing_job(run, "example")
        job.update(name=name, steps=[job["steps"][0] | {"name": f"Bed report {number}"}])
        jobs[number] = [job]
        if workflow == HOSTED_WORKFLOW:
            jobs[number].append(job | {"id": number + 100, "name": "hosted-bed-plan", "steps": []})
        reports[number] = archive(passed(node))
        artifacts[number] = {
            "id": number,
            "node_id": f"artifact-{number}",
            "name": f"bed-report-{number}",
            "url": run["url"],
            "archive_download_url": run["url"],
            "expired": False,
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
            "expires_at": run["updated_at"],
            "size_in_bytes": len(reports[number]),
            "workflow_run": {
                "id": number,
                "head_sha": SHA,
                "head_branch": "main",
                "repository_id": repo["id"],
                "head_repository_id": repo["id"],
            },
        }

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        prefix = f"/repos/{REPOSITORY}/actions/"
        assert request.url.path.startswith(prefix)
        route = request.url.path.removeprefix(prefix).split("/")
        if route[0] == "workflows":
            selected = runs[f".github/workflows/{route[1]}"]
            assert request.url.params["head_sha"] == SHA
            assert request.url.params["branch"] == "main"
            assert request.url.params["event"] == "push"
            return httpx2.Response(200, json={"total_count": 1, "workflow_runs": [selected]})
        requested_id = int(route[1])
        if route[2:] == ["artifacts"]:
            listed = [artifact for artifact in artifacts.values() if artifact["workflow_run"]["id"] == requested_id]
            return httpx2.Response(200, json={"total_count": len(listed), "artifacts": listed})
        if route[2:] == ["jobs"]:
            assert request.url.params["filter"] == "all"
            return httpx2.Response(200, json={"total_count": len(jobs[requested_id]), "jobs": jobs[requested_id]})
        return httpx2.Response(200, json=next(entry for entry in runs.values() if entry["id"] == requested_id))

    with GitHub(transport=httpx2.MockTransport(respond), http_cache=False) as client:
        yield Actions(client, collection, runs, jobs, artifacts, reports)


def qualifying(actions: Actions, downloaded: Callable[[int], bytes] | None = None) -> dict[str, str | None]:
    return verified_results(actions.client, downloaded or actions.reports.__getitem__, SHA, actions.collection)


def test_only_assigned_cases_count_and_the_same_good_run_can_be_read_twice(actions: Actions) -> None:
    reads: list[int] = []

    def download(artifact: int) -> bytes:
        reads.append(artifact)
        return actions.reports[artifact]

    assert qualifying(actions, download) == {HOSTED: None, DNS: None}
    first = reads.copy()
    reads.clear()
    assert qualifying(actions, download) == {HOSTED: None, DNS: None}
    assert reads == first and len(reads) == len(actions.reports)


@pytest.mark.parametrize(
    "change",
    [
        {"head_sha": "9" * 40},
        {"event": "pull_request"},
        {"event": "workflow_dispatch"},
        {"head_repository": None},
        {"path": CI_WORKFLOW},
        {"head_branch": "next"},
        {"status": "in_progress"},
    ],
)
def test_a_different_or_incomplete_run_cannot_supply_any_cases(actions: Actions, change: dict[str, object]) -> None:
    run = actions.runs[HOSTED_WORKFLOW]
    if "head_repository" in change:
        change = {"head_repository": run["repository"] | {"full_name": "example/fork"}}
    run.update(change)
    with pytest.raises(ValueError, match=r"Run 1 .*"):
        qualifying(actions, lambda _: pytest.fail("No archive should be accepted for this run."))


@pytest.mark.parametrize("problem", ["missing", "skip", "duplicate", "unexpected", "failed"])
def test_a_successful_job_cannot_fill_in_a_bad_case_report(actions: Actions, problem: str) -> None:
    events = passed(HOSTED)
    node = HOSTED
    if problem == "missing":
        events.clear()
    elif problem == "skip":
        events = [events[0], events[1] | {"outcome": "skipped", "longrepr": ["file", 1, "Skipped: no fixture"]}, events[2]]
    elif problem == "duplicate":
        events += passed(HOSTED)
    elif problem == "unexpected":
        events += passed(SERVER)
        node = SERVER
    else:
        events[1]["outcome"] = "failed"
    actions.reports[1] = archive(events)
    with pytest.raises(ValueError) as refused:
        qualifying(actions)
    assert node in str(refused.value)
    assert "hosted-bed-trial (ordinary)" in str(refused.value)


def test_stale_or_cross_run_artifact_never_supplies_a_case(actions: Actions) -> None:
    actions.artifacts[1]["workflow_run"]["head_sha"] = "9" * 40
    with pytest.raises(ValueError, match="hosted-bed-trial"):
        qualifying(actions, lambda _: pytest.fail("A mismatched artifact should not download."))


@pytest.mark.parametrize("latest_passed", [False, True])
def test_only_the_latest_attempt_of_each_job_counts(actions: Actions, latest_passed: bool) -> None:
    actions.runs[HOSTED_WORKFLOW]["run_attempt"] = 2
    old = actions.jobs[1][0]
    new = old | {
        "id": 3,
        "run_attempt": 2,
        "conclusion": "success" if latest_passed else "failure",
        "steps": [old["steps"][0] | {"name": "Bed report 3"}],
    }
    actions.jobs[1].insert(0, new)
    actions.artifacts[3] = actions.artifacts[1] | {"id": 3}
    actions.reports[3] = actions.reports.pop(1)
    if latest_passed:
        old["conclusion"] = "failure"
        assert qualifying(actions) == {HOSTED: None, DNS: None}
    else:
        with pytest.raises(ValueError, match=r"attempt 2.*job ended with failure"):
            qualifying(actions)


def test_ordinary_ci_cannot_replace_a_dns_case_with_a_different_pass(actions: Actions) -> None:
    actions.reports[2] = archive(passed(HOSTED))
    with pytest.raises(ValueError, match="checks") as refused:
        qualifying(actions)
    assert DNS in str(refused.value)


def test_an_independently_collected_optional_skip_keeps_its_named_reason(actions: Actions) -> None:
    cases = json.loads(actions.collection.read_text())
    reason = "example optional fixture"
    cases[HOSTED] = [reason]
    actions.collection.write_text(json.dumps(cases))
    setup, _, teardown = passed(HOSTED)
    setup.update(outcome="skipped", longrepr=["file", 1, f"Skipped: {reason}"])
    actions.reports[1] = archive([setup, teardown])
    assert qualifying(actions) == {HOSTED: reason, DNS: None}


def test_an_artifact_cannot_supply_two_report_members() -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zipped:
        zipped.writestr("reports.jsonl", b"")
        with pytest.warns(UserWarning):
            zipped.writestr("reports.jsonl", b"")
    with pytest.raises(ValueError, match=r"one bounded reports\.jsonl"):
        release_evidence.read_report(data.getvalue(), [HOSTED], "hosted")


def test_a_new_planner_attempt_cannot_use_jobs_from_before_it(actions: Actions) -> None:
    run = actions.runs[HOSTED_WORKFLOW]
    run["run_attempt"] = 2
    planner = actions.jobs[1][1]
    actions.jobs[1].append(planner | {"id": 201, "run_attempt": 2})
    with pytest.raises(ValueError, match="hosted-bed-trial"):
        qualifying(actions, lambda _: pytest.fail("Old job evidence must not be downloaded after replanning."))


def test_a_rerun_started_while_reading_cannot_mix_attempts(actions: Actions) -> None:
    def downloading(artifact: int) -> bytes:
        actions.runs[HOSTED_WORKFLOW]["status"] = "in_progress"
        return actions.reports[artifact]

    with pytest.raises(ValueError, match="Run 1"):
        qualifying(actions, downloading)


def test_a_failed_planner_is_reported_before_missing_matrix_results(actions: Actions) -> None:
    planner = actions.jobs[1][1]
    planner["conclusion"] = "failure"
    actions.jobs[1] = [planner]
    with pytest.raises(ValueError) as refused:
        qualifying(actions, lambda _: pytest.fail("A failed plan must not read artifacts."))
    assert HOSTED not in str(refused.value)
    assert str(actions.runs[HOSTED_WORKFLOW]["id"]) in str(refused.value)
