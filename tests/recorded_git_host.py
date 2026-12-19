"""A git host that answers what GitHub answered for two publishing runs of TK's `Build` workflow.

The answers are in tests/answers/git_host, one folder per run: the run, its artifacts, and its manifest cut to what
Launchplane reads. The later run is kept as what differs from the first. The manifest is zipped as GitHub hands it out.
`python -m tests.recorded_git_host` serves them on the control container, so a bed test needs no key to GitHub and does
not fail when GitHub drops the artifact.
"""

import io
import json
import os
import re
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ANSWERS = Path(__file__).parent / "answers" / "git_host"
REPOSITORY = "cbusillo/odoo-tenant-tk"
WORKFLOW = ".github/workflows/build.yml"
IMAGE = "ghcr.io/cbusillo/odoo-tenant-tk"
RUN, LATER_RUN = 45278647986, 45291692474
PORT = int(os.environ.get("LAUNCHPLANE_RECORDED_GIT_HOST_PORT", "8702"))
ASKED = re.compile(
    rf"/repos/{REPOSITORY}/actions/(?:runs/(?P<run>\d+)"
    r"(?:(?P<artifacts>/artifacts)|/attempts/(?P<attempt>\d+)/jobs)?|artifacts/(?P<artifact>\d+)/zip)"
)
SIGNED = re.compile(r"/signed/(?P<artifact>\d+)")
SIGNATURE = "sig=a-signature-anyone-may-download-with"
# Builds made on the bed itself, by a run number GitHub never gave: `{"<run>": "<image>@<digest>"}`, read once at the start.


def recorded(run: int, name: str) -> Any:  # noqa: ANN401 whatever GitHub answered
    return json.loads((ANSWERS / str(run) / f"{name}.json").read_text())


def build_of(run: int) -> str:
    return f"{IMAGE}@{recorded(run, 'manifest')['image']['digest']}"


def zipped(manifest: object) -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("artifact-manifest.json", json.dumps(manifest))
    return archive.getvalue()


def run_answer(run: int) -> Any:  # noqa: ANN401 whatever GitHub answered
    first = recorded(RUN, "run")
    if run == RUN:
        return first
    differences = recorded(run, "run-differences")
    return first | differences | {"head_commit": first["head_commit"] | differences["head_commit"]}


# What the git host answers for each run, by run number. A test changes a copy to make a run GitHub never had.
def answers() -> dict[int, dict[str, Any]]:
    return {
        run: {"run": run_answer(run)} | {name: recorded(run, name) for name in ("artifacts", "manifest")} for run in (RUN, LATER_RUN)
    }


# A build made on the bed is answered as the later run is, under its own numbers, publishing that image.
def made_on_the_bed(run: int, build: str) -> dict[str, Any]:
    recorded_as = answers()[LATER_RUN]
    repository, digest = build.split("@")
    artifacts = [each | {"id": run} for each in recorded_as["artifacts"]["artifacts"]]
    return {
        "run": recorded_as["run"] | {"id": run},
        "artifacts": recorded_as["artifacts"] | {"artifacts": artifacts},
        "manifest": recorded_as["manifest"] | {"image": {"repository": repository, "digest": digest}},
    }


def bed_builds(path: Path) -> dict[int, dict[str, Any]]:
    builds: dict[str, str] = json.loads(path.read_text()) if path.exists() else {}
    return {int(run): made_on_the_bed(int(run), build) for run, build in builds.items()}


def publishing_job(run: dict[str, Any], digest: str) -> dict[str, Any]:
    return (
        {
            "id": run["id"],
            "node_id": "job",
            "run_id": run["id"],
            "run_attempt": run["run_attempt"],
            "head_branch": run["head_branch"],
            "head_sha": run["head_sha"],
            "name": "publish-production",
            "status": "completed",
            "conclusion": "success",
            "steps": [{"number": 1, "name": f"Production image {digest}", "status": "completed", "conclusion": "success"}],
            "labels": [],
        }
        | dict.fromkeys(("html_url", "runner_id", "runner_name", "runner_group_id", "runner_group_name", "workflow_name"))
        | dict.fromkeys(("created_at", "started_at", "completed_at"), run["run_started_at"])
        | dict.fromkeys(("run_url", "url", "check_run_url"), run["url"])
    )


def serve(runs: dict[int, dict[str, Any]], port: int) -> ThreadingHTTPServer:
    manifests = {each["id"]: found["manifest"] for found in runs.values() for each in found["artifacts"]["artifacts"]}

    class Recorded(BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            asked, signed = ASKED.fullmatch(path), SIGNED.fullmatch(path)
            if signed is not None and query == SIGNATURE and int(signed["artifact"]) in manifests:
                self.answer("application/zip", zipped(manifests[int(signed["artifact"])]))
            elif signed is not None:
                self.send_error(HTTPStatus.FORBIDDEN)
            elif asked is not None and asked["artifact"]:
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", f"/signed/{asked['artifact']}?{SIGNATURE}")
                self.end_headers()
            elif asked is not None and asked["run"] and int(asked["run"]) in runs:
                found = runs[int(asked["run"])]
                if asked["attempt"]:
                    run = found["run"]
                    if int(asked["attempt"]) != run["run_attempt"]:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    job = publishing_job(run, found["manifest"]["image"]["digest"])
                    reply = {"total_count": 1, "jobs": [job]}
                else:
                    reply = found["artifacts" if asked["artifacts"] else "run"]
                self.answer("application/json", json.dumps(reply).encode())
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def answer(self, kind: str, body: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer(("127.0.0.1", port), Recorded)


if __name__ == "__main__":
    serve(answers(), PORT).serve_forever()
