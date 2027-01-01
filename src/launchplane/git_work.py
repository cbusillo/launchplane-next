import json
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from itertools import groupby, pairwise
from threading import Event
from typing import Any, Final, Literal, cast
from urllib.parse import urlencode

from githubkit import GitHub
from githubkit.exception import GitHubException, GraphQLFailed, RateLimitExceeded, RequestFailed
from markdown_it import MarkdownIt
from pydantic import AliasChoices, AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from launchplane.git_host import MERGER_UNAVAILABLE, GitHostError, app_client, reader, refusal_of, refused_token

PAGE_LIMIT: Final = 6
EDIT_DOCUMENT_LIMIT: Final = 50
HISTORY: Final = timedelta(days=7)
LIST_PARAGRAPH_LEVEL: Final = 2
ACTOR: Final = re.compile(r"(?im)^(?:[-*][ \t]+)?(?:\*\*)?Next actor(?:\*\*)?:(?:\*\*)?[ \t]*(?P<actor>[^\r\n]+)")
CLAIM: Final = re.compile(r"^<!-- github-plan:claim (\{.+}) -->$")
RELEASE: Final = re.compile(r"^Released claim (\d+)\b")
HANDOFF_HEAD: Final = re.compile(r"(?m)^Head(?: SHA)?:[ \t]*`?([0-9a-f]{40})`?[ \t]*$")
READY: Final = "Ready for the merge train"
HELD: Final = "Engineering ready; waiting for "
REVIEWED: Final = "Review result: weighed"
MERGING_HELD: Final = "Merging is on hold"
type PersonWaiting = Literal["you", "client"]
type WaitingOn = Literal[PersonWaiting, "agent", "nobody", "unknown"]
READ_ERRORS: Final = (GitHostError, GitHubException, ValidationError, KeyError, TypeError, AttributeError, ValueError)
markdown = MarkdownIt()
_logger = logging.getLogger(__name__)

COUNTS: Final = """
query WorkCounts($owner: String!, $repo: String!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner isPrivate
        pullRequests(states: OPEN) { totalCount }
    }
}
"""

OPEN_CHANGES: Final = """
query OpenChanges($owner: String!, $repo: String!, $cursor: String, $checks: Boolean!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        defaultBranchRef { name }
        pullRequests(first: 50, after: $cursor, states: OPEN) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes {
                number headRefOid baseRefName isDraft mergeStateStatus reviewDecision
                commits(last: 1) @include(if: $checks) {
                    nodes { commit { statusCheckRollup {
                        state
                        contexts(first: 50) {
                            totalCount
                            nodes {
                                ... on CheckRun { completedAt }
                                ... on StatusContext { createdAt }
                            }
                        }
                    } } }
                }
                comments(last: 30) {
                    pageInfo { hasPreviousPage }
                    nodes { fullDatabaseId body createdAt lastEditedAt author { login } }
                }
            }
        }
    }
}
"""

OPEN_ISSUES: Final = """
query OpenIssues($owner: String!, $repo: String!, $cursor: String) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issues(first: 100, after: $cursor, states: OPEN) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes {
                id number title body createdAt lastEditedAt author { login }
                comments(last: 30) {
                    pageInfo { hasPreviousPage startCursor }
                    nodes { id fullDatabaseId body createdAt lastEditedAt author { login } }
                }
            }
        }
    }
}
"""

OLDER_COMMENTS: Final = """
query OlderIssueComments($owner: String!, $repo: String!, $issue: Int!, $before: String!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issue(number: $issue) {
            comments(last: 100, before: $before) {
                pageInfo { hasPreviousPage startCursor }
                nodes { id fullDatabaseId body createdAt lastEditedAt author { login } }
            }
        }
    }
}
"""

STATUS_EDITS: Final = """
query WaitStatusEdits($ids: [ID!]!) {
    nodes(ids: $ids) {
        id
        ... on Issue {
            userContentEdits(first: 12) { totalCount nodes { editedAt diff deletedAt } }
        }
        ... on IssueComment {
            userContentEdits(first: 12) { totalCount nodes { editedAt diff deletedAt } }
        }
    }
}
"""

