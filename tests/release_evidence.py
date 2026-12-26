import io
import json
import re
import subprocess
import sys
import time
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any

import httpx2
from githubkit import GitHub
from githubkit.exception import GitHubException

# noinspection PyPackageRequirements
from githubkit_schemas.v2026_03_10.models import Artifact, ArtifactPropWorkflowRun, Job, WorkflowRun  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError

from deploy.odoo.production.bed_pass import git_read, unique_fields
from launchplane.git_host import GitHostError, is_main_push, main_build
from launchplane.workflow import Publisher
from tests.hosted_bed_plan import hosted_groups
from tests.nightly_results import check_named_skips, read_group_plan, report_results

OWNER, REPO = "cbusillo", "launchplane-next"
REPOSITORY = f"{OWNER}/{REPO}"
HOSTED_WORKFLOW = ".github/workflows/odoo-bed-trial.yml"
CI_WORKFLOW = ".github/workflows/ci.yml"
DNS_MODULE = "tests/test_bed_dns.py"
HOSTED_JOB = "hosted-bed-trial ("
MAX_REPORT_BYTES = 4 * 1024 * 1024
POLL_SECONDS = 60


class Unfinished(Exception):
    pass


def expected_jobs(collection: dict[str, list[str]], groups: dict[str, list[str]]) -> dict[str, dict[str, list[str]]]:
    hosted = hosted_groups(collection, groups)
    dns = sorted(node for node in collection if node.partition("::")[0] == DNS_MODULE)
    if overlap := {node for cases in hosted.values() for node in cases}.intersection(dns):
        raise ValueError(f"DNS cases are assigned to both ordinary CI and hosted jobs: {sorted(overlap)}.")
    if not dns:
        raise ValueError(f"Independent collection found no cases for ordinary CI in {DNS_MODULE}.")
    return {
        HOSTED_WORKFLOW: {f"{HOSTED_JOB}{name})": cases for name, cases in hosted.items()},
        CI_WORKFLOW: {"checks": dns},
    }


def current_attempt(run: WorkflowRun, workflow: str, revision: str) -> int:
    if not is_main_push(run, REPOSITORY, workflow, revision):
        raise ValueError(f"Run {run.id} is not a push to main in {REPOSITORY} for {revision} from {workflow}.")
    if not isinstance(run.run_attempt, int) or run.run_attempt < 1:
        raise ValueError(f"Run {run.id} does not identify its attempt for {revision}.")
    return run.run_attempt


def completed_attempt(run: WorkflowRun, workflow: str, revision: str) -> int:
    attempt = current_attempt(run, workflow, revision)
    if run.status != "completed":
        raise Unfinished(f"Run {run.id} from {workflow} is still going for {revision}.")
    if run.conclusion not in {"success", "failure"}:
        raise ValueError(f"Run {run.id} ended without a pass or failure for {revision}: {run.conclusion}.")
    return attempt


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
            or (job.run_id, job.head_sha, job.head_branch) != (run.id, run.head_sha, "main")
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
    artifacts: dict[int, Artifact],
    download: Callable[[int], bytes],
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
            != (run.id, run.head_sha, "main", run.repository.id, run.repository.id)
        ):
            raise ValueError("The artifact is expired, oversized, or from a different run or commit.")
        results = read_report(download(artifact_id), cases, job.name)
        check_named_skips(results, collection, source)
        if job.conclusion != "success":
            raise ValueError(f"The job ended with {job.conclusion}.")
        return results
    except (zipfile.BadZipFile, zlib.error, EOFError, IndexError, KeyError, RuntimeError, TypeError, ValueError, OSError) as error:
        raise ValueError(f"{source}: {error} Assigned cases: {cases}") from None


def push_run(client: GitHub[Any], revision: str, workflow: str) -> WorkflowRun:
    response = client.rest.actions.list_workflow_runs(
        OWNER, REPO, Path(workflow).name, branch="main", event="push", head_sha=revision, per_page=2
    ).parsed_data
    if response.total_count == 0:
        raise Unfinished(f"{workflow} has no push run for {revision} on main yet.")
    if response.total_count != 1 or len(response.workflow_runs) != 1:
        raise ValueError(f"{workflow} needs exactly one push run for {revision} on main.")
    return response.workflow_runs[0]


def run_jobs(client: GitHub[Any], run: WorkflowRun) -> list[Job]:
    # noinspection PyTypeChecker
    return list(
        client.rest.paginate(
            client.rest.actions.list_jobs_for_workflow_run,
            lambda page: page.parsed_data.jobs,
            OWNER,
            REPO,
            run.id,
            filter_="all",
            per_page=100,
        )
    )


def run_artifacts(client: GitHub[Any], run: WorkflowRun) -> dict[int, Artifact]:
    # noinspection PyTypeChecker
    listed = client.rest.paginate(
        client.rest.actions.list_workflow_run_artifacts,
        lambda page: page.parsed_data.artifacts,
        OWNER,
        REPO,
        run.id,
        per_page=100,
    )
    return {artifact.id: artifact for artifact in listed}


