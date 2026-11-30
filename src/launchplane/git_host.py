import io
import os
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from githubkit import AppInstallationAuthStrategy, GitHub, TokenAuthStrategy, UnauthAuthStrategy
from githubkit.exception import GitHubException, RequestFailed
from jwt.exceptions import InvalidKeyError
from pydantic import AliasPath, BaseModel, Field, ValidationError

from launchplane.product import Product
from launchplane.steps import Stop
from launchplane.workflow import Publisher

TOKEN_VARIABLE = "LAUNCHPLANE_GIT_HOST_TOKEN"  # noqa: S105 the name of the variable, not a token


class GitHostError(Exception):
    pass


# The git host answered, and what was asked for is not a build of the product.
class NotABuild(GitHostError):
    pass


class Manifest(BaseModel):
    source_commit: str
    repository: str = Field(validation_alias=AliasPath("image", "repository"))
    digest: str = Field(validation_alias=AliasPath("image", "digest"), pattern=r"^sha256:[0-9a-f]{64}$")


def from_environment() -> GitHub[Any]:
    key = TokenAuthStrategy(token) if (token := os.environ.get(TOKEN_VARIABLE)) else UnauthAuthStrategy()
    return GitHub(key, base_url=os.environ.get("LAUNCHPLANE_GIT_HOST"), timeout=20)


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


# What a move runs. A product that says where its builds come from runs only the image one run there published.
@dataclass(frozen=True)
class Builds:
    read_product: Callable[[str], Product] = lambda _product: Product()
    git_host: GitHub[Any] = field(default_factory=from_environment)

    def asked(self, product: str, build: str | None, run: int | None) -> str:
        named = self.read_product(product).named_build(product, build, run)
        if isinstance(named, Stop):
            raise NotABuild(named.reason)
        if isinstance(named, str):
            return named
        source, number = named
        return self.published(source.repository, source.workflow, source.image, number)

    # A run can pass and publish nothing. One that published has a manifest for its attempt, which names the image by digest.
    def published(self, repository: str, workflow: str, image: str, run: int) -> str:
        actions, (owner, name) = self.git_host.rest.actions, repository.split("/")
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
        return Builds(git_host=client).published(source.repository, source.workflow, source.image, run)