ISSUE_HISTORY: Final = """
query IssueHistory($owner: String!, $repo: String!, $cursor: String, $since: DateTime!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issues(first: 100, after: $cursor, filterBy: {since: $since}, orderBy: {field: UPDATED_AT, direction: DESC}) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes {
                number title author { login } createdAt state
                transition: timelineItems(first: 1, since: $since, itemTypes: [CLOSED_EVENT, REOPENED_EVENT]) {
                    nodes { __typename }
                }
                transfer: timelineItems(first: 1, since: $since, itemTypes: [TRANSFERRED_EVENT]) { totalCount }
            }
        }
    }
}
"""


@dataclass(frozen=True)
class MergeReading:
    head: str
    ready: bool
    reason: str = ""
    client_wait: bool = False
    recorded: datetime | None = None


@dataclass(frozen=True)
class MergeSources:
    native: Mapping[int, MergeReading]
    checks: bool
    director_client: bool


class FinishedChanges(BaseModel):
    waiting: int
    reasons: tuple[str, ...] = ()
    incomplete: bool = False
    oldest: AwareDatetime | None = None


class WaitingIssue(BaseModel):
    number: int
    title: str
    person: PersonWaiting
    since: AwareDatetime | None = None


class WorkCounts(BaseModel):
    at: AwareDatetime
    issues: int | None = None
    change: int | None = None
    changes: int | None = None
    finished: FinishedChanges | None = None
    groups: dict[WaitingOn, int] | None = None
    waiting_issues: tuple[WaitingIssue, ...] = ()
    issues_denied: bool = False
    repository_denied: bool = False
    retry_after: float | None = Field(default=None, exclude=True)


class Author(BaseModel):
    login: str


class Issue(BaseModel):
    title: str
    author: Author | None

    def is_dashboard(self) -> bool:
        return self.title == "Dependency Dashboard" and self.author is not None and self.author.login == "renovate"


class Comment(BaseModel):
    id: str = ""
    number: int = Field(alias="fullDatabaseId")
    created: AwareDatetime = Field(alias="createdAt")
    edited: AwareDatetime | None = Field(default=None, alias="lastEditedAt")
    body: str
    author: Author | None


class Comments(BaseModel):
    nodes: list[Comment]
    earlier: bool = Field(validation_alias=AliasPath("pageInfo", "hasPreviousPage"))
    cursor: str | None = Field(default=None, validation_alias=AliasPath("pageInfo", "startCursor"))


class CheckTime(BaseModel):
    at: AwareDatetime | None = Field(default=None, validation_alias=AliasChoices("completedAt", "createdAt"))


class PullCommit(BaseModel):
    state: str | None = Field(default=None, validation_alias=AliasPath("commit", "statusCheckRollup", "state"))
    times: tuple[CheckTime, ...] = Field(default=(), validation_alias=AliasPath("commit", "statusCheckRollup", "contexts", "nodes"))
    total: int = Field(default=0, validation_alias=AliasPath("commit", "statusCheckRollup", "contexts", "totalCount"))

    def passed_at(self) -> datetime | None:
        times = [item.at for item in self.times if item.at is not None]
        return max(times) if self.state == "SUCCESS" and times and len(times) == self.total else None


class OpenPull(BaseModel):
    number: int
    head: str = Field(alias="headRefOid")
    base: str = Field(alias="baseRefName")
    draft: bool = Field(alias="isDraft")
    state: str = Field(alias="mergeStateStatus")
    review: str | None = Field(alias="reviewDecision")
    commits: tuple[PullCommit, ...] = Field(default=(), validation_alias=AliasPath("commits", "nodes"))
    comments: Comments

    def checks(self) -> str | None:
        return self.commits[0].state if self.commits else None


class OpenIssue(Issue):
    id: str = ""
    number: int
    created: AwareDatetime = Field(alias="createdAt")
    edited: AwareDatetime | None = Field(alias="lastEditedAt")
    body: str
    comments: Comments


