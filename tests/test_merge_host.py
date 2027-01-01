import base64
import hashlib
import json
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from githubkit import GitHub

from launchplane.git_host import (
    Change,
    GitHostError,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    NoMergeKey,
    RepositoryIdentity,
    Standing,
    change_standing,
    merge_client,
    merge_host,
    repository_numbers,
    review_host,
)
from launchplane.workflow import Publisher

FIXTURE = RepositoryIdentity(repository="fixture/site", repository_id=42)
REPOSITORY = f"/repos/{FIXTURE.repository}"
BASE = "a" * 40


def merge_setting(allowed: bool) -> httpx2.Response:
    return httpx2.Response(200, json={"data": {"repository": {"mergeCommitAllowed": allowed}}})


@pytest.mark.parametrize(
    ("target", "default", "base", "reason"),
    (
        ("release", "main", BASE, "Changed target"),
        ("main", "release", BASE, "Changed target"),
        ("main", "main", "d" * 40, "default branch moved"),
    ),
)
def test_write_rechecks_the_change_target_and_base_before_sending(target: str, default: str, base: str, reason: str) -> None:
    change = Change(42, "Fixture", "main", BASE, "b" * 40, "open", MergeReadiness.READY, "c" * 40, False, "main")
    calls: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        return httpx2.Response(
            200,
            json={
                "number": change.number,
                "base": {"ref": target, "sha": base, "repo": {"id": FIXTURE.repository_id, "default_branch": default}},
                "head": {"sha": change.head, "repo": {"id": FIXTURE.repository_id}},
                "title": change.title,
                "body": None,
                "user": {"login": "someone"},
                "state": "open",
                "draft": False,
                "merged": False,
                "mergeable_state": "clean",
                "merge_commit_sha": change.candidate,
            },
        )

    with GitHub(transport=httpx2.MockTransport(respond)) as client, pytest.raises(MergeRefused, match=reason):
        MergeHost(client, FIXTURE).confirm_change(change)
    assert calls == ["GET"]


@pytest.mark.parametrize(
    ("name", "identity", "merge_commits", "allowed"),
    (
        (FIXTURE.repository.upper(), FIXTURE.repository_id, True, True),
        (FIXTURE.repository, FIXTURE.repository_id + 1, True, False),
        ("other/site", FIXTURE.repository_id, True, False),
        (FIXTURE.repository, FIXTURE.repository_id, False, False),
    ),
)
def test_fixture_scope_checks_repository_name_id_and_merge_commits(
    name: str, identity: int, merge_commits: bool, allowed: bool
) -> None:
    fixture = {
        "id": FIXTURE.repository_id,
        "full_name": FIXTURE.repository,
        "node_id": "fixture",
        "default_branch": "main",
        "fork": False,
    }
    scope = {"total_count": 1, "repositories": [{"id": identity, "full_name": name}]}

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            return merge_setting(merge_commits)
        answer = scope if request.url.path == "/installation/repositories" else fixture
        return httpx2.Response(200, json=answer)

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        if allowed:
            host.require_own_repository()
        else:
            with pytest.raises(MergeRefused):
                host.require_own_repository()


@pytest.fixture
def merge_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "private-key.pem").write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    (tmp_path / "app-id").write_text(str(uuid4().int % 10**9))
    (tmp_path / "installation-id").write_text("12")
    monkeypatch.setattr("launchplane.git_host.MERGE_CREDENTIAL", tmp_path)
    monkeypatch.setenv("LAUNCHPLANE_READER_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PLATFORM_INSTANCE", "prod")
    return tmp_path


