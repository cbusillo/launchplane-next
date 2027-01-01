import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event
from typing import Any, Final, Literal, cast
from urllib.parse import urlencode

from githubkit import GitHub
from githubkit.exception import GitHubException, GraphQLFailed, RateLimitExceeded, RequestFailed
from markdown_it import MarkdownIt
from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from launchplane.git_host import GitHostError, reader

PAGE_LIMIT: Final = 6
HISTORY: Final = timedelta(days=7)
ACTOR: Final = re.compile(r"(?im)^(?:\*\*)?Next actor(?:\*\*)?:(?:\*\*)?[ \t]*(?P<actor>[^\r\n]+)")
CLAIM: Final = re.compile(r"(?m)^<!-- github-plan:claim \{.+\} -->$")
RELEASE: Final = re.compile(r"^Released claim (\d+)\b")
type WaitingOn = Literal["you", "client", "agent", "nobody", "unknown"]
READ_ERRORS = (GitHostError, GitHubException, ValidationError, KeyError, TypeError, AttributeError, ValueError)
markdown = MarkdownIt()
_logger = logging.getLogger(__name__)

COUNTS = """
query WorkCounts($owner: String!, $repo: String!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        pullRequests(states: OPEN) { totalCount }
    }
}
"""

OPEN_ISSUES = """
query OpenIssues($owner: String!, $repo: String!, $cursor: String) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issues(first: 100, after: $cursor, states: OPEN) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes {
                number title body createdAt lastEditedAt author { login }
                comments(last: 30) {
                    pageInfo { hasPreviousPage startCursor }
                    nodes { fullDatabaseId body createdAt author { login } }
                }
            }
        }
    }
}
"""

OLDER_COMMENTS = """
query OlderIssueComments($owner: String!, $repo: String!, $issue: Int!, $before: String!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issue(number: $issue) {
            comments(last: 100, before: $before) {
                pageInfo { hasPreviousPage startCursor }
                nodes { fullDatabaseId body createdAt author { login } }
            }
        }
    }
}
"""

