import base64
import io
import os
import re
import zipfile
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final, Literal, cast
from urllib.parse import quote

from githubkit import AppInstallationAuthStrategy, GitHub
from githubkit.exception import GitHubException, GraphQLMissingPageInfo, RequestError, RequestFailed, RequestTimeout
from githubkit.utils import UNSET

# noinspection PyPackageRequirements
from githubkit_schemas.latest.types import AppPermissionsType  # pyright: ignore[reportMissingTypeStubs]

# noinspection PyPackageRequirements
from githubkit_schemas.v2026_03_10.models import WorkflowRun  # pyright: ignore[reportMissingTypeStubs]
from httpx2 import TransportError
from jwt.exceptions import InvalidKeyError
from pydantic import AliasPath, BaseModel, Field, ValidationError

from launchplane.down_alert import eastern_time
from launchplane.workflow import Publisher

MERGER_UNAVAILABLE: Final = "The server that merges doesn't answer"


class GitHostError(Exception):
    pass


class GitHostUnresponsiveError(GitHostError):
    pass


def failed_host_read(error: Exception, message: str) -> GitHostError:
    cause = getattr(error, "exc", None)
    if isinstance(error, RequestTimeout) or (isinstance(error, RequestError) and isinstance(cause, TransportError)):
        return GitHostUnresponsiveError(message)
    return GitHostError(message)


# The git host answered, and what was asked for is not a build of the product.
class NotABuild(GitHostError):
    pass


class BuildNotPublished(NotABuild):
    pass


class Manifest(BaseModel):
    source_commit: str
    repository: str = Field(validation_alias=AliasPath("image", "repository"))
    digest: str = Field(validation_alias=AliasPath("image", "digest"), pattern=r"^sha256:[0-9a-f]{64}$")


def reader_directory() -> Path:
    return Path(os.environ.get("LAUNCHPLANE_READER_DIRECTORY", "/run/launchplane/reader"))


MERGE_CREDENTIAL: Final = Path("/run/launchplane/merge")
type Access = Literal["identity", "build", "events", "issues", "comment", "inspect", "merge"]


def app_client(repository: str | None, access: Access) -> GitHub[AppInstallationAuthStrategy]:
    folder = MERGE_CREDENTIAL if access in ("inspect", "merge") else reader_directory()
    permissions: dict[str, AppPermissionsType] = {
        "identity": {"metadata": "read"},
        "build": {"actions": "read"},
        "events": {"actions": "read", "pull_requests": "read", "contents": "read"},
        "issues": {"issues": "read"},
        "comment": {"pull_requests": "write"},
        "inspect": {
            "contents": "read",
            "pull_requests": "read",
            "actions": "read",
            "administration": "read",
            "checks": "read",
            "statuses": "read",
        },
        "merge": {
            "contents": "write",
            "pull_requests": "write",
            "workflows": "write",
            "actions": "read",
            "administration": "read",
            "checks": "read",
            "statuses": "read",
        },
    }
    try:
        auth = AppInstallationAuthStrategy(
            app_id=int((folder / "app-id").read_text()),
            private_key=(folder / "private-key.pem").read_text(),
            installation_id=int((folder / "installation-id").read_text()),
            repositories=[repository.split("/")[1]] if repository else UNSET,
            # noinspection PyTypeChecker
            permissions=permissions[access],
        )
    except OSError, ValueError:
        raise GitHostError(f"Could not read the GitHub App in {folder}. Check its mounted ID files and signing key.") from None
    return GitHub(auth, base_url=os.getenv("LAUNCHPLANE_GIT_HOST"), timeout=20, http_cache=False, auto_retry=False)


def reader(repository: str, *, events: bool = False) -> GitHub[AppInstallationAuthStrategy]:
    return app_client(repository, "events" if events else "build")


def linked_change_body(repository: str, source_link: str) -> str | None:
    path = rf"https://github\.com/{re.escape(repository)}/pull/([1-9][0-9]{{0,8}})/?(?:[?#].*)?"
    match = re.fullmatch(path, source_link, re.IGNORECASE)
    if match is None:
        return None
    number = int(match[1])
    owner, name = repository.split("/")
    try:
        with reader(repository, events=True) as client:
            change = client.rest.pulls.get(owner, name, number).parsed_data
            if change.number != number or change.base.repo.full_name.casefold() != repository.casefold():
                raise GitHostError("The git host returned a different change.")
            return change.body or ""
    except GitHubException, ValidationError:
        raise GitHostError("Could not read the change note from the git host.") from None


PREVIEW_COMMENT: Final = "<!-- launchplane-preview -->"


class CannotComment(GitHostError):
    pass


def publish_preview_comment(repository: str, number: int, body: str, *, create: bool = True) -> bool:
    try:
        return write_preview_comment(repository, number, body, create=create)
    except GitHubException as error:
        if refused_token(error):
            raise CannotComment(f"Launchplane's GitHub App can only read {repository}.") from None
        raise


def write_preview_comment(repository: str, number: int, body: str, *, create: bool) -> bool:
    owner, name = repository.split("/")
    with app_client(repository, "comment") as client:
        change = client.rest.pulls.get(owner, name, number).parsed_data
        if (
            change.number != number
            or change.state != "open"
            or change.base.repo.full_name != repository
            or not change.head.repo
            or change.head.repo.id != change.base.repo.id
        ):
            return False
        text = f"{PREVIEW_COMMENT}\n{body}"
        # noinspection PyTypeChecker
        for comment in client.rest.paginate(client.rest.issues.list_comments, None, owner, name, number, per_page=100):
            app = comment.performed_via_github_app
            if app and app.id == client.auth.app_id and comment.body and comment.body.startswith(f"{PREVIEW_COMMENT}\n"):
                if comment.body != text:
                    client.rest.issues.update_comment(owner, name, comment.id, data={"body": text})
                return True
        if create:
            client.rest.issues.create_comment(owner, name, number, data={"body": text})
        return create


def matches_preview(run: WorkflowRun, number: int, repository_id: int) -> bool:
    return any(
        change.number == number
        and change.base.repo.id == repository_id
        and change.head.repo.id == repository_id
        and change.head.sha == run.head_sha
        for change in (run.pull_requests or ())
    )


