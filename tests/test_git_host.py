import json
import runpy
import secrets
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import MagicMock
from uuid import uuid4

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from githubkit import GitHub
from githubkit.exception import RequestError, RequestFailed
from httpx import Request

from launchplane import git_host, git_work
from launchplane.down_alert import eastern_time
from launchplane.git_host import (
    PREVIEW_COMMENT,
    BuildNotPublished,
    CannotComment,
    GitHostError,
    NotABuild,
    ProductionBuild,
    PublishedCommits,
    VerifiedBuild,
    main_build,
    newest_update,
    publish_preview_comment,
    published_build,
    published_commits,
    reader,
    verified_manifest,
    verify_run,
)
from launchplane.product import Product
from launchplane.steps import Stop
from launchplane.workflow import Publisher
from tests import odoo_probe
from tests.odoo_product import TK
from tests.recorded_git_host import (
    IMAGE,
    LATER_RUN,
    REPOSITORY,
    RUN,
    WORKFLOW,
    answers,
    build_of,
    made_on_the_bed,
    publishing_job,
    serve,
    zipped,
)

type Runs = dict[int, dict[str, Any]]
FORK = "someone/odoo-tenant-tk"
PUBLISHER = Publisher(repository=REPOSITORY, workflow=WORKFLOW, image=IMAGE)


@pytest.fixture
def builds_from() -> Iterator[Callable[[Runs], GitHub[Any]]]:
    servers: list[ThreadingHTTPServer] = []

    def builds(runs: Runs) -> GitHub[Any]:
        servers.append(serve(runs, 0))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return GitHub(base_url=f"http://127.0.0.1:{servers[-1].server_port}")

    yield builds
    for server in servers:
        server.shutdown()


@pytest.mark.parametrize("with_app", [False, True], ids=["anonymous", "app"])
def test_bed_run_verification_uses_the_recorded_publisher_on_both_reader_paths(
    with_app: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builds_from: Callable[[Runs], GitHub[Any]]
) -> None:
    reader_dir = tmp_path / "reader"
    reader_dir.mkdir()
    if with_app:
        (reader_dir / "installation-id").write_text("42")
    publisher = tmp_path / "publisher"
    publisher.mkdir()
    run = 1
    image = "ghcr.io/example/local-bed"
    build = f"{image}@sha256:{'a' * 64}"
    with builds_from({run: made_on_the_bed(run, build)}) as client:
        (publisher / "url").write_text(str(client.config.base_url))
        monkeypatch.setattr(odoo_probe, "HOLDS", tmp_path)
        monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(reader_dir))
        monkeypatch.setenv("LAUNCHPLANE_GIT_HOST", "http://127.0.0.1:1")
        monkeypatch.setattr(git_host, "reader", odoo_probe.use_recorded_publisher(git_host.reader))
        monkeypatch.setattr(git_host, "public_reader", odoo_probe.use_recorded_publisher(git_host.public_reader))
        assert published_build(Publisher(REPOSITORY, WORKFLOW, image), run).image == build


def test_a_publishing_run_is_the_image_its_manifest_names_by_digest(builds_from: Callable[[Runs], GitHub[Any]]) -> None:
    builds = builds_from(answers())
    assert verify_run(builds, PUBLISHER, RUN).image == build_of(RUN)
    assert verify_run(builds, PUBLISHER, LATER_RUN).image == build_of(LATER_RUN) != build_of(RUN)
    assert verify_run(builds, PUBLISHER, RUN).commit == TIP


