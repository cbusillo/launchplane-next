from pathlib import Path

import httpx2
import pytest
from githubkit import GitHub

from launchplane.git_host import (
    Change,
    MergeFixture,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    merge_fixture,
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
    ("names", "identities", "allowed"),
    (
        ((FIXTURE.repository.upper(),), (FIXTURE.repository_id,), True),
        ((FIXTURE.repository,), (FIXTURE.repository_id + 1,), False),
        (("other/site",), (FIXTURE.repository_id,), False),
        ((FIXTURE.repository, "other/site"), (FIXTURE.repository_id, FIXTURE.repository_id + 1), False),
    ),
)
def test_fixture_scope_requires_the_only_repository_to_match_by_name_and_id(
    names: tuple[str, ...], identities: tuple[int, ...], allowed: bool
) -> None:
    fixture = {
        "id": FIXTURE.repository_id,
        "full_name": FIXTURE.repository,
        "default_branch": "main",
        "fork": False,
        "allow_merge_commit": True,
    }
    scope = [{"id": identity, "full_name": name} for name, identity in zip(names, identities, strict=True)]

    def respond(request: httpx2.Request) -> httpx2.Response:
        answer = {"total_count": len(scope), "repositories": scope} if request.url.path == "/installation/repositories" else fixture
        return httpx2.Response(200, json=answer)

    with GitHub(transport=httpx2.MockTransport(respond)) as client:
        host = MergeHost(client, FIXTURE)
        if allowed:
            host.require_fixture_scope()
        else:
            with pytest.raises(MergeRefused):
                host.require_fixture_scope()