# A run can pass and publish nothing. One that published has a manifest for its attempt, which names the image by digest.
def verified_manifest(
    client: GitHub[Any],
    source: Publisher,
    run: int,
    *,
    expected: PublicationTarget | None = None,
    preview: int | None = None,
) -> Manifest:
    repository, workflow, image = source.repository, source.workflow, source.image
    actions, (owner, name) = client.rest.actions, repository.split("/")
    try:
        found = actions.get_workflow_run(owner, name, run).parsed_data
        if expected is not None and not expected.matches(found):
            raise NotABuild(f"Run {run} no longer matches the selected publication.")
        if preview is not None and not matches_preview(found, preview, found.repository.id):
            raise NotABuild(f"Run {run} does not verify the head of preview {preview}. Name a publishing run of that pull request.")
        attempt = f"artifact-manifest-{found.run_attempt}"
        artifacts = actions.list_workflow_run_artifacts(owner, name, run, name=attempt).parsed_data.artifacts
        manifests = [each for each in artifacts if each.name == attempt]
        if not manifests:
            raise NotABuild(f"Run {run} of {repository} published no image: it has no manifest for attempt {found.run_attempt}.")
        if len(manifests) != 1 or manifests[0].expired:
            raise GitHostError(f"Cannot verify run {run} of {repository}. Its publishing manifest is ambiguous or expired.")
        download = actions.download_artifact(owner, name, manifests[0].id, "zip")
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            manifest = Manifest.model_validate_json(archive.read("artifact-manifest.json"))
    except (GitHubException, zipfile.BadZipFile, KeyError, ValidationError, InvalidKeyError) as error:
        reason = f"HTTP {error.response.status_code}" if isinstance(error, RequestFailed) else type(error).__name__
        raise GitHostError(
            f"Reading run {run} of {repository} and its manifest failed ({reason}), "
            "so no build was verified and nothing was changed."
        ) from None
    facts = {
        "its repository": (found.repository.full_name, repository),
        "the repository of its commit": (found.head_repository.full_name, repository),
        "its workflow": (found.path, workflow),
        "its conclusion": (found.conclusion, "success"),
        "the commit in its manifest": (manifest.source_commit, found.head_sha),
        "the image repository in its manifest": (manifest.repository, image),
    }
    if wrong := [f"{what} is {said}, not {must}" for what, (said, must) in facts.items() if said != must]:
        raise NotABuild(f"Run {run} is not a build of this product, so it was refused: {'; '.join(wrong)}. Nothing was changed.")
    return manifest


@dataclass(frozen=True)
class VerifiedBuild:
    image: str
    commit: str


def verify_run(client: GitHub[Any], source: Publisher, run: int, *, preview: int | None = None) -> VerifiedBuild:
    manifest = verified_manifest(client, source, run, preview=preview)
    return VerifiedBuild(f"{source.image}@{manifest.digest}", manifest.source_commit)


def has_reader() -> bool:
    try:
        return any(reader_directory().iterdir())
    except OSError:
        raise GitHostError("Could not check the reader directory. Check the control guest's reader mount.") from None


def published_build(source: Publisher, run: int, *, preview: int | None = None) -> VerifiedBuild:
    if preview is None and not has_reader():
        return public_build(source, run)
    with reader(source.repository) as client:
        return verify_run(client, source, run, preview=preview)


@dataclass(frozen=True)
class ProductionBuild:
    run: int
    attempt: int
    image: str


def production_digest(client: GitHub[Any], repository: str, commit: str, run: int, attempt: int) -> str:
    owner, name = repository.split("/")
    jobs = client.rest.actions.list_jobs_for_workflow_run_attempt(owner, name, run, attempt, per_page=100).parsed_data
    if jobs.total_count != len(jobs.jobs):
        raise NotABuild(f"Cannot read every job from run {run}, attempt {attempt}.")
    publishers = [job for job in jobs.jobs if job.name == "publish-production"]
    if not publishers:
        raise BuildNotPublished(f"CI run {run}, attempt {attempt} has no production publishing job.")
    if len(publishers) != 1:
        raise NotABuild(f"Run {run}, attempt {attempt} has more than one production publishing job.")
    job = publishers[0]
    if (job.run_id, job.run_attempt, job.head_branch, job.head_sha, job.status, job.conclusion) != (
        run,
        attempt,
        "main",
        commit,
        "completed",
        "success",
    ):
        raise NotABuild(f"Run {run}, attempt {attempt} does not have one successful production publishing job.")
    steps = job.steps
    markers = [step for step in steps if step.name.startswith("Production image ")] if isinstance(steps, list) else []
    if not markers:
        raise BuildNotPublished(f"Production publishing run {run}, attempt {attempt} reports no image digest.")
    marker = markers[0]
    digest = re.fullmatch(r"Production image (sha256:[0-9a-f]{64})", marker.name)
    if len(markers) != 1 or marker.status != "completed" or marker.conclusion != "success" or digest is None:
        raise NotABuild(f"Run {run}, attempt {attempt} does not report one production image digest.")
    return digest[1]


def main_build(client: GitHub[Any], source: Publisher, commit: str) -> ProductionBuild:
    owner, name = source.repository.split("/")
    actions = client.rest.actions
    runs = actions.list_workflow_runs(
        owner, name, source.workflow.rsplit("/", 1)[-1], branch="main", event="push", head_sha=commit, per_page=1
    ).parsed_data.workflow_runs
    if not runs:
        raise BuildNotPublished("GitHub returned no CI push run for this commit on main.")
    return production_build(client, source, commit, runs[0])


def public_build(source: Publisher, number: int) -> VerifiedBuild:
    owner, name = source.repository.split("/")
    try:
        with public_reader() as client:
            run = client.rest.actions.get_workflow_run(owner, name, number).parsed_data
            if run.id != number:
                raise NotABuild(f"The git host returned a different run for {number}.")
            return VerifiedBuild(production_build(client, source, run.head_sha, run).image, run.head_sha)
    except (GitHubException, ValidationError) as error:
        reason = f"HTTP {error.response.status_code}" if isinstance(error, RequestFailed) else type(error).__name__
        raise GitHostError(
            f"Could not verify public run {number} of {source.repository} ({reason}). Check the run and retry."
        ) from None