ISSUE_HISTORY = """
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


class WorkCounts(BaseModel):
    at: AwareDatetime
    issues: int | None = None
    change: int | None = None
    changes: int | None = None
    groups: dict[WaitingOn, int] | None = None
    issues_denied: bool = False
    retry_after: float | None = Field(default=None, exclude=True)


class Author(BaseModel):
    login: str


class Issue(BaseModel):
    title: str
    author: Author | None

    def is_dashboard(self) -> bool:
        return self.title == "Dependency Dashboard" and self.author is not None and self.author.login == "renovate"


class Comment(BaseModel):
    number: int = Field(alias="fullDatabaseId")
    created: AwareDatetime = Field(alias="createdAt")
    body: str
    author: Author | None


class Comments(BaseModel):
    nodes: list[Comment]
    earlier: bool = Field(validation_alias=AliasPath("pageInfo", "hasPreviousPage"))
    cursor: str | None = Field(default=None, validation_alias=AliasPath("pageInfo", "startCursor"))


class OpenIssue(Issue):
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
            raise GitHostError("An issue moved between repositories this week.")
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
        if token.level != 0:
            continue
        if token.type == "heading_open":
            if in_status:
                return ""
            in_status = tokens[index + 1].content.casefold() == "current status"
        if token.type == "paragraph_open" and (match := ACTOR.search(tokens[index + 1].content)):
            if in_status:
                return match["actor"]
            if not before_status:
                before_status = match["actor"]
    return "" if in_status or needs_status else before_status


def current_actor(issue: OpenIssue) -> str | None:
    body_at = issue.edited or issue.created
    for comment in reversed(issue.comments.nodes):
        if comment.created < body_at:
            break
        if is_planning_comment(comment) and (actor := actor_line(comment.body, needs_status=True)):
            return actor
    if issue.comments.earlier and (not issue.comments.nodes or issue.comments.nodes[0].created > body_at):
        return None
    return actor_line(issue.body)


def open_actor(issue: OpenIssue) -> WaitingOn | None:
    actor = current_actor(issue)
    if actor is None:
        return None
    role = actor.strip().casefold().removeprefix("the ").partition(" ")[0]
    if role in {"person:owner", "person:director", "person:cbusillo", "director", "chris", "you"}:
        return "you"
    if role in {"person:client", "client"} or role.startswith("client:"):
        return "client"
    if role and role != "agent" and not role.startswith("agent:"):
        return "unknown"
    return working_agent(issue)


def is_planning_comment(comment: Comment) -> bool:
    return bool(comment.author and (comment.author.login in {"shiny-code-app", "shiny-code-app[bot]", "cbusillo"}))


def working_agent(issue: OpenIssue) -> WaitingOn | None:
    released: set[int] = set()
    for comment in reversed(issue.comments.nodes):
        if not is_planning_comment(comment):
            continue
        body = comment.body.replace("\r\n", "\n")
        if match := RELEASE.match(body):
            released.add(int(match[1]))
        if body.startswith("Claimed by ") and CLAIM.search(body):
            return "nobody" if comment.number in released else "agent"
    return None if issue.comments.earlier else "nobody"


def waiting_counts(issues: list[OpenIssue]) -> dict[WaitingOn, int]:
    counts: dict[WaitingOn, int] = {"you": 0, "client": 0, "agent": 0, "nobody": 0, "unknown": 0}
    for issue in issues:
        actor: WaitingOn = open_actor(issue) or "unknown"
        counts[actor] += 1
    return counts


def issue_list(repository: str) -> str:
    return f"https://github.com/{repository}/issues?" + urlencode({"q": "is:issue is:open"})


def pull_request_list(repository: str) -> str:
    return f"https://github.com/{repository}/pulls?" + urlencode({"q": "is:pr is:open"})


def read_problem(repository: str, section: str, error: Exception, answer: WorkCounts) -> None:
    _logger.info("Could not read work counts for %s (%s, %s).", repository, section, type(error).__name__)
    if isinstance(error, RateLimitExceeded):
        answer.retry_after = error.retry_after.total_seconds()
        return
    if isinstance(error, GraphQLFailed):
        codes = {entry.type for entry in error.response.errors or ()}
        if "RATE_LIMITED" in codes:
            answer.retry_after = 0
        elif section == "issues":
            answer.issues_denied = bool(codes & {"FORBIDDEN", "UNAUTHORIZED", "NOT_FOUND"})
    elif section == "issues" and isinstance(error, RequestFailed):
        answer.issues_denied = error.response.status_code in {HTTPStatus.FORBIDDEN, HTTPStatus.UNAUTHORIZED, HTTPStatus.NOT_FOUND}


def repository_data(client: GitHub[Any], repository: str, query: str, **values: str | int | None) -> dict[str, Any]:
    owner, name = repository.split("/", 1)
    result = client.graphql(query, {"owner": owner, "repo": name, **values}).get("repository")
    if not isinstance(result, dict):
        raise GitHostError("GitHub didn't return this repository.")
    data = cast(dict[str, Any], result)
    found = data.get("nameWithOwner")
    if not isinstance(found, str) or found.casefold() != repository.casefold():
        raise GitHostError("GitHub didn't return this repository.")
    return data


def issue_pages(client: GitHub[Any], repository: str, query: str, stopped: Event, **values: str) -> Iterator[dict[str, Any]]:
    cursor = None
    fetched: set[int] = set()
    for _ in range(PAGE_LIMIT):
        if stopped.is_set():
            raise GitHostError("The work count read stopped.")
        connection = repository_data(client, repository, query, cursor=cursor, **values)["issues"]
        for node in connection["nodes"]:
            if node["number"] in fetched:
                raise GitHostError("The issue list changed during the read.")
            fetched.add(node["number"])
            yield node
        if not connection["pageInfo"]["hasNextPage"]:
            if len(fetched) != connection["totalCount"]:
                raise GitHostError("The issue list changed during the read.")
            return
        cursor = connection["pageInfo"]["endCursor"]
    raise GitHostError("GitHub didn't return the whole issue list in one refresh.")


def read_waits(client: GitHub[Any], repository: str, issues: list[OpenIssue], stopped: Event) -> None:
    reads = 0
    for issue in issues:
        while open_actor(issue) is None:
            if stopped.is_set() or reads >= PAGE_LIMIT:
                return
            if not issue.comments.cursor:
                break
            older = repository_data(client, repository, OLDER_COMMENTS, issue=issue.number, before=issue.comments.cursor)
            page = Comments.model_validate(older["issue"]["comments"])
            page.nodes.extend(issue.comments.nodes)
            issue.comments = page
            reads += 1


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
    answer.groups = waiting_counts(issues)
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
    return answer


def read_work(repository: str, stopped: Event) -> WorkCounts:
    answer = WorkCounts(at=datetime.now(UTC))
    try:
        with reader(repository, events=True) as client:
            pulls = repository_data(client, repository, COUNTS)["pullRequests"]["totalCount"]
            if not isinstance(pulls, int):
                raise GitHostError("GitHub didn't return a pull request count.")
            answer.changes = pulls
            return issue_counts(client, repository, answer, stopped)
    except READ_ERRORS as error:
        read_problem(repository, "changes", error, answer)
        return answer
