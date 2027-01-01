from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

import pytest
from githubkit import GitHub

from launchplane import git_work
from launchplane.git_host import MERGER_UNAVAILABLE, GitHostError

CREATED = datetime(2026, 12, 20, tzinfo=UTC)


def issue(status: str = "", comments: list[dict[str, Any]] | None = None) -> git_work.OpenIssue:
    return git_work.OpenIssue.model_validate(
        {
            "title": "Open work",
            "number": 1,
            "createdAt": CREATED,
            "lastEditedAt": None,
            "author": None,
            "body": status,
            "comments": {"nodes": comments or [], "pageInfo": {"hasPreviousPage": False}},
        }
    )


def test_a_finished_claim_goes_back_into_the_unclaimed_work() -> None:
    claim = {
        "fullDatabaseId": "8271344879",
        "createdAt": CREATED + timedelta(hours=1),
        "body": 'Claimed by worker\n\n<!-- github-plan:claim {"worker":"worker"} -->',
        "author": {"login": "shiny-code-app"},
    }
    release = claim | {"fullDatabaseId": "8271344889", "body": "Released claim 8271344879"}
    issues = [
        issue("## Current Status\nNext actor: person:owner"),
        issue("## Current Status\nNext actor: person:client"),
        issue("## Current Status\nNext actor: agent:builder", [claim]),
        issue("## Current Status\nNext actor: agent:builder", [claim, release]),
        issue(),
    ]
    assert git_work.waiting_counts(issues) == {"you": 1, "client": 1, "agent": 1, "nobody": 2, "unknown": 0}


def test_a_completed_replacement_claim_does_not_reactivate_its_predecessor() -> None:
    old = {
        "fullDatabaseId": "40",
        "body": 'Claimed by old\n\n<!-- github-plan:claim {"worker":"old"} -->',
        "author": {"login": "shiny-code-app"},
        "createdAt": CREATED,
    }
    replacement = old | {
        "fullDatabaseId": "41",
        "createdAt": CREATED + timedelta(hours=1),
        "body": '## Current Status\n\n<!-- github-plan:claim {"worker":"new","resume_from":"40"} -->',
    }
    release = old | {"fullDatabaseId": "42", "body": "Released claim 41", "createdAt": CREATED + timedelta(hours=2)}
    assert git_work.open_actor(issue("Next actor: agent:builder", [old, replacement, release])) == "nobody"
    rival = replacement | {"body": 'Claimed by rival\n\n<!-- github-plan:claim {"worker":"rival"} -->'}
    assert git_work.open_actor(issue("Next actor: agent:builder", [old, rival, release])) == "agent"


def test_body_status_supersedes_an_older_comment_and_ignores_quoted_examples() -> None:
    comment = {
        "fullDatabaseId": "42",
        "body": "## Current Status\nNext actor: agent:builder",
        "author": {"login": "shiny-code-app"},
        "createdAt": CREATED + timedelta(hours=1),
    }
    updated = issue(
        "Test notes\n\n> - Next actor: agent:supervisor\n\n## Current Status\r\nNext actor: person:owner (merge word)", [comment]
    )
    updated.edited = CREATED + timedelta(hours=2)
    assert git_work.open_actor(updated) == "you"
    assert git_work.open_actor(issue("Next actor: person:someone-else")) == "unknown"


def test_work_waits_for_the_latest_actual_status() -> None:
    reply = {
        "fullDatabaseId": "42",
        "body": "## Current Status\n- Next actor: person:owner",
        "author": {"login": "shiny-code-app"},
        "createdAt": CREATED + timedelta(hours=1),
    }
    without_status = issue("A corrected typo.", [reply])
    without_status.edited = CREATED + timedelta(hours=2)
    assert git_work.open_actor(without_status) == "you"
    updated_reply = reply | {"lastEditedAt": CREATED + timedelta(hours=3)}
    edited_body = issue("## Current Status\nNext actor: agent:builder", [updated_reply])
    edited_body.edited = CREATED + timedelta(hours=2)
    assert git_work.open_actor(edited_body) == "you"