class HistoryIssue(Issue):
    created: datetime = Field(alias="createdAt")
    state: Literal["OPEN", "CLOSED"]
    transitions: list[dict[str, str]] = Field(validation_alias=AliasPath("transition", "nodes"))
    transfers: int = Field(validation_alias=AliasPath("transfer", "totalCount"))

    def change_since(self, cutoff: datetime) -> int:
        if self.is_dashboard():
            return 0
        if self.transfers:
            message = "An issue moved between repositories this week."
            raise GitHostError(message)
        if self.created >= cutoff:
            return int(self.state == "OPEN")
        if not self.transitions:
            return 0
        return int(self.state == "OPEN") - int(self.transitions[0]["__typename"] == "ClosedEvent")


def actor_line(body: str, *, needs_status: bool = False) -> str:
    tokens = markdown.parse(body)
    in_status = False
    before_status = ""
    for index, token in enumerate(tokens):
        if token.level == 0 and token.type == "heading_open":
            if in_status:
                return ""
            in_status = tokens[index + 1].content.casefold() == "current status"
        top_level = token.level == 0
        top_level_item = token.level == LIST_PARAGRAPH_LEVEL and tokens[index - 1].type == "list_item_open"
        if token.type != "paragraph_open" or not (top_level or top_level_item):
            continue
        if match := ACTOR.search(tokens[index + 1].content):
            if in_status:
                return match["actor"]
            if not before_status:
                before_status = match["actor"]
    return "" if in_status or needs_status else before_status


class StatusVersion(BaseModel):
    at: AwareDatetime = Field(alias="editedAt")
    body: str | None = Field(alias="diff")
    deleted: AwareDatetime | None = Field(alias="deletedAt")


class StatusHistory(BaseModel):
    id: str
    total: int = Field(validation_alias=AliasPath("userContentEdits", "totalCount"))
    versions: list[StatusVersion] = Field(validation_alias=AliasPath("userContentEdits", "nodes"))


def status_role(actor: str) -> str:
    role = actor.strip().casefold().removeprefix("the ").partition(" ")[0]
    if role in {"person:owner", "person:director", "person:cbusillo", "director", "owner", "chris", "you"}:
        return "you"
    return "client" if role in {"person:client", "client"} or role.startswith("client:") else role


def status_documents(issue: OpenIssue) -> Iterator[OpenIssue | Comment]:
    yield issue
    yield from (comment for comment in issue.comments.nodes if is_planning_comment(comment))


def document_role(document: OpenIssue | Comment, body: str) -> str:
    return status_role(actor_line(body, needs_status=isinstance(document, Comment)))


def status_time(source: OpenIssue | Comment) -> datetime:
    return source.edited or source.created


def document_versions(
    document: OpenIssue | Comment, history: StatusHistory | None
) -> tuple[list[tuple[datetime, str]], datetime | None]:
    current = (status_time(document), document_role(document, document.body))
    if document.edited is None:
        return [current], None
    if history is None or not history.versions:
        return [current], document.edited
    newest = history.versions[0]
    if newest.at != document.edited or newest.body != document.body:
        return [current], document.edited
    if any(before.at < after.at for before, after in pairwise(history.versions)):
        return [current], document.edited
    versions: list[tuple[datetime, str]] = []
    for version in history.versions:
        if version.body is None or version.deleted is not None or version.at < document.created:
            break
        versions.append((version.at, document_role(document, version.body)))
    if not versions:
        return [current], document.edited
    oldest = versions[-1][0]
    complete = oldest == document.created and len(versions) == history.total
    return versions[::-1], None if complete else oldest


def wait_start(issue: OpenIssue, histories: Mapping[str, StatusHistory]) -> tuple[str, datetime | None]:
    timeline: list[tuple[datetime, int, str]] = []
    unknown_before = datetime.min.replace(tzinfo=UTC)
    for index, document in enumerate(status_documents(issue)):
        versions, unknown = document_versions(document, histories.get(document.id))
        if unknown is not None:
            unknown_before = max(unknown_before, unknown)
        timeline.extend((at, index, role) for at, role in versions)
    visible: dict[int, tuple[int, str]] = {}
    current = ""
    since: datetime | None = None
    order = 0
    for at, versions in groupby(sorted(timeline, key=lambda event: event[:2]), key=lambda event: event[0]):
        for _, index, role in versions:
            order += 1
            if role:
                visible[index] = (order, role)
            else:
                visible.pop(index, None)
        latest = max(visible.values(), default=None)
        actor = latest[1] if latest else ""
        if actor != current:
            current, since = actor, at
    return current, since if since is not None and since > unknown_before else None