def is_main_push(run: WorkflowRun, repository: str, workflow: str, commit: str) -> bool:
    return (run.event, run.head_branch, run.head_sha, run.path, run.repository.full_name) == (
        "push",
        "main",
        commit,
        workflow,
        repository,
    ) and bool(run.head_repository and run.head_repository.full_name == repository and run.head_repository.id == run.repository.id)


def production_build(client: GitHub[Any], source: Publisher, commit: str, run: WorkflowRun) -> ProductionBuild:
    if not is_main_push(run, source.repository, source.workflow, commit):
        raise NotABuild(f"Run {run.id} is not a push build of the selected main commit.")
    if run.status != "completed" or run.conclusion != "success":
        raise BuildNotPublished(f"CI run {run.id} is {run.conclusion or run.status}.")
    attempt = run.run_attempt
    if not isinstance(attempt, int) or attempt < 1:
        raise NotABuild(f"Run {run.id} does not identify its publishing attempt.")
    digest = production_digest(client, source.repository, commit, run.id, attempt)
    return ProductionBuild(run.id, attempt, f"{source.image}@{digest}")


# The commits that two runs published, and how many commits the newer one has that the other doesn't.
@dataclass(frozen=True)
class PublishedCommits:
    live: str = ""
    testing: str = ""
    ahead: int | None = None


def published_commits(source: Publisher, live_run: int | None, testing_run: int | None) -> PublishedCommits:
    owner, name = source.repository.split("/")
    with explain_failed_reads(), reader(source.repository, events=True) if has_reader() else public_reader() as client:

        def commit_of(run: int | None) -> str:
            try:
                return client.rest.actions.get_workflow_run(owner, name, run).parsed_data.head_sha if run else ""
            except RequestFailed as error:
                if error.response.status_code != HTTPStatus.NOT_FOUND:
                    raise
                return ""

        live, testing = commit_of(live_run), commit_of(testing_run)
        if not live or not testing:
            return PublishedCommits(live, testing)
        compared = client.rest.repos.compare_commits(owner, name, f"{live}...{testing}", per_page=1).parsed_data
        return PublishedCommits(live, testing, compared.ahead_by)


TRAIN_BRANCHES: Final = "launchplane/train/"


@dataclass(frozen=True)
class MergedChange:
    title: str
    body: str


@dataclass(frozen=True)
class Update:
    run: int
    build: str
    newer: bool = True
    changes: tuple[MergedChange, ...] = ()
    commit: str | None = None


def newest_update(source: Publisher, live_run: int | None) -> Update | None:
    owner, name = source.repository.split("/")
    signed_in = has_reader()
    try:
        with reader(source.repository, events=True) if signed_in else public_reader() as client:
            branch = client.rest.repos.get(owner, name).parsed_data.default_branch
            runs = client.rest.actions.list_workflow_runs(
                owner, name, source.workflow.rsplit("/", 1)[-1], branch=branch, event="push", status="success", per_page=20
            ).parsed_data.workflow_runs
            for run in runs:
                try:
                    build = (
                        verify_run(client, source, run.id) if signed_in else production_build(client, source, run.head_sha, run)
                    ).image
                except NotABuild:
                    continue
                update = Update(run.id, build, commit=run.head_sha)
                if live_run is None:
                    return update
                try:
                    return compare_with_live(client, source, update, run.head_sha, branch, live_run)
                except RequestFailed as error:
                    if error.response.status_code != HTTPStatus.NOT_FOUND:
                        raise
                    return update
    except RequestFailed as error:
        raise GitHostError(explain_refusal(error, source.repository, signed_in=signed_in)) from None
    except InvalidKeyError:
        raise GitHostError("The signing key of Launchplane's GitHub App is not valid.") from None
    except ValidationError:
        raise GitHostError(f"GitHub's answer about {source.repository} was not readable.") from None
    except GitHubException:
        raise GitHostError("GitHub did not answer.") from None
    return None


def explain_refusal(error: RequestFailed, repository: str, *, signed_in: bool) -> str:
    status, headers = error.response.status_code, error.response.headers
    if headers.get("x-ratelimit-remaining") == "0":
        resets = datetime.fromtimestamp(int(headers.get("x-ratelimit-reset", 0)), UTC)
        return f"GitHub's hourly limit is used up until {eastern_time(resets, datetime.now(UTC))}."
    if status in (HTTPStatus.FORBIDDEN, HTTPStatus.UNPROCESSABLE_ENTITY) and signed_in:
        return f"Its GitHub App can't read {repository}. The App needs read access to Actions, Contents and Pull requests."
    if status == HTTPStatus.UNAUTHORIZED:
        return "GitHub did not accept the sign-in of Launchplane's GitHub App."
    if status == HTTPStatus.NOT_FOUND:
        missing = (
            "is not shared with Launchplane's GitHub App" if signed_in else "is private, and Launchplane has no GitHub App here"
        )
        return f"{repository} {missing}."
    return f"GitHub answered with error {status}."


def compare_with_live(client: GitHub[Any], source: Publisher, update: Update, commit: str, branch: str, live_run: int) -> Update:
    owner, name = source.repository.split("/")
    live = client.rest.actions.get_workflow_run(owner, name, live_run).parsed_data
    # noinspection PyTypeChecker
    added = client.rest.paginate(
        client.rest.repos.compare_commits,
        lambda response: response.parsed_data.commits,
        owner,
        name,
        f"{live.head_sha}...{commit}",
        per_page=100,
    )
    commits = {each.sha for each in added}
    if not commits:
        return replace(update, newer=False)
    merged: list[tuple[datetime, MergedChange]] = []
    # noinspection PyTypeChecker
    for change in client.rest.paginate(
        client.rest.pulls.list, None, owner, name, state="closed", base=branch, sort="updated", direction="desc", per_page=100
    ):
        if change.updated_at < live.created_at:
            break
        if change.merged_at and change.head.sha in commits and not change.head.ref.startswith(TRAIN_BRANCHES):
            merged.append((change.merged_at, MergedChange(change.title, change.body or "")))
    merged.sort(key=lambda entry: entry[0], reverse=True)
    return replace(update, changes=tuple(change for _, change in merged))


