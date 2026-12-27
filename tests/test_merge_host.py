import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from githubkit import GitHub

from launchplane.git_host import (
    Change,
    GitHostError,
    MergeFixture,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    merge_fixture,
    review_host,
)

FIXTURE = MergeFixture.model_validate(
    {
        "product": "bed-site",
        "repository": "fixture/site",
        "repository_id": 42,
    }
)
REPOSITORY = f"/repos/{FIXTURE.repository}"
BASE = "a" * 40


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
                "state": "open",
                "draft": False,
                "merged": False,
                "mergeable_state": "clean",
                "merge_commit_sha": change.candidate,
            },
        )

    with GitHub(transport=httpx2.MockTransport(respond)) as client, pytest.raises(MergeRefused, match=reason):
        MergeHost(client, FIXTURE).merge(change)
    assert calls == ["GET"]


def test_a_bed_reads_its_configured_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "fixture.json").write_text(FIXTURE.model_dump_json())
    monkeypatch.setenv("LAUNCHPLANE_MERGE_FIXTURE_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("PLATFORM_INSTANCE", raising=False)
    assert merge_fixture() == FIXTURE


@pytest.mark.parametrize(
    ("name", "identity", "allowed"),
    (
        (FIXTURE.repository.upper(), FIXTURE.repository_id, True),
        (FIXTURE.repository, FIXTURE.repository_id + 1, False),
        ("other/site", FIXTURE.repository_id, False),
    ),
)
def test_fixture_scope_checks_repository_name_and_id(name: str, identity: int, allowed: bool) -> None:
    fixture = {
        "id": FIXTURE.repository_id,
        "full_name": FIXTURE.repository,
        "node_id": "fixture",
        "default_branch": "main",
        "fork": False,
        "allow_merge_commit": True,
    }
    scope = {"total_count": 1, "repositories": [{"id": identity, "full_name": name}]}

    def respond(request: httpx2.Request) -> httpx2.Response:
        answer = scope if request.url.path == "/installation/repositories" else fixture
        return httpx2.Response(200, json=answer)

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        if allowed:
            host.require_fixture_scope()
        else:
            with pytest.raises(MergeRefused):
                host.require_fixture_scope()


def test_production_refuses_a_configured_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "fixture.json").write_text(FIXTURE.model_dump_json())
    monkeypatch.setenv("LAUNCHPLANE_MERGE_FIXTURE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PLATFORM_INSTANCE", "prod")
    with pytest.raises(MergeRefused, match="can't merge"):
        merge_fixture()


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
    repository["full_name"] = "fixture/renamed"
    with pytest.raises(MergeRefused, match="fixture/renamed"), review_host(FIXTURE.repository):
        pytest.fail("A renamed repository opened a review.")
    assert asked == [(FIXTURE.repository, True)] * 3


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
        pytest.raises(MergeRefused, match="scoped to this fixture repository alone"),
    ):
        MergeHost(client, FIXTURE).require_fixture_scope()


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
            return httpx2.Response(200, json=repository | {"fork": False, "allow_merge_commit": True})
        if request.method == "GET":
            return httpx2.Response(200, json={"object": {"sha": tip}})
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
        host.delete_branch(host.change(1), head)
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
        truncated = False
        files[BASE] = [blob("file", b"A\nB\nA\n")]
        files[head] = [blob("file", b"C\nB\nA\n")]
        files[newer] = [blob("file", b"A\nB\nA\nD\n")]
        files[rebased] = [blob("file", b"A\nB\nC\nD\n")]
        assert not host.same_change(BASE, head, newer, rebased)
