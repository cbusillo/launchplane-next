import io
import json
import re
import sys
import zipfile

from githubkit.exception import RequestFailed

from launchplane.git_host import reader


def observed_image(repository: str, number: int, commit: str, workflow: str) -> str:
    owner, name = repository.split("/")
    with reader(repository) as client:
        actions = client.rest.actions
        run = actions.get_workflow_run(owner, name, number).parsed_data
        assert (run.repository.full_name, run.head_repository.full_name, run.head_sha) == (repository, repository, commit)
        assert (run.id, run.path, run.conclusion) == (number, workflow, "success")
        artifact_name = f"artifact-manifest-{run.run_attempt}"
        found = actions.list_workflow_run_artifacts(owner, name, number, name=artifact_name).parsed_data.artifacts
        [artifact] = [row for row in found if row.name == artifact_name and not row.expired]
        archive = actions.download_artifact(owner, name, artifact.id, "zip").content
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        manifest = json.loads(zipped.read("artifact-manifest.json"))
    image = manifest["image"]
    assert manifest["source_commit"] == commit and image["repository"] == f"ghcr.io/{repository}"
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image["digest"])
    return f"{image['repository']}@{image['digest']}"


if __name__ == "__main__":
    repo, run_id, sha, path = sys.argv[1:]
    try:
        print(observed_image(repo, int(run_id), sha, path))  # noqa: T201
    except RequestFailed as error:
        raise SystemExit(f"Publisher returned HTTP {error.response.status_code} for {repo} run {run_id}.") from None