def issue_wait(issue: OpenIssue) -> tuple[WaitingOn, WaitingIssue | None]:
    if issue.comments.earlier:
        return "unknown", None
    role, since = wait_start(issue, {})
    if role in {"you", "client"}:
        person = "you" if role == "you" else "client"
        return person, WaitingIssue(number=issue.number, title=issue.title, person=person, since=since)
    if role in {"nobody", "none"}:
        return "nobody", None
    if role.startswith(("person:", "event:")):
        return "unknown", None
    claim = working_agent(issue)
    if claim == "nobody" and role and role != "agent" and not role.startswith("agent:"):
        return "unknown", None
    return claim, None


def is_planning_comment(comment: Comment) -> bool:
    return bool(comment.author and (comment.author.login in {"shiny-code-app", "shiny-code-app[bot]", "cbusillo"}))


def earlier_claim(body: str) -> int | None:
    for token in markdown.parse(body):
        if token.level == 0 and token.type == "html_block" and (match := CLAIM.fullmatch(token.content.strip())):
            try:
                claim = json.loads(match[1])
            except ValueError:
                continue
            if not isinstance(claim, dict):
                continue
            record = cast(dict[str, Any], claim)
            if isinstance(record.get("worker"), str) and record["worker"]:
                previous = record.get("resume_from")
                return int(previous) if isinstance(previous, str) and previous.isdecimal() else 0
    return None


def working_agent(issue: OpenIssue) -> WaitingOn:
    finished: set[int] = set()
    for comment in reversed(issue.comments.nodes):
        if not is_planning_comment(comment):
            continue
        if match := RELEASE.match(comment.body):
            finished.add(int(match[1]))
        if (resumed := earlier_claim(comment.body)) is not None:
            if resumed:
                finished.add(resumed)
            if comment.number not in finished:
                return "agent"
    return "nobody"


def sort_waiting_issues(issues: list[WaitingIssue]) -> tuple[WaitingIssue, ...]:
    return tuple(sorted(issues, key=lambda issue: (issue.since or datetime.max.replace(tzinfo=UTC), issue.number)))


def add_issue_waits(answer: WorkCounts, issues: list[OpenIssue]) -> None:
    counts: dict[WaitingOn, int] = {"you": 0, "client": 0, "agent": 0, "nobody": 0, "unknown": 0}
    waiting: list[WaitingIssue] = []
    for issue in issues:
        actor, details = issue_wait(issue)
        counts[actor] += 1
        if details is not None:
            waiting.append(details)
    answer.groups = counts
    answer.waiting_issues = sort_waiting_issues(waiting)


def issue_list(repository: str) -> str:
    return f"https://github.com/{repository}/issues?" + urlencode({"q": "is:issue is:open"})


def pull_request_list(repository: str) -> str:
    return f"https://github.com/{repository}/pulls?" + urlencode({"q": "is:pr is:open"})


def finish_note(comment: Comment) -> str:
    lines = comment.body.splitlines()
    return lines[0].strip().strip("*").removesuffix(".") if lines else ""


def finish_head(comment: Comment, head: str) -> bool:
    return HANDOFF_HEAD.findall(comment.body) == [head]