@pytest.mark.usefixtures("merge_app")
@pytest.mark.parametrize("installed", [True, False])
def test_only_a_merge_asks_to_write_and_for_one_repository(installed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    grants: list[dict[str, Any]] = []
    refusal = {"message": "The repository is not accessible to the installation.", "documentation_url": "https://docs.github.com"}
    repository = {
        "id": FIXTURE.repository_id,
        "full_name": FIXTURE.repository,
        "node_id": "fixture",
        "default_branch": "main",
        "fork": False,
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/access_tokens"):
            grants.append(json.loads(request.content))
            granted = {"token": "short-lived", "expires_at": "2099-01-01T00:00:00Z"}
            return httpx2.Response(201, json=granted) if installed else httpx2.Response(422, json=refusal)
        if request.url.path == "/graphql":
            return merge_setting(True)
        scope = {"total_count": 1, "repositories": [repository]}
        return httpx2.Response(200, json=scope if request.url.path == "/installation/repositories" else repository)

    monkeypatch.setattr("launchplane.git_host.GitHub", partial(GitHub, transport=httpx2.MockTransport(respond)))
    if installed:
        with merge_host(FIXTURE.repository) as host:
            assert (host.identity, host.target) == (FIXTURE, "main")
    else:
        with pytest.raises(MergeRefused, match=f"can't reach {FIXTURE.repository}"):
            merge_host(FIXTURE.repository).__enter__()
    if installed:
        with merge_host(FIXTURE.repository, "inspect"):
            assert "write" not in grants.pop()["permissions"].values()
    [grant] = grants
    assert grant["repositories"] == ["site"]
    assert {name for name, level in grant["permissions"].items() if level == "write"} == {
        "contents",
        "pull_requests",
        "workflows",
    }


@pytest.mark.parametrize(("instance", "own"), [("prod", "private-key.pem"), ("", "installation-token")])
def test_each_install_ignores_the_other_kinds_merge_credential(
    instance: str, own: str, merge_app: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLATFORM_INSTANCE", instance)
    (merge_app / "installation-token").write_text("short-lived")
    assert merge_client(FIXTURE.repository, "merge")
    (merge_app / own).unlink()
    with pytest.raises(NoMergeKey):
        merge_client(FIXTURE.repository, "merge")


@pytest.mark.usefixtures("merge_app")
def test_a_renamed_repository_keeps_its_number_and_a_missing_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    grants: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/access_tokens"):
            grants.append(json.loads(request.content))
            return httpx2.Response(201, json={"token": "short-lived", "expires_at": "2099-01-01T00:00:00Z"})
        if path == "/repos/fixture/old-site":
            return httpx2.Response(301, headers={"Location": "https://api.github.com/repositories/42"})
        assert request.headers["Authorization"] == "token short-lived"
        found = path in ("/repositories/42", REPOSITORY)
        return httpx2.Response(200, json={"id": 42}) if found else httpx2.Response(404, json={"message": "Not Found"})

    monkeypatch.setattr("launchplane.git_host.GitHub", partial(GitHub, transport=httpx2.MockTransport(respond)))
    assert repository_numbers([FIXTURE.repository, "fixture/old-site"]) == {FIXTURE.repository: 42, "fixture/old-site": 42}
    with pytest.raises(MergeRefused, match="fixture/gone"):
        repository_numbers([FIXTURE.repository, "fixture/gone"])
    assert all(grant == {"permissions": {"metadata": "read"}} for grant in grants)


def test_a_review_reads_its_repository_with_the_read_only_app_and_keeps_its_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = {"full_name": FIXTURE.repository, "id": FIXTURE.repository_id}
    asked: list[tuple[str, bool]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        if request.url.path == REPOSITORY:
            return httpx2.Response(200, json=repository)
        return httpx2.Response(200, json={"number": 1, "base": {"repo": {"id": 43}}, "head": {"sha": BASE}, "body": "Note"})

    def read_only(name: str, *, events: bool = False) -> GitHub[Any]:
        asked.append((name, events))
        return GitHub(transport=httpx2.MockTransport(respond), http_cache=False)

    monkeypatch.setattr("launchplane.git_host.reader", read_only)
    with review_host(FIXTURE.repository) as host:
        assert host.identity.repository_id == FIXTURE.repository_id
    with pytest.raises(GitHostError, match="different change"), review_host(FIXTURE.repository, FIXTURE.repository_id) as host:
        host.review_body(1, BASE)
    assert set(asked) == {(FIXTURE.repository, True)}
    repository["full_name"] = "fixture/renamed"
    with pytest.raises(MergeRefused, match="fixture/renamed"), review_host(FIXTURE.repository):
        pytest.fail("A renamed repository opened a review.")


def test_a_change_is_open_merged_closed_or_missing_and_another_failure_is_none_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Publisher(FIXTURE.repository, ".github/workflows/build.yml", "ghcr.io/fixture/app")
    answers = {
        1: {"state": "open", "merged": False},
        2: {"state": "closed", "merged": True},
        # Its fork is gone.
        3: {"state": "closed", "merged": False, "head": {"repo": None}},
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == REPOSITORY:
            return httpx2.Response(200, json={"full_name": FIXTURE.repository, "id": FIXTURE.repository_id})
        number = int(request.url.path.rsplit("/", 1)[-1])
        if number not in answers:
            return httpx2.Response(404 if number == 4 else 502, json={"message": "No"})
        here = {"number": number, "base": {"repo": {"id": FIXTURE.repository_id}}}
        return httpx2.Response(200, json=here | answers[number])

    def read_only(_name: str, *, events: bool = False) -> GitHub[Any]:
        assert events
        return GitHub(transport=httpx2.MockTransport(respond), http_cache=False, auto_retry=False)

    monkeypatch.setattr("launchplane.git_host.reader", read_only)
    told = [change_standing(source, number) for number in (1, 2, 3, 4)]
    assert told == [Standing.OPEN, Standing.MERGED, Standing.CLOSED, Standing.MISSING]
    with pytest.raises(GitHostError):
        change_standing(source, 5)


@pytest.mark.parametrize(
    ("strict", "detail", "expected"),
    (
        (False, {"bypass_actors": []}, "strict up-to-date"),
        (True, {"bypass_actors": [{"actor_type": "Integration"}]}, "empty list of bypass actors"),
        (True, {}, "empty list of bypass actors"),
        (True, {"bypass_actors": []}, ""),
    ),
)
def test_rules_require_strict_checks_and_read_bypass_actors(strict: bool, detail: dict[str, object], expected: str) -> None:
    answers: dict[str, object] = {
        "/branches/main": {"protected": True, "protection": {"enabled": False}, "commit": {"sha": BASE}},
        "/rules/branches/main": [
            {"type": "pull_request", "ruleset_id": 1},
            {
                "type": "required_status_checks",
                "ruleset_id": 1,
                "parameters": {"strict_required_status_checks_policy": strict, "required_status_checks": [{"context": "build"}]},
            },
        ],
        "/rulesets": [{"id": 1, "enforcement": "active"}],
        "/rulesets/1": detail,
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=answers[request.url.path.removeprefix(REPOSITORY)])

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        host.target = "main"
        if expected:
            with pytest.raises(MergeRefused, match=expected):
                host.rules(BASE)
        else:
            host.rules(BASE)


@pytest.mark.parametrize(
    ("strict", "checks", "requires_pr", "admins", "bypass_actor", "allowed"),
    (
        (True, ["build"], True, True, "", True),
        (False, ["build"], True, True, "", False),
        (True, [], True, True, "", False),
        (True, ["build"], False, True, "", False),
        (True, ["build"], True, False, "", False),
        (True, ["build"], True, True, "apps", False),
        (True, ["build"], True, True, "users", False),
        (True, ["build"], True, True, "teams", False),
    ),
)
def test_classic_protection_requires_strict_checks_and_no_pull_request_bypass(
    strict: bool, checks: list[str], requires_pr: bool, admins: bool, bypass_actor: str, allowed: bool
) -> None:
    reviews: dict[str, object] = {"required_approving_review_count": 0}
    if bypass_actor:
        reviews["bypass_pull_request_allowances"] = {bypass_actor: [{"id": 1}]}
    answers = {
        "/branches/main": {"protected": True, "protection": {"enabled": True}, "commit": {"sha": BASE}},
        "/branches/main/protection": {
            "required_status_checks": {"strict": strict, "contexts": checks},
            "required_pull_request_reviews": reviews if requires_pr else None,
            "enforce_admins": {"enabled": admins},
        },
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=answers[request.url.path.removeprefix(REPOSITORY)])

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        host.target = "main"
        if allowed:
            host.rules(BASE)
        else:
            with pytest.raises(MergeRefused):
                host.rules(BASE)


ACTIONS = 15368


def check(
    name: str,
    conclusion: str | None = "SUCCESS",
    app: int | None = ACTIONS,
    *,
    run: int = 1,
    workflow: int = 1,
    event: str = "pull_request",
) -> dict[str, object]:
    source = {"runNumber": run, "event": event, "workflow": {"databaseId": workflow}}
    suite = {"app": {"databaseId": app} if app else None, "workflowRun": source if app == ACTIONS else None}
    return {"name": name, "conclusion": conclusion, "checkSuite": suite}


@pytest.mark.parametrize(
    ("reported", "passed"),
    (
        ([check("build"), check("security"), check("optional", "SKIPPED")], True),
        ([check("build"), {"name": "security", "state": "SUCCESS"}], False),
        ([check("build")], False),
        ([check("security")], False),
        ([], False),
        ([check("build"), check("security", None)], False),
        ([check("build"), check("security", "FAILURE")], False),
        ([check("build"), check("security", "SKIPPED")], False),
        ([check("build"), check("security", "NEUTRAL")], False),
        ([check("build"), check("build", "SKIPPED"), check("security")], False),
        ([check("build"), check("security", app=7)], False),
        ([check("build"), check("security", app=None)], False),
        ([check("build"), check("security"), check("optional", "FAILURE")], False),
        ([check("build"), check("security"), check("optional", None)], False),
        (None, False),
    ),
)
def test_checks_pass_only_when_every_required_check_ran_and_succeeded_and_none_fails_or_waits(
    reported: list[dict[str, object]] | None, passed: bool
) -> None:
    with GitHub(transport=httpx2.MockTransport(partial(answer_checks, reported))) as client:
        assert MergeHost(client, FIXTURE).checks_passed(BLOCKED) is passed


@pytest.mark.parametrize(
    ("reported", "passed"),
    (
        ([check("build", "FAILURE"), check("build", run=2)], True),
        ([check("build", run=2), check("build", "CANCELLED")], True),
        ([check("build", "FAILURE"), check("build", "CANCELLED", run=2), check("build", run=3)], True),
        ([check("build"), check("optional", "CANCELLED", workflow=2), check("optional", run=2, workflow=2)], True),
        ([check("build"), check("build", "FAILURE", run=2)], False),
        ([check("build"), check("build", None, run=2)], False),
        ([check("build"), check("build", "SKIPPED", run=2)], False),
        ([check("build"), check("optional", workflow=2), check("optional", None, run=2, workflow=2)], False),
        ([check("build", "FAILURE", run=2), check("build", run=2)], False),
        ([check("build", "FAILURE"), check("build", run=2, workflow=2)], False),
        ([check("build", "FAILURE", event="push"), check("build", run=2)], False),
        ([check("build"), check("optional", run=2)], False),
        ([check("build"), check("optional", "FAILURE", app=7), check("optional", app=7)], False),
    ),
    ids=(
        "failed run replaced",
        "newest listed first",
        "two runs replaced",
        "optional check replaced",
        "newest run failed",
        "newest run still going",
        "newest run skipped",
        "optional check still going",
        "same name twice in the newest run",
        "another workflow passed later",
        "another event passed later",
        "newest run has not reported it",
        "outside a workflow nothing is replaced",
    ),
)
def test_a_check_counts_by_its_newest_run(reported: list[dict[str, object]], passed: bool) -> None:
    with GitHub(transport=httpx2.MockTransport(partial(answer_checks, [*reported, check("security", workflow=9)]))) as client:
        assert MergeHost(client, FIXTURE).checks_passed(BLOCKED) is passed


@pytest.mark.parametrize(
    ("reported", "running"),
    (
        (None, False),
        ([check("build", "FAILURE")], False),
        ([check("build", "FAILURE"), check("optional", None, workflow=2)], True),
        ([check("build", None), check("build", run=2)], False),
        ([check("build"), {"name": "security", "state": "PENDING"}], False),
    ),
)
def test_a_finished_failure_is_told_from_a_check_still_running(reported: list[dict[str, object]] | None, running: bool) -> None:
    with GitHub(transport=httpx2.MockTransport(partial(answer_checks, reported))) as client:
        assert MergeHost(client, FIXTURE).checks_running(BLOCKED) is running


@pytest.mark.parametrize("status", [202, 403, 422])
def test_a_branch_update_names_the_exact_head_and_a_refusal_is_told(status: int) -> None:
    sent: list[tuple[str, str, object]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx2.Response(status, json={"message": "fixture"})

    refusal = nullcontext() if status == 202 else pytest.raises(MergeRefused, match="up to date")
    with GitHub(transport=httpx2.MockTransport(respond), auto_retry=False) as client, refusal:
        MergeHost(client, FIXTURE).update_branch(BLOCKED)
    assert sent == [("PUT", f"{REPOSITORY}/pulls/42/update-branch", {"expected_head_sha": BLOCKED.head})]


@pytest.mark.parametrize(
    ("changed", "counts"),
    [
        ({}, True),
        ({"committer": {"login": "someone"}}, False),
        ({"author": {"login": "someone"}}, False),
        ({"author": None}, False),
        ({"verified": False}, False),
    ],
)
def test_an_update_counts_as_renovates_only_when_github_signed_every_commit_for_it(changed: dict[str, object], counts: bool) -> None:
    def commit(**facts: object) -> dict[str, object]:
        real = {"author": {"login": "renovate[bot]"}, "committer": {"login": "web-flow"}, "verified": True} | facts
        inner = {"message": "Update it", "verification": {"verified": real.pop("verified")}}
        return {**real, "commit": inner}

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"{REPOSITORY}/pulls/42/commits"
        return httpx2.Response(200, json=[commit(), commit(**changed)])

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        messages = MergeHost(client, FIXTURE).signed_messages(42, "renovate[bot]")
    assert messages == (["Update it"] * 2 if counts else [])


def test_only_commits_that_merged_the_default_branch_in_count_as_an_update() -> None:
    reviewed, updated, twice, pushed, other = (letter * 40 for letter in "12345")
    parents = {updated: [reviewed, BASE], twice: [updated, BASE], pushed: [updated], reviewed: [BASE], other: [reviewed, pushed]}

    def respond(request: httpx2.Request) -> httpx2.Response:
        if "/compare/" in request.url.path:
            on_main = f"{BASE}..." in request.url.path
            return httpx2.Response(200, json={"status": "ahead" if on_main else "diverged"})
        revision = request.url.path.rsplit("/", 1)[-1]
        commit = {"sha": revision, "tree": {"sha": BASE}, "parents": [{"sha": parent} for parent in parents[revision]]}
        return httpx2.Response(200, json=commit)

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        answers = [host.was_only_updated(reviewed, head, "main") for head in (updated, twice, pushed, other)]
        assert answers == [True, True, False, False]
        assert not host.was_only_updated(pushed, twice, "main")


@pytest.mark.parametrize("last", ["SUCCESS", "SKIPPED"])
def test_a_required_check_on_a_later_page_is_read(last: str) -> None:
    respond = partial(answer_checks, [check("build")], later=[check("security", last)])
    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        assert MergeHost(client, FIXTURE).checks_passed(BLOCKED) is (last == "SUCCESS")


@pytest.mark.parametrize("app", [None, -1])
def test_a_required_check_from_any_source_can_be_a_commit_status(app: int | None) -> None:
    respond = partial(answer_checks, [check("build"), {"name": "security", "state": "SUCCESS"}], app=app)
    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        assert MergeHost(client, FIXTURE).checks_passed(BLOCKED)


BLOCKED = Change(42, "Fixture", "main", BASE, "b" * 40, "open", MergeReadiness.REQUIREMENTS, "c" * 40, False, "main")


# Classic protection requires "build" and a ruleset requires "security".
def answer_checks(
    reported: list[dict[str, object]] | None,
    request: httpx2.Request,
    *,
    later: list[dict[str, object]] | None = None,
    app: int | None = ACTIONS,
) -> httpx2.Response:
    if request.url.path == "/graphql":
        asked = json.loads(request.content)["variables"]
        assert asked["head"] == BLOCKED.head
        first = "cursor" not in asked
        page = {"hasNextPage": bool(first and later), "endCursor": "next"}
        contexts = {"pageInfo": page, "nodes": reported if first else later}
        rollup = None if reported is None else {"contexts": contexts}
        return httpx2.Response(200, json={"data": {"repository": {"object": {"statusCheckRollup": rollup}}}})
    answers: dict[str, object] = {
        "/branches/main": {"protection": {"required_status_checks": {"checks": [{"context": "build", "app_id": ACTIONS}]}}},
        "/rules/branches/main": [
            {"type": "update"},
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "security", "integration_id": app}]},
            },
        ],
    }
    return httpx2.Response(200, json=answers[request.url.path.removeprefix(REPOSITORY)])


@pytest.mark.parametrize(
    ("decision", "pending", "events", "approved_by", "waits"),
    (
        (None, 0, [], [], False),
        ("APPROVED", 0, [], ["owner"], False),
        ("REVIEW_REQUIRED", 0, [], [], True),
        ("CHANGES_REQUESTED", 0, [], [], True),
        (None, 1, [], [], True),
        (None, 0, ["Requested"], ["owner"], False),
        (None, 0, ["Requested"], [], True),
        (None, 0, ["Requested"], ["someone-else"], True),
        (None, 0, ["Requested", "RequestRemoved"], [], False),
        (None, 0, ["Requested", "RequestRemoved", "Requested"], [], True),
    ),
)
def test_a_change_waits_until_everyone_asked_to_review_it_approves(
    decision: str | None, pending: int, events: list[str], approved_by: list[str], waits: bool
) -> None:
    pull = {
        "headRefOid": BLOCKED.head,
        "reviewDecision": decision,
        "reviewRequests": {"totalCount": pending},
        "latestOpinionatedReviews": {"nodes": [{"state": "APPROVED", "author": {"login": person}} for person in approved_by]},
        "timelineItems": {
            "nodes": [{"__typename": f"Review{event}Event", "requestedReviewer": {"login": "owner"}} for event in events]
        },
    }

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": {"repository": {"pullRequest": pull}}})

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        assert MergeHost(client, FIXTURE).waiting_for_review(BLOCKED) is waits


def test_a_review_read_for_another_head_is_no_answer() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": {"repository": {"pullRequest": {"headRefOid": "d" * 40}}}})

    with GitHub(transport=httpx2.MockTransport(respond)) as client, pytest.raises(GitHostError):
        MergeHost(client, FIXTURE).waiting_for_review(BLOCKED)


def test_fixture_scope_rejects_an_installation_token_for_multiple_repositories() -> None:
    fixture = {"id": FIXTURE.repository_id, "full_name": FIXTURE.repository, "default_branch": "main"}
    other = {"id": 43, "full_name": "other/site"}

    def respond(request: httpx2.Request) -> httpx2.Response:
        answer = (
            {"total_count": 2, "repositories": [fixture, other]} if request.url.path == "/installation/repositories" else fixture
        )
        return httpx2.Response(200, json=answer)

    with (
        GitHub(transport=httpx2.MockTransport(respond)) as client,
        pytest.raises(MergeRefused, match="repository alone"),
    ):
        MergeHost(client, FIXTURE).require_own_repository()


@pytest.mark.parametrize(
    ("source", "branch", "moved", "deleted"),
    ((42, "work/item", False, True), (43, "work/item", False, False), (42, "main", False, False), (42, "work/item", True, False)),
)
def test_cleanup_only_removes_the_landed_tip_in_its_own_repository(source: int, branch: str, moved: bool, deleted: bool) -> None:
    head = "b" * 40
    tip = "c" * 40 if moved else head
    repository = {"id": FIXTURE.repository_id, "node_id": "fixture", "default_branch": "main", "full_name": FIXTURE.repository}
    pull = {
        "number": 1,
        "title": "Change",
        "body": "Notes",
        "user": {"login": "renovate[bot]"},
        "merged": True,
        "state": "closed",
        "draft": False,
        "base": {"ref": "main", "sha": BASE, "repo": repository},
        "head": {"ref": branch, "sha": head, "repo": {"id": source}},
        "mergeable_state": "clean",
        "merge_commit_sha": "d" * 40,
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal tip
        if request.url.path.endswith("/pulls/1"):
            return httpx2.Response(200, json=pull)
        if request.url.path == "/installation/repositories":
            return httpx2.Response(200, json={"total_count": 1, "repositories": [repository]})
        if request.url.path == REPOSITORY:
            return httpx2.Response(200, json=repository | {"fork": False})
        if request.method == "GET":
            return httpx2.Response(200, json={"object": {"sha": tip}})
        if "input" not in json.loads(request.content)["variables"]:
            return merge_setting(True)
        mutation = json.loads(request.content)["variables"]["input"]
        assert mutation["repositoryId"] == repository["node_id"]
        (update,) = mutation["refUpdates"]
        assert update["name"] == f"refs/heads/{branch}"
        if update.get("beforeOid") != tip:
            return httpx2.Response(200, json={"errors": [{"message": "Reference changed"}]})
        tip = update["afterOid"]
        return httpx2.Response(200, json={"data": {"updateRefs": {"clientMutationId": None}}})

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        change = host.change(1)
        assert (change.body, change.author) == ("Notes", "renovate[bot]")
        host.delete_branch(change, head)
    assert tip == ("0" * 40 if deleted else "c" * 40 if moved else head)


def test_only_the_prs_own_file_changes_survive_a_base_update() -> None:
    head, newer, rebased = "b" * 40, "c" * 40, "d" * 40
    trees = {revision: str(index) * 40 for index, revision in enumerate((BASE, head, newer, rebased), 1)}

    contents: dict[str, bytes] = {}

    def blob(path: str, content: bytes, mode: str = "100644") -> dict[str, str]:
        sha = hashlib.sha256(content).hexdigest()[:40]
        contents[sha] = content
        return {"path": path, "type": "blob", "mode": mode, "sha": sha}

    before = blob("file", b"original")
    after = blob("file", b"new\n")
    unrelated = blob("other", b"main")
    files = {BASE: [before], head: [after], newer: [before, unrelated], rebased: [after, unrelated]}
    truncated = False

    def respond(request: httpx2.Request) -> httpx2.Response:
        revision = request.url.path.split("/")[-1]
        if revision in contents:
            data = contents[revision]
            return httpx2.Response(
                200, json={"sha": revision, "content": base64.b64encode(data).decode(), "encoding": "base64", "size": len(data)}
            )
        if revision in trees:
            return httpx2.Response(200, json={"sha": revision, "tree": {"sha": trees[revision]}, "parents": []})
        rows = next(files[key] for key, tree in trees.items() if tree == revision)
        return httpx2.Response(200, json={"sha": revision, "truncated": truncated, "tree": rows})

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        assert host.same_change(BASE, head, newer, rebased)
        for changed in (
            blob("file", b"new \n"),
            blob("file", b"new\0"),
            blob("file", b"new\n", "100755"),
            blob("renamed", b"new\n"),
            blob("file", b"original"),
        ):
            files[rebased] = [changed, unrelated]
            assert not host.same_change(BASE, head, newer, rebased)
        files[rebased] = [after, unrelated]
        files[newer] = [blob("file", b"other original"), unrelated]
        assert not host.same_change(BASE, head, newer, rebased)
        files[newer] = [blob("file", b"header\noriginal"), unrelated]
        files[rebased] = [blob("file", b"header\nnew\n"), unrelated]
        assert host.same_change(BASE, head, newer, rebased)
        truncated = True
        assert not host.same_change(BASE, head, newer, rebased)
        with pytest.raises(GitHostError):
            host.same_change(BASE, head, newer, rebased, strict=True)
        truncated = False
        files[BASE] = [blob("file", b"A\nB\nA\n")]
        files[head] = [blob("file", b"C\nB\nA\n")]
        files[newer] = [blob("file", b"A\nB\nA\nD\n")]
        files[rebased] = [blob("file", b"A\nB\nC\nD\n")]
        assert not host.same_change(BASE, head, newer, rebased)
