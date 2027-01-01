import io
import re
import subprocess
import sys
import time
import zipfile
import zlib
from collections.abc import Callable
from contextlib import suppress

# noinspection PyProtectedMember
from http.client import parse_headers
from pathlib import Path
from threading import Event
from typing import Any, Literal

import httpx2
from githubkit import GitHub, Response
from githubkit.exception import GitHubException

# noinspection PyPackageRequirements
from githubkit_schemas.v2026_03_10.models import Artifact, ArtifactPropWorkflowRun, Job, WorkflowRun  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError

from deploy.odoo.production.bed_pass import git_read
from launchplane.git_host import ProductionBuild, is_main_push, main_build
from launchplane.workflow import Publisher
from tests.nightly_results import check_named_skips, report_results

OWNER, REPO = "cbusillo", "launchplane-next"
REPOSITORY = f"{OWNER}/{REPO}"
HOSTED_WORKFLOW = ".github/workflows/odoo-bed-trial.yml"
CI_WORKFLOW = ".github/workflows/ci.yml"
DNS_MODULE = "tests/test_bed_dns.py"
HOSTED_JOB = "hosted-bed-trial ("
FULL_TRIAL = "Trial of hosted"
PUBLISHER = Publisher(REPOSITORY, CI_WORKFLOW, f"ghcr.io/{REPOSITORY}")
MAX_REPORT_BYTES = 4 * 1024 * 1024
POLL_SECONDS = 60
GITHUB_SECONDS = 90 * 60


class Unfinished(ValueError):
    pass


def expected_jobs(collection: dict[str, list[str]], hosted: dict[str, list[str]]) -> dict[str, dict[str, list[str]]]:
    dns = sorted(node for node in collection if node.partition("::")[0] == DNS_MODULE)
    if not dns:
        raise ValueError(f"Independent collection found no cases for ordinary CI in {DNS_MODULE}.")
    return {
        HOSTED_WORKFLOW: {f"{HOSTED_JOB}{name})": cases for name, cases in hosted.items()},
        CI_WORKFLOW: {"tests": dns},
    }


def is_full_trial(run: WorkflowRun, revision: str) -> bool:
    found = (run.event, run.display_title, run.head_sha, run.path, run.repository.full_name)
    from_here = run.head_repository and run.head_repository.id == run.repository.id
    return bool(from_here) and found == ("workflow_dispatch", FULL_TRIAL, revision, HOSTED_WORKFLOW, REPOSITORY)


def completed_attempt(run: WorkflowRun, workflow: str, revision: str, *, early: bool = False) -> int:
    if not (is_full_trial(run, revision) if early else is_main_push(run, REPOSITORY, workflow, revision)):
        wanted = "full trial of a branch" if early else "push to main"
        raise ValueError(f"Run {run.id} is not a {wanted} in {REPOSITORY} for {revision} from {workflow}.")
    if run.status != "completed":
        raise Unfinished(f"Run {run.id} from {workflow} is still going for {revision}.")
    if run.conclusion != "success":
        raise ValueError(f"Run {run.id} from {workflow} ended with {run.conclusion} for {revision}.")
    if not isinstance(run.run_attempt, int) or run.run_attempt < 1:
        raise ValueError(f"Run {run.id} has no completed attempt for {revision}.")
    return run.run_attempt


def latest_jobs(jobs: list[Job], run: WorkflowRun, attempt: int, expected: dict[str, list[str]]) -> dict[str, Job]:
    latest: dict[str, Job] = {}
    observed: set[tuple[str, int]] = set()
    for job in jobs:
        if job.name not in expected:
            if job.name.startswith(HOSTED_JOB):
                raise ValueError(f"Run {run.id} reported an unassigned hosted job {job.name!r}.")
            continue
        number = job.run_attempt
        if (
            not isinstance(number, int)
            or not 1 <= number <= attempt
            or (job.run_id, job.head_sha, job.head_branch) != (run.id, run.head_sha, run.head_branch)
        ):
            raise ValueError(f"{job.name} has a result outside run {run.id} for {run.head_sha}.")
        key = (job.name, number)
        if key in observed:
            raise ValueError(f"Run {run.id} reported duplicate jobs for {job.name}, attempt {number}.")
        observed.add(key)
        older = latest.get(job.name)
        if older is None or (isinstance(older.run_attempt, int) and number > older.run_attempt):
            latest[job.name] = job
    if (plan := latest.get("hosted-bed-plan")) and plan.conclusion != "success":
        raise ValueError(f"Run {run.id} failed to plan the hosted jobs in attempt {plan.run_attempt}.")
    if missing := {name: cases for name, cases in expected.items() if name not in latest}:
        raise ValueError(f"Run {run.id} has no job results for {missing}.")
    return latest


def report_artifact(job: Job) -> int:
    steps = job.steps if isinstance(job.steps, list) else []
    reports = [step for step in steps if step.name.startswith("Bed report ")]
    if len(reports) != 1 or reports[0].status != "completed" or reports[0].conclusion != "success":
        raise ValueError("The job did not publish one bed case report.")
    match = re.fullmatch(r"Bed report ([1-9][0-9]*)", reports[0].name)
    if match is None:
        raise ValueError("The job did not identify its bed case report.")
    return int(match[1])