def test_an_unread_discussion_does_not_hide_other_issues() -> None:
    unread = issue()
    unread.comments.earlier = True
    assert git_work.waiting_counts([unread, issue()]) == {"you": 0, "client": 0, "agent": 0, "nobody": 1, "unknown": 1}


def test_weekly_change_uses_whether_the_issue_was_open_at_the_start() -> None:
    cutoff = datetime(2026, 12, 20, tzinfo=UTC)
    old = {"title": "Work", "author": None, "createdAt": cutoff - timedelta(days=1), "transfer": {"totalCount": 0}}
    rows: list[dict[str, Any]] = [
        old | {"state": "OPEN", "transition": {"nodes": []}},
        old | {"state": "OPEN", "transition": {"nodes": [{"__typename": "ReopenedEvent"}]}},
        old | {"state": "OPEN", "transition": {"nodes": [{"__typename": "ClosedEvent"}]}},
        old | {"state": "CLOSED", "transition": {"nodes": [{"__typename": "ClosedEvent"}]}},
        old | {"state": "OPEN", "createdAt": cutoff + timedelta(days=1), "transition": {"nodes": []}},
    ]
    counts = [git_work.HistoryIssue.model_validate(row).change_since(cutoff) for row in rows]
    assert counts == [0, 1, 0, -1, 1]


def test_partial_issue_pages_do_not_publish_a_count(monkeypatch: pytest.MonkeyPatch) -> None:
    def incomplete_page(*_args: object, **_values: object) -> dict[str, Any]:
        return {
            "issues": {
                "totalCount": 4,
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"number": 2}],
            },
        }

    monkeypatch.setattr(git_work, "repository_data", incomplete_page)
    with GitHub() as client, pytest.raises(GitHostError, match="changed during the read"):
        list(git_work.issue_pages(client, "example/shop", git_work.OPEN_ISSUES, Event()))


def test_dependency_dashboard_does_not_count_ordinary_issues_with_its_name() -> None:
    report = {"title": "Dependency Dashboard", "author": {"login": "developer"}}
    assert not git_work.Issue.model_validate(report).is_dashboard()
    assert git_work.Issue.model_validate(report | {"author": {"login": "renovate"}}).is_dashboard()


