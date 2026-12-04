import io
import os
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from githubkit import AppInstallationAuthStrategy, GitHub
from githubkit.exception import GitHubException, RequestFailed
from jwt.exceptions import InvalidKeyError
from pydantic import AliasPath, BaseModel, Field, ValidationError

from launchplane.workflow import Publisher


class GitHostError(Exception):
    pass


# The git host answered, and what was asked for is not a build of the product.
class NotABuild(GitHostError):
    pass


class Manifest(BaseModel):
    source_commit: str
    repository: str = Field(validation_alias=AliasPath("image", "repository"))
    digest: str = Field(validation_alias=AliasPath("image", "digest"), pattern=r"^sha256:[0-9a-f]{64}$")


def reader(repository: str) -> GitHub[AppInstallationAuthStrategy]:
    folder = Path(os.environ.get("LAUNCHPLANE_READER_DIRECTORY", "/run/launchplane/reader"))
    try:
        auth = AppInstallationAuthStrategy(
            app_id=int((folder / "app-id").read_text()),
            private_key=(folder / "private-key.pem").read_text(),
            installation_id=int((folder / "installation-id").read_text()),
            repositories=[repository.split("/")[1]],
            permissions={"actions": "read"},
        )
    except OSError, ValueError:
        raise GitHostError("Could not read the reader App identity. Check its mounted ID files and signing key.") from None
    return GitHub(auth, base_url=os.getenv("LAUNCHPLANE_GIT_HOST"), timeout=20, http_cache=False, auto_retry=False)


# A run can pass and publish nothing. One that published has a manifest for its attempt, which names the image by digest.
def verify_run(client: GitHub[Any], source: Publisher, run: int) -> str:
    repository, workflow, image = source.repository, source.workflow, source.image
    actions, (owner, name) = client.rest.actions, repository.split("/")
    try:
        found = actions.get_workflow_run(owner, name, run).parsed_data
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
    return f"{image}@{manifest.digest}"


def published_build(source: Publisher, run: int) -> str:
    with reader(source.repository) as client:
        return verify_run(client, source, run)


@dataclass(frozen=True)
class ProductionBuild:
    run: int
    attempt: int
    image: str


def production_digest(client: GitHub[Any], repository: str, commit: str, run: int, attempt: int) -> str | None:
    owner, name = repository.split("/")
    jobs = client.rest.actions.list_jobs_for_workflow_run_attempt(owner, name, run, attempt, per_page=100).parsed_data
    if jobs.total_count != len(jobs.jobs):
        raise NotABuild(f"Cannot read every job from run {run}, attempt {attempt}.")
    publishers = [job for job in jobs.jobs if job.name == "publish-production"]
    if not publishers:
        return None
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
    if not isinstance(steps, list):
        return None
    markers = [step for step in steps if step.name.startswith("Production image ")]
    if not markers:
        return None
    marker = markers[0]
    digest = re.fullmatch(r"Production image (sha256:[0-9a-f]{64})", marker.name)
    if len(markers) != 1 or marker.status != "completed" or marker.conclusion != "success" or digest is None:
        raise NotABuild(f"Run {run}, attempt {attempt} does not report one production image digest.")
    return digest[1]


def main_build(client: GitHub[Any], source: Publisher, commit: str) -> ProductionBuild | None:
    owner, name = source.repository.split("/")
    actions = client.rest.actions
    runs = actions.list_workflow_runs(
        owner, name, source.workflow.rsplit("/", 1)[-1], branch="main", event="push", head_sha=commit, per_page=1
    ).parsed_data.workflow_runs
    if not runs:
        return None
    run = runs[0]
    if (
        (run.event, run.head_branch, run.head_sha, run.path, run.repository.full_name)
        != ("push", "main", commit, source.workflow, source.repository)
        or not run.head_repository
        or run.head_repository.full_name != source.repository
    ):
        raise NotABuild(f"Run {run.id} is not a push build of the selected main commit.")
    if run.status != "completed" or run.conclusion != "success":
        return None
    attempt = run.run_attempt
    if not isinstance(attempt, int) or attempt < 1:
        raise NotABuild(f"Run {run.id} does not identify its publishing attempt.")
    digest = production_digest(client, source.repository, commit, run.id, attempt)
    return ProductionBuild(run.id, attempt, f"{source.image}@{digest}") if digest else None


def print_production_build() -> None:
    repository, image, commit = sys.argv[1:]
    try:
        with GitHub(
            base_url=os.getenv("LAUNCHPLANE_GIT_HOST"), timeout=20, follow_redirects=False, http_cache=False, auto_retry=False
        ) as client:
            build = main_build(client, Publisher(repository, ".github/workflows/ci.yml", image), commit)
    except (GitHubException, GitHostError) as error:
        raise SystemExit(f"Could not verify the production build of {commit}: {error}") from None
    if build is not None:
        sys.stdout.write(f"{build.run} {build.attempt} {build.image}\n")


if __name__ == "__main__":
    print_production_build()
