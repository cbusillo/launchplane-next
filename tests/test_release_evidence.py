import io
import json
import shlex
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest
from githubkit import GitHub

from launchplane.git_host import GitHostError
from tests import release_evidence
from tests.recorded_git_host import RUN, answers, publishing_job
from tests.release_evidence import CI_WORKFLOW, DNS_MODULE, HOSTED_WORKFLOW, REPOSITORY, GitHubHalf, SignedInReads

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


@dataclass
class Actions:
    half: GitHubHalf
    answer: Callable[[httpx2.Request], httpx2.Response]
    download: Callable[[int], bytes]
    runs: dict[str, dict[str, Any]]
    jobs: dict[int, list[dict[str, Any]]]
    artifacts: dict[int, dict[str, Any]]
    reports: dict[int, bytes]


@pytest.fixture
def actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Actions:

    def clean_checkout(_root: Path, command: str, *_: str) -> str:
        return SHA if command == "rev-parse" else ""

    monkeypatch.setattr(release_evidence, "git_read", clean_checkout)
    cases: dict[str, list[str]] = {HOSTED: [], DNS: [], SERVER: []}
    half = GitHubHalf(SHA, cases, {"ordinary": [HOSTED]}, tmp_path / "reader")

    runs: dict[str, dict[str, Any]] = {}
    jobs: dict[int, list[dict[str, Any]]] = {}
    artifacts: dict[int, dict[str, Any]] = {}
    reports: dict[int, bytes] = {}
    for number, (workflow, name, node) in enumerate(
        [(HOSTED_WORKFLOW, "hosted-bed-trial (ordinary)", HOSTED), (CI_WORKFLOW, "tests", DNS)], start=1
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
        else:
            jobs[number].append(publishing_job(run, f"sha256:{'5' * 64}") | {"id": number + 100})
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
            found = [selected] if selected["head_sha"] else []
            return httpx2.Response(200, json={"total_count": len(found), "workflow_runs": found})
        requested_id = int(route[1])
        if route[0] == "artifacts":
            return httpx2.Response(200, content=actions.download(requested_id))
        if route[2:] == ["artifacts"]:
            listed = [artifact for artifact in artifacts.values() if artifact["workflow_run"]["id"] == requested_id]
            return httpx2.Response(200, json={"total_count": len(listed), "artifacts": listed})
        found_run = next(entry for entry in runs.values() if entry["id"] == requested_id)
        if route[-1] == "jobs":
            every = request.url.params.get("filter") == "all"
            listed = [each for each in jobs[requested_id] if every or each["run_attempt"] == found_run["run_attempt"]]
            return httpx2.Response(200, json={"total_count": len(listed), "jobs": listed})
        return httpx2.Response(200, json=found_run)

    actions = Actions(half, respond, reports.__getitem__, runs, jobs, artifacts, reports)

    def transport(_reader: Path) -> httpx2.MockTransport:
        return httpx2.MockTransport(lambda request: actions.answer(request))

    monkeypatch.setattr(release_evidence, "SignedInReads", transport)
    return actions


def qualifying(actions: Actions, downloaded: Callable[[int], bytes] | None = None) -> dict[str, str | None]:
    actions.download = downloaded or actions.download
    with GitHub(transport=httpx2.MockTransport(actions.answer), http_cache=False, auto_retry=False) as client:
        return actions.half.verify(client)[0]


def later(change: Callable[[], object]) -> Mock:
    def wait(_seconds: float) -> bool:
        change()
        return False

    return Mock(spec=Event, wait=Mock(side_effect=wait))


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


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"display_title": "Trial of stuck-site-1"},
        {"event": "pull_request"},
        {"event": "push"},
        {"head_sha": "9" * 40},
        {"fork": True},
    ],
)
def test_only_the_full_trial_of_the_head_itself_counts_before_the_merge(
    actions: Actions, tmp_path: Path, change: dict[str, Any]
) -> None:
    run = actions.runs[HOSTED_WORKFLOW]
    run.update({"event": "workflow_dispatch", "display_title": "Trial of hosted", "head_branch": "work/a-change"} | change)
    if "fork" in change:
        run["head_repository"] = run["repository"] | {"id": 7}
    for job in actions.jobs[1]:
        job["head_branch"] = "work/a-change"
    actions.artifacts[1]["workflow_run"]["head_branch"] = "work/a-change"
    actions.runs[CI_WORKFLOW]["head_sha"] = ""
    half = GitHubHalf(SHA, actions.half.collection, {"ordinary": [HOSTED]}, tmp_path / "reader", early=True)
    assert half.cases == {HOSTED, DNS}

    def found(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/runs"):
            assert request.url.params["event"] == "workflow_dispatch"
            return httpx2.Response(200, json={"total_count": 1, "workflow_runs": [run]})
        return actions.answer(request)

    with GitHub(transport=httpx2.MockTransport(found), http_cache=False, auto_retry=False) as client:
        if change:
            with pytest.raises(release_evidence.Unfinished, match="no full trial"):
                half.reports(client)
        else:
            assert half.reports(client) == {HOSTED: None}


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
    with pytest.raises(ValueError, match="tests") as refused:
        qualifying(actions)
    assert DNS in str(refused.value)


def test_an_independently_collected_optional_skip_keeps_its_named_reason(actions: Actions) -> None:
    reason = "example optional fixture"
    actions.half.collection[HOSTED] = [reason]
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


def fail_case(actions: Actions, workflow: str) -> str:
    run = actions.runs[workflow]
    number, node = run["id"], HOSTED if workflow == HOSTED_WORKFLOW else DNS
    run["conclusion"] = actions.jobs[number][0]["conclusion"] = "failure"
    events = passed(node)
    events[1]["outcome"] = "failed"
    actions.reports[number] = archive(events)
    return node


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize(("failing", "other"), [(HOSTED_WORKFLOW, CI_WORKFLOW), (CI_WORKFLOW, HOSTED_WORKFLOW)])
def test_a_failed_case_ends_the_watch_while_other_github_work_is_unfinished(
    actions: Actions, failing: str, other: str, finished: bool
) -> None:
    node = fail_case(actions, failing)
    actions.runs[other].update(status="in_progress", conclusion=None)
    if not finished:
        actions.runs[failing].update(status="in_progress", conclusion=None)
    with pytest.raises(ValueError) as refused:
        actions.half.watch(later(lambda: pytest.fail("The failure was already there on the first look.")))
    assert repr(node) in str(refused.value) and "('call', 'failed')" in str(refused.value)


def test_a_failed_run_never_counts_when_only_its_earlier_passing_jobs_are_listed(actions: Actions) -> None:
    actions.runs[HOSTED_WORKFLOW].update(run_attempt=2, conclusion="failure")
    with pytest.raises(ValueError, match=HOSTED_WORKFLOW):
        actions.half.watch(later(lambda: pytest.fail("The run had already ended.")))
    with pytest.raises(ValueError, match=HOSTED_WORKFLOW):
        qualifying(actions)


def test_a_failed_image_job_ends_the_watch(actions: Actions) -> None:
    actions.jobs[2][1]["conclusion"] = "failure"
    actions.runs[HOSTED_WORKFLOW].update(status="in_progress", conclusion=None)
    with pytest.raises(ValueError, match="publish-production"):
        actions.half.watch(later(lambda: pytest.fail("The failure was already there on the first look.")))


@pytest.mark.parametrize("problem", ["not started", "running", "rerunning", "unreachable"])
def test_the_watch_waits_out_work_that_can_still_pass(actions: Actions, problem: str) -> None:
    run, answer = actions.runs[HOSTED_WORKFLOW], actions.answer
    before = dict(run)
    if problem == "not started":
        run["head_sha"] = ""
    elif problem == "unreachable":
        actions.answer = Mock(side_effect=httpx2.ConnectError("no route"))
    else:
        run.update(status="in_progress", conclusion=None)
    if problem == "rerunning":
        actions.jobs[1][0]["conclusion"] = "failure"
        run["run_attempt"] = 2

    def finish() -> None:
        run.update(before)
        actions.answer = answer
        actions.jobs[1][0]["conclusion"] = "success"

    stopped = later(finish)
    actions.half.watch(stopped)
    stopped.wait.assert_called_once()


def test_the_watch_reads_past_a_job_that_is_still_running_to_one_that_failed(actions: Actions) -> None:
    recorded = json.loads((Path(__file__).parent / "answers/git_host/running-job.json").read_text())
    assigned = actions.jobs[1][0]
    actions.jobs[1][0] = recorded | {field: assigned[field] for field in ("name", "run_id", "head_sha", "head_branch")}
    actions.runs[HOSTED_WORKFLOW].update(status="in_progress", conclusion=None)
    with pytest.raises(InterruptedError):
        actions.half.watch(Mock(spec=Event, wait=Mock(side_effect=InterruptedError)))
    node = fail_case(actions, CI_WORKFLOW)
    with pytest.raises(ValueError, match="'failed'") as refused:
        actions.half.watch(later(lambda: pytest.fail("The failure was already there.")))
    assert repr(node) in str(refused.value)


@pytest.mark.parametrize("problem", ["steps left pending", "report unreachable"])
def test_a_failed_job_ends_the_watch_when_its_report_cannot_be_read(actions: Actions, problem: str) -> None:
    job = actions.jobs[1][0]
    job["conclusion"] = "failure"
    actions.runs[HOSTED_WORKFLOW].update(status="in_progress", conclusion=None)
    if problem == "steps left pending":
        job["steps"] = [job["steps"][0] | {"status": "pending", "conclusion": None}]
    else:
        actions.download = Mock(side_effect=httpx2.ConnectError("no route"))
    with pytest.raises(ValueError) as refused:
        actions.half.watch(later(lambda: pytest.fail("The failure was already there.")))
    assert job["name"] in str(refused.value)


def test_the_watch_gives_up_at_its_deadline_and_says_what_was_unfinished(actions: Actions) -> None:
    actions.runs[HOSTED_WORKFLOW].update(status="in_progress", conclusion=None)
    actions.half.deadline = 0.0
    with pytest.raises(ValueError, match=HOSTED_WORKFLOW):
        actions.half.watch(later(lambda: pytest.fail("The deadline had passed.")))


def test_the_final_check_outlasts_a_lost_connection_during_a_report(actions: Actions) -> None:
    def lose_connection(_artifact: int) -> bytes:
        raise httpx2.ConnectError("no route")

    def reconnect() -> None:
        actions.download = actions.reports.__getitem__

    actions.download = lose_connection
    results, build = actions.half.keep_asking(actions.half.verify, later(reconnect))
    assert results == {HOSTED: None, DNS: None}
    assert (build.run, build.attempt) == (actions.runs[CI_WORKFLOW]["id"], 1)


def test_passed_cases_without_a_published_image_cannot_qualify(actions: Actions) -> None:
    actions.jobs[2].pop()
    with pytest.raises(GitHostError):
        qualifying(actions)


def test_a_failed_rerun_on_a_later_page_is_not_hidden_by_an_earlier_pass(actions: Actions, tmp_path: Path) -> None:
    old = actions.jobs[1][0]
    failed = old | {"id": 3, "run_attempt": 2, "conclusion": "failure"}
    run = actions.runs[HOSTED_WORKFLOW] | {"run_attempt": 2}
    replies = {
        "2": {"total_count": 3, "jobs": [failed]},
        "jobs": {"total_count": 3, "jobs": actions.jobs[1]},
        "runs": {"total_count": 1, "workflow_runs": [run]},
        "artifacts": {"total_count": 1, "artifacts": [actions.artifacts[1]]},
        "report": None,
        "run": run,
    }
    for name, answer in replies.items():
        head = "HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n"
        if name == "jobs":
            head += 'Link: <https://api.github.com/jobs?page=2>; rel="next"\r\n'
        body = json.dumps(answer).encode() if answer else actions.reports[1]
        (tmp_path / name).write_bytes(f"{head}\r\n".encode() + body)
    reader = tmp_path / "reader"
    folder = shlex.quote(str(tmp_path))
    reader.write_text(
        f"""#!/bin/sh
case " $* " in *" --include "*) ;; *) exit 1 ;; esac
for path; do :; done
case "$path" in
*jobs?page=2) cat {folder}/2 ;;
*/jobs*) cat {folder}/jobs ;;
*/workflows/*) cat {folder}/runs ;;
*/zip) cat {folder}/report ;;
*/artifacts*) cat {folder}/artifacts ;;
*) cat {folder}/run ;;
esac
"""
    )
    reader.chmod(0o755)
    expected = actions.half.jobs[HOSTED_WORKFLOW]
    with (
        GitHub(transport=SignedInReads(reader), http_cache=False, auto_retry=False) as client,
        pytest.raises(ValueError, match="attempt 2"),
    ):
        release_evidence.workflow_results(client, SHA, HOSTED_WORKFLOW, expected, actions.half.collection)


def test_a_failed_read_says_what_the_reader_said(tmp_path: Path) -> None:
    reader = tmp_path / "reader"
    reader.write_text("#!/bin/sh\necho 'no access for this app' >&2\nexit 1\n")
    reader.chmod(0o755)
    with pytest.raises(httpx2.ConnectError, match="no access for this app"):
        SignedInReads(reader).handle_request(httpx2.Request("GET", "https://api.github.com/user"))
