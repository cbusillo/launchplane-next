import io
import os
import sys
import zipfile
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
def verify_run(client: GitHub[Any], source: Publisher, run: int, *, main: str | None = None) -> str:
    repository, workflow, image = source.repository, source.workflow, source.image
    actions, (owner, name) = client.rest.actions, repository.split("/")
    try:
        found = actions.get_workflow_run(owner, name, run).parsed_data
        if main is not None and (found.event, found.head_branch, found.head_sha) != ("push", "main", main):
            raise NotABuild(f"Run {run} is not a push build of the current main tip.")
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


def main_build(source: Publisher, commit: str) -> tuple[int, str] | None:
    owner, name = source.repository.split("/")
    with reader(source.repository) as client:
        runs = client.rest.actions.list_workflow_runs(
            owner, name, source.workflow.rsplit("/", 1)[-1], branch="main", event="push", head_sha=commit, per_page=1
        ).parsed_data.workflow_runs
        if not runs or runs[0].conclusion != "success":
            return None
        run = runs[0].id
        return run, verify_run(client, source, run, main=commit)


def print_production_build() -> None:
    repository, image, commit = sys.argv[1:]
    try:
        build = main_build(Publisher(repository, ".github/workflows/ci.yml", image), commit)
    except (GitHubException, GitHostError, InvalidKeyError) as error:
        raise SystemExit(f"Could not verify the production build of {commit}: {error}") from None
    if build is not None:
        run, image = build
        sys.stdout.write(f"{run} {image}\n")


if __name__ == "__main__":
    print_production_build()