@pytest.mark.parametrize(
    "change, head, repository, allowed",
    [
        (7, answers()[RUN]["run"]["head_sha"], answers()[RUN]["run"]["repository"]["id"], True),
        (8, answers()[RUN]["run"]["head_sha"], answers()[RUN]["run"]["repository"]["id"], False),
        (7, "0" * 40, answers()[RUN]["run"]["repository"]["id"], False),
        (7, answers()[RUN]["run"]["head_sha"], 0, False),
    ],
)
def test_a_preview_requires_the_run_to_prove_its_pull_request(
    change: int, head: str, repository: int, allowed: bool, builds_from: Callable[[Runs], GitHub[Any]]
) -> None:
    runs = answers()
    run = runs[RUN]["run"]
    run["pull_requests"] = [
        {
            "id": 123,
            "number": change,
            "url": "https://api.github.com/repos/owner/repo/pulls/7",
            "head": {"ref": "change", "sha": head, "repo": {"id": repository, "name": "repo", "url": run["repository"]["url"]}},
            "base": {
                "ref": "main",
                "sha": "a" * 40,
                "repo": {"id": run["repository"]["id"], "name": "repo", "url": run["repository"]["url"]},
            },
        }
    ]
    with builds_from(runs) as client:
        if allowed:
            assert verify_run(client, PUBLISHER, RUN, preview=7).image == build_of(RUN)
        else:
            with pytest.raises(NotABuild, match="does not verify the head"):
                verify_run(client, PUBLISHER, RUN, preview=7)


def test_a_run_without_a_pull_request_cannot_admit_a_preview(builds_from: Callable[[Runs], GitHub[Any]]) -> None:
    with pytest.raises(NotABuild, match="does not verify the head"):
        verify_run(builds_from(answers()), PUBLISHER, RUN, preview=7)


TIP = str(answers()[RUN]["run"]["head_sha"])
ATTEMPT = 2
RUN_PATH = f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW.rsplit('/', 1)[-1]}/runs"
JOB_PATH = f"/repos/{REPOSITORY}/actions/runs/{RUN}/attempts/{ATTEMPT}/jobs"


class PublicActions(NamedTuple):
    run: dict[str, Any]
    job: dict[str, Any]
    queries: list[str]
    client: GitHub[Any]


@pytest.fixture
def public_actions() -> Iterator[PublicActions]:
    run = answers()[RUN]["run"] | {"run_attempt": ATTEMPT}
    job = publishing_job(run, build_of(RUN).split("@")[1])
    queries: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET" and "Authorization" not in request.headers
        path = request.url.path
        queries.append(path)
        if path == f"/repos/{REPOSITORY}/actions/runs/{RUN}":
            return httpx2.Response(200, json=run)
        if path == RUN_PATH:
            assert request.url.params["head_sha"] == TIP
            runs = [run] if run else []
            return httpx2.Response(200, json={"total_count": len(runs), "workflow_runs": runs})
        if path == JOB_PATH:
            return httpx2.Response(200, json={"total_count": 1, "jobs": [job]})
        pytest.fail(f"Unexpected public Actions read: {path}")

    with GitHub(transport=httpx2.MockTransport(respond), http_cache=False) as client:
        yield PublicActions(run, job, queries, client)


def test_the_retired_control_command_cannot_start_a_separate_production_lookup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def lookup() -> None:
        pytest.fail("The retired selector contacted the git host without a bed pass.")

    monkeypatch.setattr("launchplane.git_host.public_reader", lookup)
    command = Path(__file__).resolve().parents[1] / "src/launchplane/control_release.py"
    monkeypatch.setattr(sys, "argv", [str(command), "a" * 40])
    runpy.run_path(str(command), run_name="__main__")

    assert not capsys.readouterr().out


def test_production_reads_the_published_digest_for_the_exact_attempt_without_a_key(public_actions: PublicActions) -> None:
    _, _, queries, client = public_actions
    assert main_build(client, PUBLISHER, TIP) == ProductionBuild(RUN, ATTEMPT, build_of(RUN))
    assert queries == [RUN_PATH, JOB_PATH]


@pytest.fixture
def no_app(public_actions: PublicActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PublicActions:
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    monkeypatch.setattr("launchplane.git_host.public_reader", lambda: nullcontext(public_actions.client))
    return public_actions


@pytest.mark.usefixtures("no_app")
def test_a_public_run_without_an_app_uses_its_own_successful_attempt() -> None:
    assert published_build(PUBLISHER, RUN).image == build_of(RUN)


@pytest.mark.parametrize("setup", ["partial", "missing mount", "preview"])
def test_only_an_empty_reader_mount_on_a_non_preview_move_allows_public_verification(
    setup: str, no_app: PublicActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if setup == "partial":
        (tmp_path / "installation-id").write_text("42")
    elif setup == "missing mount":
        monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path / "missing"))
    with pytest.raises(GitHostError):
        published_build(PUBLISHER, RUN, preview=7 if setup == "preview" else None)
    assert not no_app.queries