def public_reader(*, base_url: str | None = None) -> GitHub[Any]:
    return GitHub(
        base_url=base_url or os.getenv("LAUNCHPLANE_GIT_HOST"),
        timeout=20,
        follow_redirects=False,
        http_cache=False,
        auto_retry=False,
    )


@dataclass(frozen=True)
class PublicationTarget:
    repository_id: int
    head: str
    change: int
    attempt: int

    def matches(self, run: WorkflowRun) -> bool:
        if (
            run.repository.id != self.repository_id
            or not run.head_repository
            or run.head_repository.id != self.repository_id
            or run.head_sha != self.head
            or run.run_attempt != self.attempt
            or run.status != "completed"
            or run.conclusion != "success"
        ):
            return False
        return run.event == "pull_request" and matches_preview(run, self.change, self.repository_id)


@dataclass(frozen=True)
class Publication:
    run: int
    attempt: int
    build: str
    commit: str | None = None


@dataclass(frozen=True)
class PreviewChange:
    number: int
    head: str
    same_repository: bool


@dataclass(frozen=True)
class PreviewChanges:
    opened: list[PreviewChange]
    closed: set[int]
    unconfirmed: set[int]


type PreviewSigns = frozenset[tuple[int, str]]


# What an event would tell: which changes are open at which commit, and which of their builds finished lately. Builds
# overlap, so the newest one alone would hide an older one that finished after it.
def preview_signs(source: Publisher) -> PreviewSigns:
    owner, name = source.repository.split("/")
    with explain_failed_reads(), reader(source.repository, events=True) as client:
        changes = client.rest.pulls.list(owner, name, state="open", per_page=100).parsed_data
        runs = client.rest.actions.list_workflow_runs(
            owner, name, source.workflow.rsplit("/", 1)[-1], event="pull_request", status="success", per_page=100
        ).parsed_data.workflow_runs
    return frozenset([(change.number, change.head.sha) for change in changes] + [(run.id, str(run.run_attempt)) for run in runs])


class EventSource:
    def __init__(self, client: GitHub[Any], source: Publisher, repository_id: int) -> None:
        self.client = client
        self.source = source
        self.repository_id = repository_id
        self.owner, self.name = source.repository.split("/")
        repository = client.rest.repos.get(self.owner, self.name).parsed_data
        if repository.id != repository_id or repository.full_name != source.repository:
            raise GitHostError("The repository identity changed. Nothing was admitted.")

    def previews(self, registered: set[int]) -> PreviewChanges:
        opened: list[PreviewChange] = []
        # noinspection PyTypeChecker
        for change in self.client.rest.paginate(
            self.client.rest.pulls.list, None, self.owner, self.name, state="open", per_page=100
        ):
            if change.base.repo.id != self.repository_id or change.state != "open":
                raise GitHostError("The git host did not confirm the open changes.")
            opened.append(
                PreviewChange(change.number, change.head.sha, bool(change.head.repo and change.head.repo.id == self.repository_id))
            )
        closed: set[int] = set()
        unconfirmed: set[int] = set()
        for number in registered - {change.number for change in opened}:
            try:
                change = self.client.rest.pulls.get(self.owner, self.name, number).parsed_data
            except GitHubException, ValidationError:
                unconfirmed.add(number)
                continue
            if change.base.repo.id == self.repository_id and change.number == number and change.state == "closed":
                closed.add(number)
            else:
                unconfirmed.add(number)
        return PreviewChanges(opened, closed, unconfirmed)

    def publication(self, head: str, change: int) -> Publication | None:
        # noinspection PyTypeChecker
        runs = self.client.rest.paginate(
            self.client.rest.actions.list_workflow_runs,
            lambda response: response.parsed_data.workflow_runs,
            self.owner,
            self.name,
            self.source.workflow.rsplit("/", 1)[-1],
            head_sha=head,
            event="pull_request",
            status="success",
            per_page=100,
        )
        for run in sorted(runs, key=lambda row: (row.id, row.run_attempt or 0), reverse=True):
            if not isinstance(run.run_attempt, int) or run.run_attempt < 1:
                continue
            expected = PublicationTarget(self.repository_id, head, change, run.run_attempt)
            if not expected.matches(run):
                continue
            try:
                manifest = verified_manifest(self.client, self.source, run.id, expected=expected)
            except NotABuild:
                continue
            return Publication(run.id, run.run_attempt, f"{self.source.image}@{manifest.digest}", manifest.source_commit)
        return None


class RepositoryIdentity(BaseModel):
    repository: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    repository_id: int = Field(gt=0)


class MergeRefused(GitHostError):
    pass


class NoMergeKey(MergeRefused):
    def __init__(self) -> None:
        super().__init__("Launchplane has no merge key here, so it can't merge.")


class ChangedCandidate(MergeRefused):
    pass


class MovedBase(ChangedCandidate):
    pass


class ChangedTarget(ChangedCandidate):
    def __init__(self) -> None:
        super().__init__("Changed target. The change must target the current default branch.")


class MergeReadiness(StrEnum):
    READY = "ready"
    CONFLICT = "conflict"
    BEHIND = "behind"
    REQUIREMENTS = "requirements"
    CHECKS = "checks"
    UNKNOWN = "unknown"


MERGE_READINESS: Final = {
    "clean": MergeReadiness.READY,
    "dirty": MergeReadiness.CONFLICT,
    "behind": MergeReadiness.BEHIND,
    "blocked": MergeReadiness.REQUIREMENTS,
    "unstable": MergeReadiness.CHECKS,
}
UPDATES_FOLLOWED: Final = 30
STRICT_PROTECTION: Final = "A protected default branch with strict up-to-date rules is required."


@dataclass(frozen=True)
class Change:
    number: int
    title: str
    target: str
    base: str
    head: str
    state: str
    readiness: MergeReadiness
    candidate: str
    merged: bool
    default_branch: str
    branch: str = ""
    body: str = ""
    author: str = ""