def ready_to_wait(
    pull: OpenPull, target: str, native: Mapping[int, MergeReading], *, director_client: bool = True
) -> tuple[bool | None, str]:
    if pull.draft or pull.base != target or pull.state in ("DIRTY", "UNSTABLE") or pull.review == "CHANGES_REQUESTED":
        return False, ""
    comments = sorted(
        (comment for comment in pull.comments.nodes if is_planning_comment(comment)),
        key=lambda comment: (comment.edited or comment.created, comment.number),
        reverse=True,
    )
    handoff = next((comment for comment in comments if (note := finish_note(comment)) == READY or note.startswith(HELD)), None)
    note = finish_note(handoff) if handoff else ""
    heads = HANDOFF_HEAD.findall(handoff.body) if handoff else []
    held_here = not heads or heads == [pull.head]
    hold = note.removeprefix(HELD).strip() if note.startswith(HELD) and held_here else ""
    known = native.get(pull.number)
    if known and known.client_wait:
        return False, ""
    same = known if known and known.head == pull.head else None
    checks = pull.checks()
    if checks not in (None, "SUCCESS") or (same is not None and not same.ready):
        return False, ""
    if pull.review == "REVIEW_REQUIRED" or (hold.casefold() == "the client's acceptance" and same is None):
        return False, ""
    declared = bool(handoff and finish_head(handoff, pull.head))
    if hold and not heads and not declared:
        declared = any(finish_note(comment) == READY and finish_head(comment, pull.head) for comment in comments)
    reviewed = director_client and any(finish_note(comment) == REVIEWED and finish_head(comment, pull.head) for comment in comments)
    if same is None and not (declared or (reviewed and checks == "SUCCESS")):
        return (None if known or reviewed or pull.comments.earlier else False), ""
    reason = same.reason if same else ""
    if hold and hold.casefold() != "the client's acceptance" and (heads or declared):
        reason = waiting_reason(hold) or reason
    return True, reason


def waiting_reason(reason: str) -> str:
    words = reason.casefold().replace("\u2019", "'")
    if any(phrase in words for phrase in ("merging is on hold", "merging is paused", "merge hold", "hold on merging")):
        return MERGING_HELD
    if any(who in words for who in ("server", "worker", "git host", "github")) and any(
        silent in words for silent in ("did not answer", "didn't answer", "doesn't answer", "does not answer", "not answering")
    ):
        return MERGER_UNAVAILABLE
    return ""


def finished_since(pull: OpenPull, native: MergeReading | None, *, director_client: bool = True) -> datetime | None:
    times: list[datetime] = []
    passed = pull.commits[0].passed_at() if pull.commits else None
    if passed and native and native.head == pull.head and native.ready and native.recorded:
        if not director_client:
            return max(native.recorded, passed or native.recorded)
        times.append(native.recorded)
    for comment in pull.comments.nodes:
        if not is_planning_comment(comment) or not finish_head(comment, pull.head):
            continue
        note = finish_note(comment)
        at = comment.edited or comment.created
        if note == READY or (note.startswith(HELD) and note.removeprefix(HELD).casefold() != "the client's acceptance"):
            if director_client or not (native and native.head == pull.head and native.ready):
                times.append(at)
        elif note == REVIEWED and director_client and passed:
            times.append(max(at, passed))
    if not times:
        return None
    earliest = min(times)
    return max(earliest, passed or earliest)


def finished_changes(client: GitHub[Any], repository: str, total: int, stopped: Event, sources: MergeSources) -> FinishedChanges:
    cursor = None
    seen: set[int] = set()
    waiting, incomplete = 0, False
    reasons: set[str] = set()
    ages: list[datetime] = []
    for _ in range(PAGE_LIMIT):
        if stopped.is_set():
            break
        data = repository_data(client, repository, OPEN_CHANGES, cursor=cursor, checks=sources.checks)
        default = data.get("defaultBranchRef")
        if not default:
            break
        connection = data["pullRequests"]
        if connection["totalCount"] != total:
            break
        for node in connection["nodes"]:
            pull = OpenPull.model_validate(node)
            if pull.number in seen:
                message = "The pull request list changed during the read."
                raise GitHostError(message)
            seen.add(pull.number)
            ready, reason = ready_to_wait(pull, default["name"], sources.native, director_client=sources.director_client)
            waiting += int(ready is True)
            incomplete |= ready is None
            if ready and (at := finished_since(pull, sources.native.get(pull.number), director_client=sources.director_client)):
                ages.append(at)
            if known_reason := waiting_reason(reason):
                reasons.add(known_reason)
        if not connection["pageInfo"]["hasNextPage"]:
            break
        cursor = connection["pageInfo"]["endCursor"]
    return FinishedChanges(
        waiting=waiting, reasons=tuple(sorted(reasons)), incomplete=incomplete or len(seen) != total, oldest=min(ages, default=None)
    )