@pytest.mark.parametrize("fault", ["different run", "different workflow", "no digest", "earlier attempt"])
def test_a_public_run_cannot_supply_an_unverified_image(fault: str, no_app: PublicActions) -> None:
    if fault == "different run":
        no_app.run["id"] = LATER_RUN
    elif fault == "different workflow":
        no_app.run["path"] = "unrelated.yml"
    elif fault == "no digest":
        no_app.job["steps"] = []
    elif fault == "earlier attempt":
        no_app.job["run_attempt"] = ATTEMPT - 1
    with pytest.raises(NotABuild):
        published_build(PUBLISHER, RUN)


@pytest.mark.parametrize("change", [{"event": "pull_request"}, {"head_branch": "preview"}, {"head_sha": "0" * 40}])
def test_production_refuses_a_run_outside_the_current_main_push(change: dict[str, object], public_actions: PublicActions) -> None:
    run, _, queries, client = public_actions
    run.update(change)
    with pytest.raises(NotABuild, match="selected main commit"):
        main_build(client, PUBLISHER, TIP)
    assert queries == [RUN_PATH]


def test_no_image_lookup_for_an_unsuccessful_run(public_actions: PublicActions) -> None:
    run, _, queries, client = public_actions
    run["conclusion"] = "failure"
    with pytest.raises(BuildNotPublished):
        main_build(client, PUBLISHER, TIP)
    assert queries == [RUN_PATH]


@pytest.mark.parametrize(
    ("fault", "reason"),
    [("no run", "no CI push run"), ("queued", "queued"), ("failed", "failure"), ("no digest", "no image digest")],
)
def test_lookup_explains_why_the_image_is_unavailable(fault: str, reason: str, public_actions: PublicActions) -> None:
    if fault == "no run":
        public_actions.run.clear()
    elif fault == "queued":
        public_actions.run.update(status="queued", conclusion=None)
    elif fault == "failed":
        public_actions.run["conclusion"] = "failure"
    else:
        public_actions.job["steps"] = []
    with pytest.raises(BuildNotPublished, match=reason):
        main_build(public_actions.client, PUBLISHER, TIP)


@pytest.mark.parametrize("change", [{"run_attempt": 1}, {"head_sha": "0" * 40}, {"conclusion": "failure"}])
def test_production_refuses_a_job_outside_the_successful_attempt(change: dict[str, object], public_actions: PublicActions) -> None:
    _, job, _, client = public_actions
    job.update(change)
    with pytest.raises(NotABuild, match="successful production publishing job"):
        main_build(client, PUBLISHER, TIP)


@pytest.mark.parametrize("fault", ["duplicate", "tag"])
def test_production_refuses_ambiguous_or_invalid_digests(fault: str, public_actions: PublicActions) -> None:
    _, job, _, client = public_actions
    if fault == "duplicate":
        job["steps"].append(job["steps"][0])
    else:
        job["steps"][0]["name"] = "Production image latest"
    with pytest.raises(NotABuild, match="one production image digest"):
        main_build(client, PUBLISHER, TIP)


def with_run(change: dict[str, object]) -> Runs:
    runs = answers()
    runs[RUN]["run"] |= change
    return runs


def with_manifest(change: dict[str, object]) -> Runs:
    runs = answers()
    runs[RUN]["manifest"] |= change
    return runs


def without_a_manifest() -> Runs:
    runs = answers()
    runs[RUN]["artifacts"] = {"total_count": 0, "artifacts": []}
    return runs