@dataclass(frozen=True)
class Commit:
    revision: str
    tree: str
    parents: tuple[str, ...]


@dataclass(frozen=True)
class CheckedChange:
    commit: Commit
    publication: Publication


@dataclass(frozen=True)
class OpenChange:
    number: int
    title: str
    body: str
    head: str
    author: str = ""


def merge_client(repository: str, access: Access) -> GitHub[Any]:
    if os.environ.get("PLATFORM_INSTANCE") == "prod":
        if not (MERGE_CREDENTIAL / "private-key.pem").exists():
            raise NoMergeKey
        return app_client(repository, access)
    try:
        token = (MERGE_CREDENTIAL / "installation-token").read_text().strip()
    except OSError:
        token = ""
    if not token:
        raise NoMergeKey
    return GitHub(token, timeout=10, http_cache=False, auto_retry=False)


@contextmanager
def explain_failed_reads() -> Generator[None]:
    try:
        yield
    except (GitHubException, InvalidKeyError, AttributeError, KeyError, TypeError, ValueError) as error:
        raise failed_host_read(error, "Could not verify the change with the git host.") from None


def repository_id(client: GitHub[Any], repository: str) -> int:
    found = client.request("GET", f"/repos/{repository}").json()  # pyright: ignore[reportUnknownMemberType]
    if found["full_name"].casefold() != repository.casefold():
        raise MergeRefused(f"{repository} is now {found['full_name']}. Correct the publisher in the product's description.")
    return int(found["id"])


def repository_numbers(names: Iterable[str]) -> dict[str, int]:
    numbers: dict[str, int] = {}
    with explain_failed_reads(), app_client(None, "identity") as client:
        for name in sorted(set(names)):
            try:
                numbers[name] = int(client.request("GET", f"/repos/{name}").json()["id"])  # pyright: ignore[reportUnknownMemberType]
            except GitHubException as error:
                if refusal_status(error) != HTTPStatus.NOT_FOUND:
                    raise
                raise MergeRefused(f"GitHub can't find {name}. Correct the product that names it as its publisher.") from None
    return numbers


@contextmanager
def review_host(repository: str, known_id: int | None = None) -> Generator[MergeHost]:
    with explain_failed_reads(), reader(repository, events=True) as client:
        if known_id is None:
            known_id = repository_id(client, repository)
        yield MergeHost(client, RepositoryIdentity(repository=repository, repository_id=known_id))