def read_report(data: bytes, cases: list[str], source: str) -> dict[str, str | None]:
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("The bed report archive is too large.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        reports = [member for member in archive.infolist() if member.filename == "reports.jsonl"]
        if len(reports) != 1 or reports[0].file_size > MAX_REPORT_BYTES:
            raise ValueError("The archive must hold one bounded reports.jsonl file.")
        with archive.open(reports[0]) as report:
            lines = report.read(MAX_REPORT_BYTES + 1)
    if len(lines) > MAX_REPORT_BYTES:
        raise ValueError("The bed case report is too large.")
    return report_results(lines.decode().splitlines(), cases, source)


def check_job(
    client: GitHub[Any],
    artifacts: dict[int, Artifact],
    run: WorkflowRun,
    job: Job,
    cases: list[str],
    collection: dict[str, list[str]],
) -> dict[str, str | None]:
    source = f"{job.name}, run {run.id}, attempt {job.run_attempt}"
    try:
        if job.status != "completed":
            raise ValueError("The job has not completed.")
        artifact_id = report_artifact(job)
        if artifact_id not in artifacts:
            raise ValueError(f"Artifact {artifact_id} was not listed for the job's run.")
        artifact = artifacts[artifact_id]
        origin = artifact.workflow_run
        if (
            artifact.expired
            or not 0 < artifact.size_in_bytes <= MAX_REPORT_BYTES
            or not isinstance(origin, ArtifactPropWorkflowRun)
            or (origin.id, origin.head_sha, origin.head_branch, origin.repository_id, origin.head_repository_id)
            != (run.id, run.head_sha, run.head_branch, run.repository.id, run.repository.id)
        ):
            raise ValueError("The artifact is expired, oversized, or from a different run or commit.")
        report = client.rest.actions.download_artifact(OWNER, REPO, artifact_id, "zip").content
        results = read_report(report, cases, source)
        check_named_skips(results, collection, source)
        if job.conclusion != "success":
            raise ValueError(f"The job ended with {job.conclusion}.")
        return results
    except (zipfile.BadZipFile, zlib.error, EOFError, IndexError, KeyError, RuntimeError, TypeError, ValueError, OSError) as error:
        raise ValueError(f"{source}: {error} Assigned cases: {cases}") from None


def full_trial(client: GitHub[Any], revision: str) -> WorkflowRun:
    listed = client.rest.actions.list_workflow_runs(
        OWNER, REPO, Path(HOSTED_WORKFLOW).name, event="workflow_dispatch", head_sha=revision, per_page=100
    ).parsed_data
    trials = [run for run in listed.workflow_runs if is_full_trial(run, revision) and run.conclusion != "cancelled"]
    if not trials:
        raise Unfinished(f"{HOSTED_WORKFLOW} has no full trial of {revision} yet.")
    return max(trials, key=lambda run: run.id)


def push_run(client: GitHub[Any], revision: str, workflow: str) -> WorkflowRun:
    response = client.rest.actions.list_workflow_runs(
        OWNER, REPO, Path(workflow).name, branch="main", event="push", head_sha=revision, per_page=2
    ).parsed_data
    if not response.total_count:
        raise Unfinished(f"{workflow} has no push run for {revision} on main yet.")
    if response.total_count != 1 or len(response.workflow_runs) != 1:
        raise ValueError(f"{workflow} needs exactly one push run for {revision} on main.")
    return response.workflow_runs[0]


def run_jobs[Row](
    client: GitHub[Any], run: WorkflowRun, attempts: Literal["latest", "all"], rows: Callable[[Response[Any]], list[Row]]
) -> list[Row]:
    # noinspection PyTypeChecker
    return list(
        client.rest.paginate(
            client.rest.actions.list_jobs_for_workflow_run, rows, OWNER, REPO, run.id, filter_=attempts, per_page=100
        )
    )


def run_artifacts(client: GitHub[Any], run: WorkflowRun) -> dict[int, Artifact]:
    listed = client.rest.actions.list_workflow_run_artifacts
    # noinspection PyTypeChecker
    pages = client.rest.paginate(listed, lambda page: page.parsed_data.artifacts, OWNER, REPO, run.id, per_page=100)
    return {artifact.id: artifact for artifact in pages}


def check_progress(
    client: GitHub[Any],
    revision: str,
    workflow: str,
    expected: dict[str, list[str]],
    collection: dict[str, list[str]],
    *,
    early: bool = False,
) -> None:
    run = full_trial(client, revision) if early else push_run(client, revision, workflow)
    # GitHub's published schema rejects the "pending" steps it sends for a running job.
    for job in run_jobs(client, run, "latest", lambda page: page.json()["jobs"]):
        name, conclusion = job["name"], job["conclusion"]
        if conclusion in {None, "success", "skipped"}:
            continue
        if name in expected:
            with suppress(ValidationError, GitHubException):
                check_job(client, run_artifacts(client, run), run, Job.model_validate(job), expected[name], collection)
        raise ValueError(f"{name}, run {run.id}, attempt {job['run_attempt']}: The job ended with {conclusion}.")
    completed_attempt(run, workflow, revision, early=early)


def workflow_results(
    client: GitHub[Any],
    revision: str,
    workflow: str,
    expected: dict[str, list[str]],
    collection: dict[str, list[str]],
    *,
    early: bool = False,
) -> dict[str, str | None]:
    run = full_trial(client, revision) if early else push_run(client, revision, workflow)
    attempt = completed_attempt(run, workflow, revision, early=early)
    planner: dict[str, list[str]] = {"hosted-bed-plan": []} if workflow == HOSTED_WORKFLOW else {}
    selected = latest_jobs(run_jobs(client, run, "all", lambda page: page.parsed_data.jobs), run, attempt, expected | planner)
    if plan := selected.pop("hosted-bed-plan", None):
        first_attempt = plan.run_attempt
        if not isinstance(first_attempt, int):
            raise ValueError(f"Run {run.id} has no attempt number for the hosted planner.")
        for name, job in selected.items():
            number = job.run_attempt
            if not isinstance(number, int) or number < first_attempt:
                raise ValueError(f"{name} did not report cases after attempt {first_attempt} planned the run: {expected[name]}.")
    artifacts = run_artifacts(client, run)
    results: dict[str, str | None] = {}
    for name, cases in expected.items():
        results.update(check_job(client, artifacts, run, selected[name], cases, collection))
    current = client.rest.actions.get_workflow_run(OWNER, REPO, run.id).parsed_data
    if current.id != run.id or completed_attempt(current, workflow, revision, early=early) != attempt:
        raise ValueError(f"Run {run.id} changed while checking its reports. Check the completed attempt again.")
    attempts = ", ".join(f"{job.name} attempt {job.run_attempt}" for job in selected.values())
    sys.stderr.write(f"Verified {len(results)} assigned cases from {workflow}, run {run.id}: {attempts}.\n")
    return results


# GitHub allows too few anonymous reads in an hour to watch a run.
class SignedInReads(httpx2.BaseTransport):
    def __init__(self, reader: Path) -> None:
        self.command = [str(reader), "--reader", "api", "--include", "--hostname", "github.com"]

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.raw_path.decode().removeprefix("/")
        try:
            answer = subprocess.run([*self.command, path], capture_output=True, check=True, timeout=60).stdout  # noqa: S603
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            reason = (error.stderr or b"").decode().strip() or type(error).__name__
            raise httpx2.ConnectError(f"The read-only GitHub client could not read {path}: {reason}") from None
        reply = io.BytesIO(answer)
        reply.readline()
        headers = parse_headers(reply).items()
        return httpx2.Response(200, headers=headers, content=reply.read())


class GitHubHalf:
    def __init__(
        self, revision: str, collection: dict[str, list[str]], hosted: dict[str, list[str]], reader: Path, *, early: bool = False
    ) -> None:
        if git_read(Path.cwd(), "rev-parse", "HEAD").strip() != revision or git_read(Path.cwd(), "status", "--porcelain"):
            raise ValueError("Use the clean checkout of the commit under test and collect its cases afresh.")
        self.revision, self.collection, self.reader, self.early = revision, collection, reader, early
        self.jobs = expected_jobs(collection, hosted)
        self.cases = {node for jobs in self.jobs.values() for cases in jobs.values() for node in cases}
        if early:
            # Only CI on main reports the DNS cases, so they join after the merge.
            del self.jobs[CI_WORKFLOW]
        self.deadline = time.monotonic() + GITHUB_SECONDS

    def keep_asking[Answer](self, ask: Callable[[GitHub[Any]], Answer], stopped: Event) -> Answer:
        said = ""
        while True:
            try:
                with GitHub(transport=SignedInReads(self.reader), http_cache=False, auto_retry=False) as client:
                    return ask(client)
            except (Unfinished, GitHubException) as error:
                reason = str(error)
                if time.monotonic() >= self.deadline:
                    raise ValueError(
                        f"GitHub did not finish {self.revision} within {GITHUB_SECONDS // 60} minutes. {reason}"
                    ) from None
                if reason != said:
                    sys.stderr.write(f"Waiting for GitHub. {reason}\n")
                    said = reason
            if stopped.wait(POLL_SECONDS):
                raise ValueError("The run stopped before GitHub finished.")

    def watch(self, stopped: Event) -> None:
        def look(client: GitHub[Any]) -> None:
            waiting: list[str] = []
            for workflow, expected in self.jobs.items():
                try:
                    check_progress(client, self.revision, workflow, expected, self.collection, early=self.early)
                except Unfinished as unfinished:
                    waiting.append(str(unfinished))
            if waiting:
                raise Unfinished(" ".join(waiting))

        self.keep_asking(look, stopped)

    def reports(self, client: GitHub[Any]) -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        for workflow, expected in self.jobs.items():
            results |= workflow_results(client, self.revision, workflow, expected, self.collection, early=self.early)
        return results

    def verify(self, client: GitHub[Any]) -> tuple[dict[str, str | None], ProductionBuild]:
        return self.reports(client), main_build(client, PUBLISHER, self.revision)
