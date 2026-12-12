from pathlib import Path
from unittest.mock import patch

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
    require_outside_train,
)

FIXTURE = MergeFixture.model_validate(
    {
        "product": "bed-site",
        "repository": "fixture/site",
        "repository_id": 42,
        "train_policy": "https://old.example/v1/work-graph/merge-train/policy",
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


def test_production_refuses_a_configured_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "fixture.json").write_text(FIXTURE.model_dump_json())
    monkeypatch.setenv("LAUNCHPLANE_MERGE_FIXTURE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PLATFORM_INSTANCE", "prod")
    with pytest.raises(MergeRefused, match="only on the bed"):
        merge_fixture()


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
    "target",
    (
        {"repository": FIXTURE.repository.upper(), "base_branch": "next"},
        {"repository": "fixture/old-name", "github_token": {"github_app": {"repository_id": FIXTURE.repository_id}}},
    ),
)
def test_old_train_enrollment_covers_other_branches_and_previous_names(tmp_path: Path, target: dict[str, object]) -> None:
    (tmp_path / "train-reader-token").write_text("fixture token")
    response = {
        "record": {
            "status": "active",
            "policy": {"policies": [target]},
        }
    }
    with (
        patch("launchplane.git_host.merge_fixture_directory", return_value=tmp_path),
        patch("launchplane.git_host.requests.get") as read,
        pytest.raises(MergeRefused, match="old merge train already handles"),
    ):
        read.return_value.status_code = 200
        read.return_value.json.return_value = response
        require_outside_train(FIXTURE)


def test_an_unreadable_old_train_does_not_certify_exclusion(tmp_path: Path) -> None:
    (tmp_path / "train-reader-token").write_text("fixture token")
    with (
        patch("launchplane.git_host.merge_fixture_directory", return_value=tmp_path),
        patch("launchplane.git_host.requests.get") as read,
        pytest.raises(GitHostError, match="complete active policy"),
    ):
        read.return_value.status_code = 403
        require_outside_train(FIXTURE)