def access_refused(error: Exception) -> bool:
    if isinstance(error, GraphQLFailed):
        return any(entry.type in {"FORBIDDEN", "UNAUTHORIZED", "NOT_FOUND"} for entry in error.response.errors or ())
    if isinstance(error, GitHubException) and refused_token(error):
        return True
    return isinstance(error, RequestFailed) and error.response.status_code in {
        HTTPStatus.FORBIDDEN,
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.NOT_FOUND,
    }


def read_problem(repository: str, section: str, error: Exception, answer: WorkCounts) -> None:
    if isinstance(error, GitHubException):
        error = refusal_of(error) or error
    _logger.info("Could not read work counts for %s (%s, %s).", repository, section, type(error).__name__)
    if isinstance(error, RateLimitExceeded):
        answer.retry_after = error.retry_after.total_seconds()
    elif section == "issues":
        answer.issues_denied = access_refused(error)
    elif section == "changes":
        answer.repository_denied = access_refused(error)


def repository_data(client: GitHub[Any], repository: str, query: str, **values: str | int | None) -> dict[str, Any]:
    missing = "GitHub didn't return this repository."
    owner, name = repository.split("/", 1)
    result = client.graphql(query, {"owner": owner, "repo": name, **values}).get("repository")
    if not isinstance(result, dict):
        raise GitHostError(missing)
    data = cast(dict[str, Any], result)
    found = data.get("nameWithOwner")
    if not isinstance(found, str) or found.casefold() != repository.casefold():
        raise GitHostError(missing)
    return data


def issue_pages(client: GitHub[Any], repository: str, query: str, stopped: Event, **values: str) -> Iterator[dict[str, Any]]:
    cursor = None
    fetched: set[int] = set()
    changed = "The issue list changed during the read."
    for _ in range(PAGE_LIMIT):
        if stopped.is_set():
            message = "The work count read stopped."
            raise GitHostError(message)
        connection = repository_data(client, repository, query, cursor=cursor, **values)["issues"]
        for node in connection["nodes"]:
            if node["number"] in fetched:
                raise GitHostError(changed)
            fetched.add(node["number"])
            yield node
        if not connection["pageInfo"]["hasNextPage"]:
            if len(fetched) != connection["totalCount"]:
                raise GitHostError(changed)
            return
        cursor = connection["pageInfo"]["endCursor"]
    message = "GitHub didn't return the whole issue list in one refresh."
    raise GitHostError(message)


def read_waits(client: GitHub[Any], repository: str, issues: list[OpenIssue], stopped: Event) -> None:
    reads = 0
    for issue in issues:
        while issue.comments.earlier:
            if stopped.is_set() or reads >= PAGE_LIMIT:
                return
            if not issue.comments.cursor:
                break
            older = repository_data(client, repository, OLDER_COMMENTS, issue=issue.number, before=issue.comments.cursor)
            page = Comments.model_validate(older["issue"]["comments"])
            page.nodes.extend(issue.comments.nodes)
            issue.comments = page
            reads += 1


def wait_edit_ids(issue: OpenIssue, person: PersonWaiting) -> Iterator[str]:
    documents = sorted(status_documents(issue), key=status_time)
    for _, group in groupby(reversed(documents), key=status_time):
        versions = list(group)
        roles = (document_role(document, document.body) for document in versions)
        role = next((role for role in roles if role), "")
        if role and role != person:
            break
        yield from (document.id for document in versions if document.edited and document.id)


def edit_nodes(client: GitHub[Any], ids: list[str]) -> list[object]:
    try:
        result = client.graphql(STATUS_EDITS, {"ids": ids})
    except GraphQLFailed as error:
        result = error.response.data
        if not result:
            raise
    return cast(list[object], result["nodes"])