REFUSED: dict[str, tuple[Runs, str]] = {
    "a run that passed and published nothing": (without_a_manifest(), "published no image"),
    "a manifest of an earlier attempt than the run's last": (with_run({"run_attempt": 2}), "no manifest for attempt 2"),
    "a run whose commit is of a fork": (
        with_run({"head_repository": answers()[RUN]["run"]["head_repository"] | {"full_name": FORK}}),
        f"the repository of its commit is {FORK}, not cbusillo/odoo-tenant-tk",
    ),
    "a run the git host answers as another repository's": (
        with_run({"repository": answers()[RUN]["run"]["repository"] | {"full_name": FORK}}),
        f"its repository is {FORK}, not cbusillo/odoo-tenant-tk",
    ),
    "a run of another workflow": (with_run({"path": ".github/workflows/other.yml"}), "its workflow is .github/workflows/other.yml"),
    "a run that failed": (with_run({"conclusion": "failure"}), "its conclusion is failure, not success"),
    "a manifest for another commit": (with_manifest({"source_commit": "0" * 40}), "the commit in its manifest is 0000"),
    "a manifest that names another image repository": (
        with_manifest({"image": {"repository": "ghcr.io/someone/else", "digest": "sha256:" + "0" * 64}}),
        "the image repository in its manifest is ghcr.io/someone/else, not ghcr.io/cbusillo/odoo-tenant-tk",
    ),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_run_that_is_not_a_build_of_the_product_is_refused(name: str, builds_from: Callable[[Runs], GitHub[Any]]) -> None:
    runs, why = REFUSED[name]
    with pytest.raises(NotABuild, match=why):
        verify_run(builds_from(runs), PUBLISHER, RUN)


UNREAD: dict[str, tuple[Runs, int]] = {
    "a run the git host does not have": (answers(), 1),
    "a manifest whose digest is a tag": (
        with_manifest({"image": {"repository": "ghcr.io/cbusillo/odoo-tenant-tk", "digest": "latest"}}),
        RUN,
    ),
    "a manifest that names no image": (with_manifest({"image": {}}), RUN),
    **{
        f"a manifest whose digest is {digest}": (with_manifest({"image": {"repository": IMAGE, "digest": digest}}), RUN)
        for digest in (
            "sha256:" + "0" * 63,
            "sha256:" + "0" * 65,
            "sha256:" + "Z" * 64,
            "sha256:" + "0" * 64 + "\n",
            "sha512:" + "0" * 64,
        )
    },
}


@pytest.mark.parametrize("name", UNREAD)
def test_what_cannot_be_read_as_a_run_and_its_manifest_verifies_nothing(
    name: str, builds_from: Callable[[Runs], GitHub[Any]]
) -> None:
    runs, run = UNREAD[name]
    with pytest.raises(GitHostError, match="no build was verified and nothing was changed") as refused:
        verify_run(builds_from(runs), PUBLISHER, run)
    assert not isinstance(refused.value, NotABuild)


def test_an_expired_manifest_leaves_the_published_digest_unknown(builds_from: Callable[[Runs], GitHub[Any]]) -> None:
    runs = answers()
    runs[RUN]["artifacts"]["artifacts"][0]["expired"] = True
    with pytest.raises(GitHostError, match="expired") as refused:
        verify_run(builds_from(runs), PUBLISHER, RUN)
    assert not isinstance(refused.value, NotABuild)


def test_a_build_given_as_text_is_refused_for_a_product_whose_builds_are_runs() -> None:
    for build, run in ((build_of(RUN), None), (build_of(RUN), RUN), (None, None)):
        refused = TK.named_build("tk", build, run)
        assert isinstance(refused, Stop) and "names its build as" in refused.reason


def test_a_product_that_does_not_say_where_its_builds_come_from_names_an_image_and_never_a_run() -> None:
    plain = Product()
    assert plain.named_build("site", "site:a") == "site:a"
    for build, run in ((None, RUN), ("site:a", RUN), (None, None)):
        refused = plain.named_build("site", build, run)
        assert isinstance(refused, Stop) and "names its build as" in refused.reason


@pytest.fixture
def publisher_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    app_id = str(uuid4().int >> 96)
    (tmp_path / "private-key.pem").write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    (tmp_path / "app-id").write_text(app_id)
    (tmp_path / "installation-id").write_text("12")
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    return key, app_id


def test_reader_signs_in_and_uses_repository_scoped_read_access(publisher_app: tuple[rsa.RSAPrivateKey, str]) -> None:
    key, app_id = publisher_app
    token = secrets.token_urlsafe()
    installations: list[str] = []
    run = answers()[RUN]
    artifact = run["artifacts"]["artifacts"][0]["id"]

    def respond(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "POST" and path == "/app/installations/12/access_tokens":
            claims = jwt.decode(request.headers["Authorization"].removeprefix("Bearer "), key.public_key(), algorithms=["RS256"])
            assert claims["iss"] == app_id
            assert json.loads(request.content) == {"repositories": [REPOSITORY.split("/")[1]], "permissions": {"actions": "read"}}
            installations.append(path)
            return httpx2.Response(201, json={"token": token, "expires_at": "2099-01-01T00:00:00Z"})
        if request.url.host == "artifact.invalid":
            assert "Authorization" not in request.headers
            return httpx2.Response(200, content=zipped(run["manifest"]))
        assert request.headers["Authorization"] == f"token {token}"
        if path.endswith(f"/artifacts/{artifact}/zip"):
            return httpx2.Response(302, headers={"Location": "https://artifact.invalid/download"})
        if path.endswith("/artifacts"):
            return httpx2.Response(200, json=run["artifacts"])
        assert path.endswith(f"/runs/{RUN}")
        return httpx2.Response(200, json=run["run"])

    client = reader(REPOSITORY)
    client.config = replace(client.config, transport=httpx2.MockTransport(respond))
    with client:
        assert verify_run(client, PUBLISHER, RUN).image == build_of(RUN)
    assert len(installations) == 1


@pytest.mark.usefixtures("publisher_app")
@pytest.mark.parametrize(
    ("issue_token_status", "denied", "retry_after"),
    [
        (HTTPStatus.CREATED, False, None),
        (HTTPStatus.UNPROCESSABLE_ENTITY, True, None),
        (HTTPStatus.FORBIDDEN, True, None),
        (HTTPStatus.TOO_MANY_REQUESTS, False, 90),
        (HTTPStatus.BAD_GATEWAY, False, None),
    ],
)
def test_work_counts_keep_pull_requests_when_the_issue_token_fails(
    monkeypatch: pytest.MonkeyPatch, *, issue_token_status: HTTPStatus, denied: bool, retry_after: int | None
) -> None:
    head, number = "a" * 40, 7
    issues_scope = {"issues": "read"}
    scopes: list[dict[str, str]] = []
    tokens = {name: secrets.token_urlsafe() for name in ("issues", "changes")}
    open_change: dict[str, Any] = {
        "number": number,
        "headRefOid": head,
        "baseRefName": "main",
        "isDraft": False,
        "mergeStateStatus": "CLEAN",
        "reviewDecision": None,
        "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
    }
    open_issue: dict[str, Any] = {
        "number": 8,
        "title": "Review the draft",
        "author": {"login": "cbusillo"},
        "createdAt": "2026-12-31T00:00:00Z",
        "lastEditedAt": None,
        "body": "## Current Status\nNext actor: person:director",
        "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
    }
    complete = {"pageInfo": {"hasNextPage": False}}
    records: dict[str, tuple[str, dict[str, Any]]] = {
        git_work.COUNTS.strip(): ("changes", {"isPrivate": True, "pullRequests": {"totalCount": 1}}),
        git_work.OPEN_CHANGES.strip(): (
            "changes",
            {"defaultBranchRef": {"name": "main"}, "pullRequests": complete | {"totalCount": 1, "nodes": [open_change]}},
        ),
        git_work.OPEN_ISSUES.strip(): ("issues", {"issues": complete | {"totalCount": 1, "nodes": [open_issue]}}),
        git_work.ISSUE_HISTORY.strip(): ("issues", {"issues": complete | {"totalCount": 0, "nodes": []}}),
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        data = json.loads(request.content)
        if request.url.path.endswith("/access_tokens"):
            assert data["repositories"] == [REPOSITORY.partition("/")[2]]
            scope = data["permissions"]
            scopes.append(scope)
            if scope == issues_scope:
                if issue_token_status != HTTPStatus.CREATED:
                    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
                    return httpx2.Response(issue_token_status, headers=headers, json={"message": "Issue token could not be issued"})
                token = tokens["issues"]
            else:
                token = tokens["changes"]
            return httpx2.Response(201, json={"token": token, "expires_at": "2099-01-01T00:00:00Z"})
        assert request.url.path == "/graphql"
        expected, fields = records[data["query"].strip()]
        assert request.headers["Authorization"] == f"token {tokens[expected]}"
        return httpx2.Response(200, json={"data": {"repository": {"nameWithOwner": REPOSITORY, **fields}}})

    monkeypatch.setattr(git_host, "GitHub", partial(GitHub, transport=httpx2.MockTransport(respond)))
    answer = git_work.read_work(REPOSITORY, threading.Event(), {number: git_work.MergeReading(head, ready=True)})
    changes_scope, counts_scope = scopes
    assert "issues" not in changes_scope
    assert set(changes_scope.values()) == {"read"}
    assert counts_scope == issues_scope
    assert answer.changes == 1
    assert answer.finished is not None
    assert answer.finished.waiting == 1
    assert answer.issues == (1 if issue_token_status == HTTPStatus.CREATED else None)
    assert answer.issues_denied is denied
    assert answer.retry_after == retry_after
    assert not answer.repository_denied


def test_preview_comment_reuses_only_the_apps_comment_after_a_lost_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    app = SimpleNamespace(id=17)
    client = MagicMock()
    client.__enter__.return_value = client
    client.auth.app_id = app.id
    repository = SimpleNamespace(id=42, full_name=REPOSITORY)
    pull = client.rest.pulls.get.return_value.parsed_data
    pull.number, pull.state, pull.base.repo, pull.head.repo = 7, "open", repository, repository
    impostor = SimpleNamespace(id=79, body=f"{PREVIEW_COMMENT}\nImpersonated", performed_via_github_app=None)
    comments = [impostor]
    client.rest.paginate.return_value = comments
    issues = client.rest.issues
    github = MagicMock(return_value=client)
    monkeypatch.setattr("launchplane.git_host.app_client", github)

    def create_comment(_owner: str, _name: str, _number: int, *, data: dict[str, str]) -> None:
        comments.append(SimpleNamespace(id=80, body=data["body"], performed_via_github_app=app))
        raise GitHostError("The reply was lost.")

    issues.create_comment.side_effect = create_comment
    with pytest.raises(GitHostError):
        publish_preview_comment(REPOSITORY, pull.number, "Awake")
    assert publish_preview_comment(REPOSITORY, pull.number, "Awake")
    issues.create_comment.assert_called_once()
    issues.update_comment.assert_not_called()
    assert publish_preview_comment(REPOSITORY, pull.number, "Paused")
    issues.update_comment.assert_called_once_with(
        *REPOSITORY.split("/"), comments[1].id, data={"body": f"{PREVIEW_COMMENT}\nPaused"}
    )
    pull.head.repo = SimpleNamespace(id=43, full_name=FORK)
    assert not publish_preview_comment(REPOSITORY, pull.number, "Awake")
    assert issues.update_comment.call_count == 1


def test_an_app_that_can_only_read_is_told_apart_from_a_git_host_that_did_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    token, comment = "/app/installations/1/access_tokens", "/repos/example/site/issues/7/comments"
    for path, status, expected in ((token, 422, CannotComment), (token, 502, RequestError), (comment, 422, RequestError)):
        failed = RequestFailed(MagicMock(status_code=status, raw_request=Request("POST", f"https://api.github.com{path}")))
        monkeypatch.setattr("launchplane.git_host.app_client", MagicMock(side_effect=RequestError(failed)))
        with pytest.raises(expected):
            publish_preview_comment(REPOSITORY, 7, "Awake")


def test_publication_rechecks_the_exact_repository_head_attempt_and_change(
    builds_from: Callable[[Runs], GitHub[Any]],
) -> None:
    from launchplane.git_host import PublicationTarget

    fixtures = answers()
    run = fixtures[RUN]["run"]
    number, repository = 7, {"id": run["repository"]["id"], "name": "repo", "url": run["repository"]["url"]}
    run["event"] = "pull_request"
    run["pull_requests"] = [
        {
            "id": 123,
            "number": number,
            "url": f"{run['repository']['url']}/pulls/{number}",
            "head": {"ref": "change", "sha": run["head_sha"], "repo": repository},
            "base": {"ref": "main", "sha": "0" * 40, "repo": repository},
        }
    ]
    expected = PublicationTarget(run["repository"]["id"], run["head_sha"], number, run["run_attempt"])
    with builds_from(fixtures) as client:
        assert verified_manifest(client, PUBLISHER, RUN, expected=expected).digest == fixtures[RUN]["manifest"]["image"]["digest"]
        for mismatch in (
            replace(expected, repository_id=1),
            replace(expected, head="a" * 40),
            replace(expected, attempt=99),
            replace(expected, change=1),
        ):
            with pytest.raises(NotABuild):
                verified_manifest(client, PUBLISHER, RUN, expected=mismatch)


def test_every_push_close_and_finished_build_changes_what_a_look_at_previews_sees(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr(git_host, "reader", MagicMock(return_value=nullcontext(client)))

    def seen(opened: dict[int, str], finished: list[tuple[int, int]]) -> git_host.PreviewSigns:
        changes = [SimpleNamespace(number=number, head=SimpleNamespace(sha=sha)) for number, sha in opened.items()]
        client.rest.pulls.list.return_value.parsed_data = changes
        runs = [SimpleNamespace(id=run, run_attempt=attempt) for run, attempt in finished]
        client.rest.actions.list_workflow_runs.return_value.parsed_data.workflow_runs = runs
        return git_host.preview_signs(PUBLISHER)

    before = seen({7: "a", 8: "b"}, [(92, 1)])
    assert before == seen({8: "b", 7: "a"}, [(92, 1)])
    older_build_finished_later = seen({7: "a", 8: "b"}, [(92, 1), (91, 1)])
    pushed, closed, built_again = seen({7: "c", 8: "b"}, [(92, 1)]), seen({7: "a"}, [(92, 1)]), seen({7: "a", 8: "b"}, [(92, 2)])
    assert before not in (older_build_finished_later, pushed, closed, built_again)


def test_one_unconfirmed_preview_does_not_hide_other_closed_changes() -> None:
    from unittest.mock import MagicMock

    from githubkit.exception import GitHubException

    from launchplane.git_host import EventSource, PreviewChange

    client = MagicMock()
    repository = client.rest.repos.get.return_value.parsed_data
    repository.id, repository.full_name, repository.default_branch = 42, REPOSITORY, "main"
    active = MagicMock(number=7, state="open")
    active.base.repo.id, active.head.repo.id, active.head.sha = 42, 42, "head"
    client.rest.paginate.return_value = [active]
    retired = MagicMock(number=9, state="closed")
    retired.base.repo.id = 42

    def read_change(_owner: str, _repo: str, number: int) -> MagicMock:
        if number == 8:
            raise GitHubException("Change unavailable")
        return MagicMock(parsed_data=retired)

    client.rest.pulls.get.side_effect = read_change
    changes = EventSource(client, PUBLISHER, 42).previews({7, 8, 9})
    assert changes.opened == [PreviewChange(7, "head", True)]
    assert changes.closed == {9}
    assert changes.unconfirmed == {8}


@pytest.mark.parametrize("signed_in", [False, True], ids=["anonymous", "app"])
def test_an_update_is_the_newest_published_run_and_what_merged_since_the_live_one(
    signed_in: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = datetime(2026, 12, 20, tzinfo=UTC)
    unpublished, ready, live = (
        SimpleNamespace(id=run, head_sha=sha, updated_at=built, created_at=built)
        for run, sha in ((9, "unpublished"), (8, "ready"), (3, "live"))
    )

    def merged(title: str, head: str, day: int, branch: str = "work/change") -> SimpleNamespace:
        at = built + timedelta(days=day)
        return SimpleNamespace(title=title, body=None, merged_at=at, updated_at=at, head=SimpleNamespace(sha=head, ref=branch))

    def closed_changes() -> Iterator[SimpleNamespace]:
        yield merged("Batch", "train", 3, "launchplane/train/owner/site")
        yield merged("Older change", "one", 1)
        yield merged("Newer change", "two", 2)
        yield merged("Waiting for a build", "unpublished", 4)
        yield merged("Already live", "live", -1)
        pytest.fail("Changes older than the live build were read.")

    client = MagicMock()
    client.rest.actions.list_workflow_runs.return_value.parsed_data.workflow_runs = [unpublished, ready]
    client.rest.actions.get_workflow_run.return_value.parsed_data = live
    commits = [SimpleNamespace(sha=sha) for sha in ("one", "two", "train", "ready")]

    def pages(read: object, *_args: object, **_named: object) -> Iterable[SimpleNamespace]:
        return commits if read is client.rest.repos.compare_commits else closed_changes()

    client.rest.paginate.side_effect = pages

    failure = NotABuild("This run published nothing.")
    if signed_in:
        (tmp_path / "installation-id").write_text("42")
    monkeypatch.setattr(git_host, "reader" if signed_in else "public_reader", MagicMock(return_value=nullcontext(client)))
    monkeypatch.setattr(git_host, "verify_run", MagicMock(side_effect=[failure, VerifiedBuild(build_of(RUN), ready.head_sha)] * 3))
    image = ProductionBuild(ready.id, 1, build_of(RUN))
    monkeypatch.setattr(git_host, "production_build", MagicMock(side_effect=[failure, image] * 3))
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    found = newest_update(PUBLISHER, live.id)
    assert found is not None and (found.run, found.build, found.newer, found.commit) == (
        ready.id,
        build_of(RUN),
        True,
        ready.head_sha,
    )
    assert [change.title for change in found.changes] == ["Newer change", "Older change"]
    gone = RequestFailed(MagicMock(status_code=404))
    client.rest.actions.get_workflow_run.side_effect = gone
    unknown = newest_update(PUBLISHER, live.id)
    assert unknown is not None and unknown.newer and not unknown.changes
    client.rest.actions.get_workflow_run.side_effect = None
    commits.clear()
    current = newest_update(PUBLISHER, live.id)
    assert current is not None and not current.newer


def test_a_run_that_is_gone_leaves_its_commit_and_the_count_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    client = MagicMock()
    monkeypatch.setattr(git_host, "public_reader", MagicMock(return_value=nullcontext(client)))
    heads = {3: "live", 8: "tested"}

    def run_of(_owner: str, _name: str, run: int) -> SimpleNamespace:
        if run not in heads:
            raise RequestFailed(MagicMock(status_code=404))
        return SimpleNamespace(parsed_data=SimpleNamespace(head_sha=heads[run]))

    client.rest.actions.get_workflow_run.side_effect = run_of
    client.rest.repos.compare_commits.return_value.parsed_data.ahead_by = 4
    assert published_commits(PUBLISHER, 3, 8) == PublishedCommits("live", "tested", 4)
    assert client.rest.repos.compare_commits.call_args.args[2] == "live...tested"
    assert published_commits(PUBLISHER, 2, 8) == PublishedCommits("", "tested")
    assert published_commits(PUBLISHER, None, None) == PublishedCommits()
    client.rest.repos.compare_commits.side_effect = RequestFailed(MagicMock(status_code=502))
    with pytest.raises(GitHostError):
        published_commits(PUBLISHER, 3, 8)


def test_a_refused_read_names_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    client = MagicMock()
    for name in ("reader", "public_reader"):
        monkeypatch.setattr(git_host, name, MagicMock(return_value=nullcontext(client)))

    def refusal(status: int, **headers: str) -> str:
        named = {header.replace("_", "-"): value for header, value in headers.items()}
        client.rest.repos.get.side_effect = RequestFailed(MagicMock(status_code=status, headers=named))
        with pytest.raises(GitHostError) as refused:
            newest_update(PUBLISHER, 3)
        return str(refused.value)

    resets = datetime.now(UTC) + timedelta(minutes=20)
    limited = refusal(403, x_ratelimit_remaining="0", x_ratelimit_reset=str(int(resets.timestamp())))
    assert eastern_time(resets, datetime.now(UTC)) in limited
    private = refusal(404)
    assert PUBLISHER.repository in private
    (tmp_path / "installation-id").write_text("42")
    not_shared = refusal(404)
    not_permitted = refusal(422)
    assert all(permission in not_permitted for permission in ("Actions", "Contents", "Pull requests"))
    reasons = [limited, private, not_shared, not_permitted, refusal(401), refusal(500)]
    assert len(set(reasons)) == len(reasons)