def test_finished_changes_use_current_head_evidence_and_keep_the_hold_reason() -> None:
    head = "a" * 40
    ready: dict[str, Any] = {
        "fullDatabaseId": "81",
        "createdAt": CREATED,
        "body": f"Ready for the merge train\n\nHead: {head}",
        "author": {"login": "shiny-code-app"},
    }
    base: dict[str, Any] = {
        "number": 38,
        "headRefOid": head,
        "baseRefName": "main",
        "isDraft": False,
        "mergeStateStatus": "BEHIND",
        "reviewDecision": None,
        "labels": {"nodes": []},
        "commits": {"nodes": []},
    }
    hold = ready | {
        "fullDatabaseId": "82",
        "createdAt": CREATED + timedelta(minutes=1),
        "body": "Engineering ready; waiting for the hold on merging to end",
    }
    pull = git_work.OpenPull.model_validate(base | {"comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [ready, hold]}})
    assert git_work.ready_to_wait(pull, "main", {}) == (True, git_work.MERGING_HELD)
    assert git_work.ready_to_wait(
        pull, "main", {38: git_work.MergeReading(head, ready=True, reason="Another merge is in progress.")}
    ) == (
        True,
        git_work.MERGING_HELD,
    )
    pull.comments.nodes.pop()
    assert git_work.ready_to_wait(pull, "main", {}) == (True, "")
    pull.head = "b" * 40
    assert git_work.ready_to_wait(pull, "main", {}) == (False, "")
    assert git_work.ready_to_wait(pull, "main", {38: git_work.MergeReading(head, ready=True, reason="An obsolete merge wait.")}) == (
        None,
        "",
    )


def test_weighed_review_needs_green_checks_before_it_counts_as_finished() -> None:
    head = "a" * 40
    pull = git_work.OpenPull.model_validate(
        {
            "number": 38,
            "headRefOid": head,
            "baseRefName": "main",
            "isDraft": False,
            "mergeStateStatus": "BEHIND",
            "reviewDecision": None,
            "labels": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "PENDING"}}}]},
            "comments": {
                "pageInfo": {"hasPreviousPage": False},
                "nodes": [
                    {
                        "fullDatabaseId": "81",
                        "createdAt": CREATED,
                        "author": {"login": "shiny-code-app"},
                        "body": f"Review result: weighed\nHead: {head}\n\nFindings addressed.",
                    }
                ],
            },
        }
    )
    assert git_work.ready_to_wait(pull, "main", {}) == (False, "")
    pull.commits[0].state = "SUCCESS"
    assert git_work.ready_to_wait(pull, "main", {}) == (True, "")
    assert git_work.ready_to_wait(pull, "main", {}, director_client=False) == (False, "")
    declined = {38: git_work.MergeReading("b" * 40, ready=False, client_wait=True)}
    assert git_work.ready_to_wait(pull, "main", declined) == (False, "")
    pull.comments.nodes.append(
        pull.comments.nodes[0].model_copy(
            update={
                "number": 82,
                "body": f"Engineering ready; waiting for the Client's acceptance\n\nHead: {head}",
            }
        )
    )
    assert git_work.ready_to_wait(pull, "main", {}) == (False, "")

    approved = {38: git_work.MergeReading(head, ready=True, reason="Another merge is in progress.")}
    assert git_work.ready_to_wait(pull, "main", approved, director_client=False) == (True, "Another merge is in progress.")
    pull.commits[0].state = "FAILURE"
    assert git_work.ready_to_wait(pull, "main", approved, director_client=False) == (False, "")

    pull.comments.nodes.pop()
    pull.commits = ()
    assert git_work.ready_to_wait(pull, "main", {}) == (None, "")


def test_finished_age_uses_the_checked_head_not_the_age_of_the_pull_request() -> None:
    head = "a" * 40
    passed = CREATED + timedelta(hours=23)
    comment = {
        "fullDatabaseId": "81",
        "createdAt": CREATED,
        "body": f"Review result: weighed\nHead: {head}\n\nFindings addressed.",
        "author": {"login": "shiny-code-app"},
    }
    pull = git_work.OpenPull.model_validate(
        {
            "number": 38,
            "headRefOid": head,
            "baseRefName": "main",
            "isDraft": False,
            "mergeStateStatus": "BEHIND",
            "reviewDecision": None,
            "labels": {"nodes": []},
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "statusCheckRollup": {
                                "state": "SUCCESS",
                                "contexts": {
                                    "totalCount": 2,
                                    "nodes": [
                                        {"createdAt": CREATED + timedelta(hours=2)},
                                        {"completedAt": passed},
                                    ],
                                },
                            }
                        }
                    }
                ]
            },
            "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [comment]},
        }
    )
    assert git_work.finished_since(pull, None) == passed
    pull.head = "b" * 40
    assert git_work.finished_since(pull, None) is None
    native = git_work.MergeReading(pull.head, ready=True, recorded=CREATED)
    assert git_work.finished_since(pull, native) == passed
    approved = git_work.MergeReading(head, ready=True, recorded=passed + timedelta(hours=2))
    pull.head = head
    assert git_work.finished_since(pull, approved, director_client=False) == approved.recorded


def test_only_a_merge_hold_or_an_unanswered_merge_server_has_a_public_reason() -> None:
    assert git_work.waiting_reason("Merging is on hold.") == git_work.MERGING_HELD
    assert git_work.waiting_reason("Launchplane's worker did not answer.") == MERGER_UNAVAILABLE
    assert not git_work.waiting_reason("Bringing the change up to date.")
    assert not git_work.waiting_reason("Waiting for the tester's pictures")