def read_wait_dates(client: GitHub[Any], repository: str, answer: WorkCounts, issues: list[OpenIssue]) -> None:
    missing: dict[int, PersonWaiting] = {
        waiting.number: waiting.person for waiting in answer.waiting_issues if waiting.since is None
    }
    candidates = {issue.number: issue for issue in issues if issue.number in missing}
    ids = list(
        dict.fromkeys(identifier for number, issue in candidates.items() for identifier in wait_edit_ids(issue, missing[number]))
    )
    if not ids:
        return
    if len(ids) > EDIT_DOCUMENT_LIMIT:
        _logger.info("Wait-date read for %s left out %s edited documents.", repository, len(ids) - EDIT_DOCUMENT_LIMIT)
    try:
        nodes = edit_nodes(client, ids[:EDIT_DOCUMENT_LIMIT])
    except READ_ERRORS as error:
        read_problem(repository, "wait dates", error, answer)
        return
    histories: dict[str, StatusHistory] = {}
    for node in nodes:
        if node is None:
            continue
        try:
            history = StatusHistory.model_validate(node)
        except ValidationError as error:
            read_problem(repository, "wait date", error, answer)
            continue
        histories[history.id] = history
    updated: list[WaitingIssue] = []
    for waiting in answer.waiting_issues:
        if issue := candidates.get(waiting.number):
            role, since = wait_start(issue, histories)
            if role == waiting.person and since is not None:
                updated.append(waiting.model_copy(update={"since": since}))
                continue
        updated.append(waiting)
    answer.waiting_issues = sort_waiting_issues(updated)


def issue_counts(client: GitHub[Any], repository: str, answer: WorkCounts, stopped: Event) -> WorkCounts:
    try:
        issues = [
            issue
            for row in issue_pages(client, repository, OPEN_ISSUES, stopped)
            if not (issue := OpenIssue.model_validate(row)).is_dashboard()
        ]
    except READ_ERRORS as error:
        read_problem(repository, "issues", error, answer)
        return answer
    answer.issues = len(issues)
    try:
        read_waits(client, repository, issues, stopped)
    except READ_ERRORS as error:
        read_problem(repository, "discussion", error, answer)
    add_issue_waits(answer, issues)
    if stopped.is_set() or answer.retry_after is not None:
        return answer
    cutoff = answer.at - HISTORY
    try:
        answer.change = sum(
            HistoryIssue.model_validate(row).change_since(cutoff)
            for row in issue_pages(client, repository, ISSUE_HISTORY, stopped, since=cutoff.isoformat())
        )
    except READ_ERRORS as error:
        read_problem(repository, "history", error, answer)
    if not (stopped.is_set() or answer.retry_after is not None):
        read_wait_dates(client, repository, answer, issues)
    return answer


def read_work(
    repository: str, stopped: Event, native: Mapping[int, MergeReading] | None = None, *, director_client: bool = True
) -> WorkCounts:
    answer = WorkCounts(at=datetime.now(UTC))
    private = True
    try:
        with reader(repository, events=True) as client:
            try:
                data = repository_data(client, repository, COUNTS)
                private = bool(data["isPrivate"])
                pulls = data["pullRequests"]["totalCount"]
                if not isinstance(pulls, int):
                    message = "GitHub didn't return a pull request count."
                    raise GitHostError(message)
                answer.changes = pulls
            except READ_ERRORS as error:
                read_problem(repository, "changes", error, answer)
            if answer.changes is not None and not stopped.is_set():
                try:
                    sources = MergeSources(native=native or {}, checks=not private, director_client=director_client)
                    answer.finished = finished_changes(client, repository, answer.changes, stopped, sources)
                except READ_ERRORS as error:
                    read_problem(repository, "finished changes", error, answer)
    except READ_ERRORS as error:
        read_problem(repository, "changes", error, answer)
        return answer
    if stopped.is_set() or answer.repository_denied or answer.retry_after is not None:
        return answer
    try:
        with app_client(repository, "issues") as client:
            return issue_counts(client, repository, answer, stopped)
    except READ_ERRORS as error:
        read_problem(repository, "issues", error, answer)
    return answer
