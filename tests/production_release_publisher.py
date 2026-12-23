import json
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tests.recorded_git_host import RUN, publishing_job, run_answer

FIXTURE = Path("/opt/step43")
REPOSITORY = "fixture/launchplane"
API = f"/repos/{REPOSITORY}/actions"
SOURCE = "https://publisher.example.invalid"
TEMPLATE = run_answer(RUN)


def run_for(candidate: dict[str, Any]) -> dict[str, Any]:
    owner = {"id": 1, "node_id": "fixture-owner", "login": "fixture", "type": "User", "site_admin": False, "gravatar_id": ""}
    owner.update(dict.fromkeys((name for name in TEMPLATE["repository"]["owner"] if name.endswith("url")), SOURCE))
    repository = {
        "id": 1,
        "node_id": "fixture-repo",
        "name": "launchplane",
        "full_name": REPOSITORY,
        "owner": owner,
        "private": False,
        "fork": False,
        "description": None,
    }
    repository.update(dict.fromkeys((name for name in TEMPLATE["repository"] if name.endswith("url")), SOURCE))
    return {
        **dict.fromkeys((name for name in TEMPLATE if name.endswith("url")), SOURCE),
        "id": candidate["run"],
        "run_number": candidate["run"],
        "run_attempt": candidate["attempt"],
        "node_id": "fixture-run",
        "workflow_id": 1,
        "path": ".github/workflows/ci.yml",
        "head_branch": "main",
        "head_sha": candidate["revision"],
        "event": candidate["event"],
        "created_at": TEMPLATE["created_at"],
        "updated_at": TEMPLATE["updated_at"],
        "run_started_at": TEMPLATE["run_started_at"],
        "repository": repository,
        "head_repository": repository,
        "head_commit": None,
        "pull_requests": [],
        "display_title": "Fixture release",
        "status": "completed",
        "conclusion": "success",
    }


class Publisher(BaseHTTPRequestHandler):
    def answer(self, value: object) -> None:
        content = json.dumps(value).encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        if "Authorization" in self.headers:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        uri = urlsplit(self.path)
        current = FIXTURE / "current.json"
        if not current.exists():
            self.answer({"total_count": 0, "workflow_runs": []})
            return
        candidate: dict[str, Any] = json.loads(current.read_text())
        run = run_for(candidate)
        if uri.path == f"{API}/workflows/ci.yml/runs":
            query = parse_qs(uri.query)
            if query.get("branch") != ["main"] or query.get("event") != ["push"]:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            self.answer({"total_count": 1, "workflow_runs": [run]})
            return
        if uri.path == f"{API}/runs/{run['id']}/attempts/{run['run_attempt']}/jobs":
            digest = candidate["image"].split("@")[1]
            self.answer({"total_count": 1, "jobs": [publishing_job(run, digest)]})
            return
        self.send_error(HTTPStatus.NOT_FOUND)


if __name__ == "__main__":
    ThreadingHTTPServer((sys.argv[1], 8877), Publisher).serve_forever()