def finished_run(
    client: GitHub[Any],
    download: Callable[[int], bytes],
    revision: str,
    workflow: str,
    expected: dict[str, list[str]],
    collection: dict[str, list[str]],
) -> WorkflowRun:
    run = push_run(client, revision, workflow)
    attempt = current_attempt(run, workflow, revision)
    if run.status != "completed":
        for job in run_jobs(client, run):
            # A rerun is replacing the failures of earlier attempts.
            if job.name in expected and job.run_attempt == attempt and job.status == "completed" and job.conclusion != "success":
                check_job(run_artifacts(client, run), download, run, job, expected[job.name], collection)
    completed_attempt(run, workflow, revision)
    return run


def workflow_results(
    client: GitHub[Any],
    download: Callable[[int], bytes],
    run: WorkflowRun,
    workflow: str,
    expected: dict[str, list[str]],
    collection: dict[str, list[str]],
) -> dict[str, str | None]:
    revision = run.head_sha
    attempt = completed_attempt(run, workflow, revision)
    planner: dict[str, list[str]] = {"hosted-bed-plan": []} if workflow == HOSTED_WORKFLOW else {}
    selected = latest_jobs(run_jobs(client, run), run, attempt, expected | planner)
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
        results.update(check_job(artifacts, download, run, selected[name], cases, collection))
    current = client.rest.actions.get_workflow_run(OWNER, REPO, run.id).parsed_data
    if current.id != run.id or completed_attempt(current, workflow, revision) != attempt:
        raise Unfinished(f"Run {run.id} changed while checking its reports.")
    attempts = ", ".join(f"{job.name} attempt {job.run_attempt}" for job in selected.values())
    sys.stderr.write(f"Verified {len(results)} assigned cases from {workflow}, run {run.id}: {attempts}.\n")
    return results


def verified_results(
    client: GitHub[Any], download: Callable[[int], bytes], revision: str, collection_path: Path
) -> dict[str, str | None]:
    collection: dict[str, list[str]] = json.loads(collection_path.read_text(), object_pairs_hook=unique_fields)
    workflows = expected_jobs(collection, read_group_plan(collection, collection_path))
    runs: dict[str, WorkflowRun] = {}
    waiting: list[str] = []
    for workflow, expected in workflows.items():
        try:
            runs[workflow] = finished_run(client, download, revision, workflow, expected, collection)
        except Unfinished as unfinished:
            waiting.append(str(unfinished))
    if waiting:
        raise Unfinished(" ".join(waiting))
    evidence: dict[str, str | None] = {}
    for workflow, expected in workflows.items():
        evidence.update(workflow_results(client, download, runs[workflow], workflow, expected, collection))
    main_build(client, Publisher(REPOSITORY, CI_WORKFLOW, f"ghcr.io/{REPOSITORY}"), revision)
    return evidence


def github_cases(collection: dict[str, list[str]], groups: dict[str, list[str]]) -> set[str]:
    return {node for jobs in expected_jobs(collection, groups).values() for cases in jobs.values() for node in cases}


def read_github(reader: Path, path: str) -> bytes:
    command = [str(reader), "--reader", "api", "--hostname", "github.com", path]
    try:
        return subprocess.run(command, capture_output=True, check=True, timeout=60).stdout  # noqa: S603
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise Unfinished(f"The read-only GitHub client could not read {path} ({type(error).__name__}).") from None


class SignedInReads(httpx2.BaseTransport):
    """GitHub allows too few anonymous reads in an hour to watch a run."""

    def __init__(self, reader: Path) -> None:
        self.reader = reader

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET":
            raise ValueError("The evidence reader only reads from GitHub.")
        return httpx2.Response(200, content=read_github(self.reader, request.url.raw_path.decode().removeprefix("/")))


def github_results(
    revision: str, collection: Path, reader: Path, *, until: float, stopped: Event | None = None
) -> dict[str, str | None]:
    stopped = stopped or Event()
    said = ""
    try:
        if git_read(Path.cwd(), "rev-parse", "HEAD").strip() != revision or git_read(Path.cwd(), "status", "--porcelain"):
            raise ValueError("Use the clean checkout of the commit under test and collect its cases afresh.")
        with GitHub(transport=SignedInReads(reader), http_cache=False, auto_retry=False) as client:
            while True:
                try:
                    return verified_results(
                        client,
                        lambda artifact: read_github(reader, f"repos/{REPOSITORY}/actions/artifacts/{artifact}/zip"),
                        revision,
                        collection,
                    )
                except (Unfinished, GitHubException) as unfinished:
                    reason = str(unfinished)
                if time.monotonic() >= until:
                    raise ValueError(f"GitHub's half did not finish in time. {reason}")
                if reason != said:
                    sys.stderr.write(f"Waiting for GitHub. {reason}\n")
                    said = reason
                if stopped.wait(POLL_SECONDS):
                    raise ValueError("The run stopped before GitHub's half finished.")
    except (GitHostError, ValidationError, ValueError, OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"GitHub bed qualification refused for {revision}. {error}") from None