class Standing(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"
    MISSING = "missing"


def change_standing(source: Publisher, number: int) -> Standing:
    with review_host(source.repository) as host:
        return host.standing(number)


def refusal_of(error: GitHubException) -> RequestFailed | None:
    refusal = error if isinstance(error, RequestFailed) else getattr(error, "exc", None)
    return refusal if isinstance(refusal, RequestFailed) else None


def refusal_status(error: GitHubException) -> int | None:
    refusal = refusal_of(error)
    return refusal.response.status_code if refusal else None


# GitHub's answer when an App asks for a token with a right it was not given.
def refused_token(error: GitHubException) -> bool:
    refusal = refusal_of(error)
    return bool(
        refusal
        and refusal.request.url.path.endswith("/access_tokens")
        and refusal.response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    )


@contextmanager
def merge_host(repository: str, access: Access = "merge") -> Generator[MergeHost]:
    with explain_failed_reads(), merge_client(repository, access) as client:
        try:
            identity = RepositoryIdentity(repository=repository, repository_id=repository_id(client, repository))
        except GitHubException as error:
            if refusal_status(error) not in (401, 403, 404, 422):
                raise
            raise MergeRefused(f"Launchplane's merge App can't reach {repository}. Check that it is installed there.") from None
        host = MergeHost(client, identity)
        host.require_own_repository()
        yield host


type File = tuple[str, str]
type Edit = tuple[File | None, File | None]


def same_text_edits(old: list[bytes], reviewed: list[bytes], new: list[bytes], current: list[bytes]) -> bool:
    if any(b"\0" in line for lines in (old, reviewed, new, current) for line in lines):
        return False
    original = [op for op in SequenceMatcher(None, old, reviewed).get_opcodes() if op[0] != "equal"]
    updated = [op for op in SequenceMatcher(None, new, current).get_opcodes() if op[0] != "equal"]
    if len(original) != len(updated):
        return False
    shared = SequenceMatcher(None, old, new).get_matching_blocks()
    for (_, start, end, left, right), (_, offset, stop, first, last) in zip(original, updated, strict=True):
        if old[start:end] != new[offset:stop] or reviewed[left:right] != current[first:last]:
            return False
        if not any(
            block.size and block.a <= start and end <= block.a + block.size and start - block.a == offset - block.b
            for block in shared
        ):
            return False
    return True


def workflow_run(check: dict[str, Any]) -> dict[str, Any]:
    suite: dict[str, Any] = check.get("checkSuite") or {}
    return suite.get("workflowRun") or {}


# GitHub keeps listing a run that a newer one replaced, such as one cancelled when the description was edited.
def newest_runs(reported: list[dict[str, Any]]) -> list[dict[str, Any]]:
    newest: dict[tuple[int, str], int] = {}
    for run in filter(None, map(workflow_run, reported)):
        source = run["workflow"]["databaseId"], run["event"]
        newest[source] = max(newest.get(source, 0), run["runNumber"])
    return [
        check
        for check in reported
        if not (run := workflow_run(check)) or run["runNumber"] == newest[run["workflow"]["databaseId"], run["event"]]
    ]


# GitHub ends every run in time. A commit status can stay pending for good, so it does not count.
def is_running(check: dict[str, Any]) -> bool:
    return "conclusion" in check and check["conclusion"] is None


def is_failing_or_pending(check: dict[str, Any]) -> bool:
    return (check.get("conclusion") or check.get("state")) not in ("SUCCESS", "SKIPPED", "NEUTRAL")


# GitHub counts a skipped required check as passed. Here it has to have run.
def has_passed(reported: list[dict[str, Any]], name: str, app: int | None) -> bool:
    results: set[str | None] = set()
    for check in reported:
        suite: dict[str, Any] = check.get("checkSuite") or {}
        source: dict[str, Any] = suite.get("app") or {}
        if check["name"] == name and app in (None, -1, source.get("databaseId")):
            results.add(check.get("conclusion") or check.get("state"))
    return results == {"SUCCESS"}


class MergeHost:
    def __init__(self, client: GitHub[Any], identity: RepositoryIdentity) -> None:
        self.client = client
        self.identity = identity
        self.path = f"/repos/{identity.repository}"
        self.target = ""
        self.repository_node = ""

    def require_own_repository(self) -> None:
        scope = self.read("/installation/repositories", per_page=2)
        repository = self.read(self.path)
        identity = (self.identity.repository_id, self.identity.repository.casefold())
        allowed = [(item["id"], item["full_name"].casefold()) for item in scope["repositories"]]
        if scope["total_count"] != 1 or allowed != [identity] or (repository["id"], repository["full_name"].casefold()) != identity:
            raise MergeRefused("The merge credential must reach this product's repository alone.")
        # The REST answer leaves this setting out for a read-only token.
        owner, name = self.identity.repository.split("/", 1)
        settings = self.client.graphql(
            "query ($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { mergeCommitAllowed } }",
            {"owner": owner, "name": name},
        )["repository"]
        if repository["fork"] or settings["mergeCommitAllowed"] is not True:
            raise MergeRefused("The repository must allow merge commits and not be a fork.")
        self.target = str(repository["default_branch"])
        self.repository_node = repository["node_id"]

    def read(self, path: str, **params: str | int) -> dict[str, Any]:
        return self.client.request("GET", path, params=params).json()  # pyright: ignore[reportUnknownMemberType]

    def read_list(self, path: str, **params: str | int) -> list[dict[str, Any]]:
        response = self.client.request("GET", path, params=params)  # pyright: ignore[reportUnknownMemberType]
        body = response.json()
        if not isinstance(body, list) or 'rel="next"' in response.headers.get("link", ""):
            raise GitHostError("The git host returned incomplete merge evidence.")
        return cast(list[dict[str, Any]], body)

    def open_changes(self) -> list[OpenChange]:
        changes = self.read_list(f"{self.path}/pulls", state="open", per_page=100)
        return [
            OpenChange(
                row["number"], row["title"], row["body"] or "", row["head"]["sha"], row["user"]["login"] if row["user"] else ""
            )
            for row in changes
        ]

    # Nothing unless GitHub made and signed every commit for this author, so an amended copy doesn't count.
    def signed_messages(self, number: int, author: str) -> list[str]:
        commits = self.read_list(f"{self.path}/pulls/{number}/commits", per_page=100)
        signed = [
            [(row[who] or {"login": ""})["login"] for who in ("author", "committer")] == [author, "web-flow"]
            and row["commit"]["verification"]["verified"] is True
            for row in commits
        ]
        return [row["commit"]["message"] for row in commits] if all(signed) else []

    def rules(self, base: str) -> None:
        target = quote(self.target, safe="")
        branch_path = f"{self.path}/branches/{target}"
        branch = self.read(branch_path)
        if branch["commit"]["sha"] != base:
            raise MovedBase("The default branch moved. Read the current change before merging.")
        if branch["protected"] is not True:
            raise MergeRefused(STRICT_PROTECTION)
        classic = branch["protection"]["enabled"]
        if classic is True:
            self.classic_rules(branch_path)
            return
        if classic is not False:
            raise GitHostError("Could not verify the default branch protection.")
        self.ruleset_rules(target)

    def classic_rules(self, branch_path: str) -> None:
        protection = self.read(f"{branch_path}/protection")
        checks = protection.get("required_status_checks")
        reviews = protection.get("required_pull_request_reviews")
        if not checks or checks.get("strict") is not True or not checks.get("contexts") or not reviews:
            raise MergeRefused(STRICT_PROTECTION)
        admins: dict[str, Any] = protection.get("enforce_admins") or {}
        bypass = reviews.get("bypass_pull_request_allowances", {})
        if admins.get("enabled") is not True or any(bypass.get(actor, []) != [] for actor in ("users", "teams", "apps")):
            raise MergeRefused(
                "The default branch needs protection that includes administrators and lets nobody skip pull requests."
            )

    def ruleset_rules(self, target: str) -> None:
        rules = self.read_list(f"{self.path}/rules/branches/{target}", per_page=100)
        types = {rule["type"] for rule in rules}
        if "pull_request" not in types or not any(
            rule["type"] == "required_status_checks"
            and rule["parameters"]["strict_required_status_checks_policy"] is True
            and rule["parameters"]["required_status_checks"]
            for rule in rules
        ):
            raise MergeRefused(STRICT_PROTECTION)
        entries = self.read_list(f"{self.path}/rulesets", includes_parents="true", per_page=100)
        active = {entry["id"] for entry in entries if entry["enforcement"] == "active"}
        if not {rule["ruleset_id"] for rule in rules} <= active:
            raise GitHostError("Could not verify all effective repository rules.")
        for number in active:
            detail = self.read(f"{self.path}/rulesets/{number}", includes_parents="true")
            if detail.get("bypass_actors") != []:
                raise MergeRefused("The branch rules need a verified empty list of bypass actors.")

    def waiting_for_review(self, change: Change) -> bool:
        owner, name = self.identity.repository.split("/", 1)
        value = self.client.graphql(
            """query ($owner: String!, $name: String!, $number: Int!) {
                repository(owner: $owner, name: $name) {
                    pullRequest(number: $number) {
                        headRefOid
                        reviewDecision
                        reviewRequests { totalCount }
                        latestOpinionatedReviews(first: 100) { nodes { state author { login } } }
                        timelineItems(last: 100, itemTypes: [REVIEW_REQUESTED_EVENT, REVIEW_REQUEST_REMOVED_EVENT]) {
                            nodes {
                                __typename
                                ... on ReviewRequestedEvent { requestedReviewer { ... on User { login } } }
                                ... on ReviewRequestRemovedEvent { requestedReviewer { ... on User { login } } }
                            }
                        }
                    }
                }
            }""",
            {"owner": owner, "name": name, "number": change.number},
        )["repository"]["pullRequest"]
        if value["headRefOid"] != change.head:
            raise GitHostError("The change moved while its review was read. Check it again.")
        if value["reviewDecision"] in ("REVIEW_REQUIRED", "CHANGES_REQUESTED") or value["reviewRequests"]["totalCount"]:
            return True
        # GitHub gives no decision when only a code owner has to approve, and a push can dismiss that approval without asking again.
        asked: dict[str, bool] = {}
        for event in value["timelineItems"]["nodes"]:
            reviewer: dict[str, str] = event["requestedReviewer"] or {}
            if person := reviewer.get("login"):
                asked[person] = event["__typename"] == "ReviewRequestedEvent"
        opinions = value["latestOpinionatedReviews"]["nodes"]
        approved = {review["author"]["login"] for review in opinions if review["author"] and review["state"] == "APPROVED"}
        return any(wanted and person not in approved for person, wanted in asked.items())

    def _pull_request(self, number: int) -> dict[str, Any]:
        value = self.read(f"{self.path}/pulls/{number}")
        if (value["number"], value["base"]["repo"]["id"]) != (number, self.identity.repository_id):
            raise GitHostError("The git host returned a different change.")
        return value

    def standing(self, number: int) -> Standing:
        try:
            value = self._pull_request(number)
        except GitHubException as error:
            if refusal_status(error) != HTTPStatus.NOT_FOUND:
                raise
            return Standing.MISSING
        return Standing.MERGED if value["merged"] else Standing(value["state"])

    def review_body(self, number: int, head: str) -> str:
        value = self._pull_request(number)
        if value["head"]["sha"] != head:
            raise GitHostError("The change no longer matches this preview.")
        return value["body"] or ""

    def change(self, number: int, *, target: str = "") -> Change:
        value = self._pull_request(number)
        base, head = value["base"], value["head"]
        if target and (base["ref"] != target or base["repo"]["default_branch"] != target):
            raise ChangedTarget
        if not isinstance(value["merged"], bool) or value["state"] not in ("open", "closed"):
            raise GitHostError("The git host did not confirm the change's merge status.")
        state = "draft" if value["draft"] else value["state"]
        if head["repo"] is None or head["repo"]["id"] != self.identity.repository_id:
            state = "foreign"
        return Change(
            number,
            value["title"],
            base["ref"],
            base["sha"],
            head["sha"],
            state,
            MERGE_READINESS.get(value["mergeable_state"], MergeReadiness.UNKNOWN),
            value["merge_commit_sha"] or "",
            value["merged"],
            base["repo"]["default_branch"],
            head.get("ref", "") if state != "foreign" else "",
            value["body"] or "",
            value["user"]["login"] if value["user"] else "",
        )

    def delete_branch(self, change: Change, landed_head: str) -> None:
        if not change.merged or not change.branch or change.branch == change.default_branch or change.head != landed_head:
            return
        try:
            if not self.repository_node:
                self.require_own_repository()
            if change.branch != self.target:
                self.delete_tip(change.branch, landed_head)
        except GitHubException, AttributeError, KeyError, TypeError, ValueError:
            raise GitHostError("Could not confirm removal of the merged branch.") from None

    def delete_tip(self, branch: str, landed_head: str) -> None:
        update = {"name": f"refs/heads/{branch}", "beforeOid": landed_head, "afterOid": "0" * 40}
        try:
            self.client.graphql(
                "mutation ($input: UpdateRefsInput!) { updateRefs(input: $input) { clientMutationId } }",
                {"input": {"repositoryId": self.repository_node, "refUpdates": [update]}},
            )
        except GitHubException:
            if self.branch_tip(branch) == landed_head:
                raise GitHostError("The git host kept the merged branch.") from None

    def branch_tip(self, branch: str) -> str:
        try:
            return str(self.read(f"{self.path}/git/ref/heads/{quote(branch, safe='')}")["object"]["sha"])
        except RequestFailed as error:
            if error.response.status_code == 404:
                return ""
            raise

    def commit(self, revision: str) -> Commit:
        value = self.read(f"{self.path}/git/commits/{revision}")
        if value["sha"] != revision:
            raise GitHostError("The git host returned a different revision.")
        return Commit(revision, value["tree"]["sha"], tuple(parent["sha"] for parent in value["parents"]))

    def preview(self, source: Publisher, change: Change) -> Publication | None:
        return EventSource(self.client, source, self.identity.repository_id).publication(change.head, change.number)

    def reported_checks(self, change: Change) -> list[dict[str, Any]]:
        owner, name = self.identity.repository.split("/", 1)
        pages = self.client.graphql.paginate(
            """query ($owner: String!, $name: String!, $head: GitObjectID!, $cursor: String) {
                repository(owner: $owner, name: $name) {
                    object(oid: $head) { ... on Commit { statusCheckRollup { contexts(first: 100, after: $cursor) {
                        pageInfo { hasNextPage endCursor }
                        nodes {
                            ... on CheckRun { name conclusion checkSuite {
                                app { databaseId } workflowRun { runNumber event workflow { databaseId } }
                            } }
                            ... on StatusContext { name: context state }
                        }
                    } } } }
                }
            }""",
            {"owner": owner, "name": name, "head": change.head},
        )
        try:
            checks = [page["repository"]["object"]["statusCheckRollup"] for page in pages]
        except GraphQLMissingPageInfo:
            return []  # Nothing has reported on this head yet.
        return newest_runs([check for page in checks for check in page["contexts"]["nodes"]])

    def checks_running(self, change: Change) -> bool:
        return any(is_running(check) for check in self.reported_checks(change))

    def checks_passed(self, change: Change) -> bool:
        reported = self.reported_checks(change)
        if not reported or any(is_failing_or_pending(check) for check in reported):
            return False
        return all(has_passed(reported, name, app) for name, app in self.required_checks(change.target))

    # The summary of all checks leaves out a required check that never reported.
    def required_checks(self, target: str) -> set[tuple[str, int | None]]:
        branch = quote(target, safe="")
        classic = self.read(f"{self.path}/branches/{branch}")["protection"]["required_status_checks"]["checks"]
        rules = self.read_list(f"{self.path}/rules/branches/{branch}", per_page=100)
        required = [rule["parameters"]["required_status_checks"] for rule in rules if rule["type"] == "required_status_checks"]
        return {(check["context"], check["app_id"]) for check in classic} | {
            (check["context"], check.get("integration_id")) for checks in required for check in checks
        }

    def merge_base(self, change: Change) -> str:
        comparison = self.read(f"{self.path}/compare/{change.base}...{change.head}", per_page=1)
        base = comparison["merge_base_commit"]["sha"]
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base):
            raise GitHostError("The git host could not identify where this change started.")
        return base

    def files(self, revision: str) -> dict[str, File]:
        tree = self.commit(revision).tree
        result = self.read(f"{self.path}/git/trees/{tree}", recursive=1)
        if result["sha"] != tree or result["truncated"] is not False:
            raise GitHostError("The git host did not return the complete file tree.")
        files: dict[str, File] = {}
        for entry in result["tree"]:
            if entry["type"] == "tree":
                continue
            path, mode, sha = entry["path"], entry["mode"], entry["sha"]
            if not path or path in files or not mode or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise GitHostError("The git host did not identify every file in the change.")
            files[path] = (mode, sha)
        return files

    def contribution(self, base: str, head: str) -> dict[str, Edit]:
        before, after = self.files(base), self.files(head)
        return {
            name: (before.get(name), after.get(name)) for name in before.keys() | after.keys() if before.get(name) != after.get(name)
        }

    def lines(self, sha: str) -> list[bytes]:
        blob = self.read(f"{self.path}/git/blobs/{sha}")
        if blob["sha"] != sha or blob["encoding"] != "base64":
            raise GitHostError("The git host could not identify the file contents.")
        content = base64.b64decode("".join(blob["content"].split()), validate=True)
        if len(content) != blob["size"]:
            raise GitHostError("The git host returned incomplete file contents.")
        return content.splitlines(keepends=True)

    def same_edit(self, original: Edit, updated: Edit) -> bool:
        if original == updated:
            return True
        old, reviewed = original
        new, current = updated
        if old is None or reviewed is None or new is None or current is None:
            return False
        if (old[0], reviewed[0]) != (new[0], current[0]) or not old[0].startswith("100"):
            return False
        return same_text_edits(self.lines(old[1]), self.lines(reviewed[1]), self.lines(new[1]), self.lines(current[1]))

    def same_change(self, base: str, head: str, current_base: str, current_head: str, *, strict: bool = False) -> bool:
        if (base, head) == (current_base, current_head):
            return True
        try:
            original = self.contribution(base, head)
            updated = self.contribution(current_base, current_head)
            return original.keys() == updated.keys() and all(self.same_edit(edit, updated[name]) for name, edit in original.items())
        except (GitHostError, GitHubException, AttributeError, KeyError, TypeError, ValueError) as error:
            if strict:
                if isinstance(error, GitHostUnresponsiveError):
                    raise
                raise failed_host_read(error, "Could not compare the two versions of this change.") from None
            return False

    def is_on(self, branch: str, revision: str) -> bool:
        path = f"{self.path}/compare/{revision}...{quote(branch, safe='')}"
        return self.read(path, per_page=1)["status"] in ("ahead", "identical")

    def landed(self, change: Change) -> Commit | None:
        if not change.merged or change.target != change.default_branch or not change.candidate:
            return None
        try:
            landed = self.commit(change.candidate)
            return landed if self.is_on(change.target, landed.revision) else None
        except (GitHubException, AttributeError, KeyError, TypeError, ValueError) as error:
            raise failed_host_read(error, "Could not verify the merge with the git host.") from None

    def confirm_change(self, change: Change) -> Change:
        latest = self.change(change.number, target=change.target)
        self.check_change(change, latest)
        return latest

    @staticmethod
    def check_change(change: Change, latest: Change) -> None:
        if (latest.target, latest.default_branch) != (change.target, change.target):
            raise ChangedTarget
        if latest.head != change.head:
            raise ChangedCandidate("Changed head. Prepare the current candidate before merging.")
        if latest.base != change.base:
            raise MovedBase("The default branch moved. Prepare the current candidate before merging.")
        if latest.candidate != change.candidate:
            raise ChangedCandidate("The tested candidate changed. Prepare the current candidate before merging.")
        if latest.state != "open" or latest.merged:
            raise ChangedCandidate("The reviewed change is no longer open.")
        if latest.readiness != change.readiness:
            raise MergeRefused("The change's readiness changed. Read the current change before merging.")

    # GitHub merges the default branch into the change a moment later, and only if nobody has pushed to it.
    def update_branch(self, change: Change) -> None:
        try:
            self.client.request(  # pyright: ignore[reportUnknownMemberType]
                "PUT", f"{self.path}/pulls/{change.number}/update-branch", json={"expected_head_sha": change.head}
            )
        except RequestFailed as error:
            if error.response.status_code in (403, 404, 422):
                raise MergeRefused("The git host couldn't bring this change up to date with the default branch.") from None
            raise

    # Whether every commit since `reviewed` only merged the default branch in.
    def was_only_updated(self, reviewed: str, head: str, target: str) -> bool:
        for _ in range(UPDATES_FOLLOWED):
            if head == reviewed:
                return True
            parents = self.commit(head).parents
            if len(parents) != 2 or not self.is_on(target, parents[1]):
                return False
            head = parents[0]
        return False

    def submit_merge(self, change: Change) -> None:
        try:
            response = self.client.request(  # pyright: ignore[reportUnknownMemberType]
                "PUT", f"{self.path}/pulls/{change.number}/merge", json={"sha": change.head, "merge_method": "merge"}
            )
        except RequestFailed as error:
            if error.response.status_code == 409:
                raise ChangedCandidate("Changed head. Prepare the current candidate before merging.") from None
            if error.response.status_code in (403, 404, 405, 422):
                raise MergeRefused(
                    "The git host refused the merge. Check the change's requirements, "
                    "and that the branch rules let Launchplane's merge App through."
                ) from None
            raise
        if response.json()["merged"] is False:
            raise MergeRefused("The git host refused the merge. Read the current change and its requirements.")
