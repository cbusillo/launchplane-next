import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any, Final, Literal, cast

from githubkit import GitHub
from githubkit.exception import GitHubException
from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from launchplane.git_host import GitHostError, reader

PAGE_LIMIT: Final = 6
HISTORY: Final = timedelta(days=7)
ACTOR: Final = re.compile(r"(?im)^Next actor:[ \t]*(?P<actor>[^\r\n]+)")
CLAIM: Final = re.compile(r"(?m)^<!-- github-plan:claim \{.+\} -->$")
RELEASE: Final = re.compile(r"^Released claim (\d+)\b")
type WaitingOn = Literal["you", "client", "agent", "nobody"]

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
        issues(first: 50, after: $cursor, states: OPEN) {
            totalCount
            pageInfo { hasNextPage endCursor }
            nodes {
                number title body author { login }
                comments(last: 30) {
                    pageInfo { hasPreviousPage startCursor }
                    nodes { fullDatabaseId body author { login } }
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
                nodes { fullDatabaseId body author { login } }
            }
        }
    }
}
"""

ISSUE_HISTORY = """
query IssueHistory($owner: String!, $repo: String!, $cursor: String, $since: DateTime!) {
    repository(owner: $owner, name: $repo) {
        nameWithOwner
        issues(first: 50, after: $cursor, filterBy: {since: $since}, orderBy: {field: UPDATED_AT, direction: DESC}) {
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


class Author(BaseModel):
    login: str


class Issue(BaseModel):
    title: str
    author: Author | None

    def is_dashboard(self) -> bool:
        return self.title == "Dependency Dashboard" and self.author is not None and self.author.login == "renovate"


class Comment(BaseModel):
    number: int = Field(alias="fullDatabaseId")
    body: str
    author: Author | None


class Comments(BaseModel):
    nodes: list[Comment]
    earlier: bool = Field(validation_alias=AliasPath("pageInfo", "hasPreviousPage"))
    cursor: str | None = Field(default=None, validation_alias=AliasPath("pageInfo", "startCursor"))


class OpenIssue(Issue):
    number: int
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


def open_actor(issue: OpenIssue) -> WaitingOn | None:
    for body in (comment.body for comment in reversed(issue.comments.nodes) if is_planning_comment(comment)):
        if (status := body.partition("## Current Status\n")[2]) and (match := ACTOR.search(status)):
            return waiting_on_person(match["actor"]) or working_agent(issue)
    match = ACTOR.search(issue.body.partition("## Current Status\n")[2] or issue.body)
    if match and (person := waiting_on_person(match["actor"])):
        return person
    return working_agent(issue)


def waiting_on_person(actor: str) -> Literal["you", "client"] | None:
    role = actor.strip().lower()
    if role in {"person:owner", "person:director", "person:cbusillo", "director", "you"}:
        return "you"
    if role in {"person:client", "client"} or role.startswith("client:"):
        return "client"
    return None


def is_planning_comment(comment: Comment) -> bool:
    return bool(comment.author and (comment.author.login in {"shiny-code-app", "shiny-code-app[bot]", "cbusillo"}))


def working_agent(issue: OpenIssue) -> WaitingOn | None:
    released: set[int] = set()
    for comment in reversed(issue.comments.nodes):
        if not is_planning_comment(comment):
            continue
        if match := RELEASE.match(comment.body):
            released.add(int(match[1]))
        if comment.number not in released and CLAIM.search(comment.body):
            return "agent"
    return None if issue.comments.earlier else "nobody"


def waiting_counts(issues: list[OpenIssue]) -> dict[WaitingOn, int] | None:
    counts: dict[WaitingOn, int] = {"you": 0, "client": 0, "agent": 0, "nobody": 0}
    for issue in issues:
        if (person := open_actor(issue)) is None:
            return None
        counts[person] += 1
    return counts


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


def read_waits(client: GitHub[Any], repository: str, issues: list[OpenIssue], stopped: Event) -> dict[WaitingOn, int] | None:
    reads = 0
    for issue in issues:
        while open_actor(issue) is None:
            if stopped.is_set() or reads >= PAGE_LIMIT or not issue.comments.cursor:
                return None
            older = repository_data(client, repository, OLDER_COMMENTS, issue=issue.number, before=issue.comments.cursor)
            page = Comments.model_validate(older["issue"]["comments"])
            page.nodes.extend(issue.comments.nodes)
            issue.comments = page
            reads += 1
    return waiting_counts(issues)


def issue_counts(client: GitHub[Any], repository: str, answer: WorkCounts, stopped: Event) -> WorkCounts:
    try:
        issues = [
            issue
            for row in issue_pages(client, repository, OPEN_ISSUES, stopped)
            if not (issue := OpenIssue.model_validate(row)).is_dashboard()
        ]
    except GitHostError, GitHubException, ValidationError, KeyError, TypeError, AttributeError:
        return answer
    answer.issues = len(issues)
    try:
        answer.groups = read_waits(client, repository, issues, stopped)
    except GitHostError, GitHubException, ValidationError, KeyError, TypeError, AttributeError:
        answer.groups = None
    cutoff = answer.at - HISTORY
    try:
        answer.change = sum(
            HistoryIssue.model_validate(row).change_since(cutoff)
            for row in issue_pages(client, repository, ISSUE_HISTORY, stopped, since=cutoff.isoformat())
        )
    except GitHostError, GitHubException, ValidationError, KeyError, TypeError, AttributeError:
        return answer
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
    except GitHostError, GitHubException, KeyError, TypeError, AttributeError:
        return answer
