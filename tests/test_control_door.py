import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy/odoo"
SITE = "control.example"
# One nginx is the door, and beside it stands what the door asks: the site, or Back soon while a release has it closed.
ROUTE = """
server {
    listen 127.0.0.1:9000;
    location = /launchplane/session { %s return %s; }
    location / { return %s "from the site"; }
}
"""


@pytest.mark.parametrize(
    ("closed", "session", "site", "path", "answer"),
    [
        (True, 503, 503, "/", "503 Back soon"),
        (True, 503, 503, "/odoo/a-page", "503 Back soon"),
        (True, 503, 503, "/websocket", "503 Back soon"),
        (False, None, 200, "/", "503 Back soon"),
        (False, 500, 500, "/", "500"),
        (False, 503, 503, "/", "500"),
        (True, 503, 503, "/web/session/logout", "503 Back soon"),
        (False, 200, 200, "/", "200 from the site"),
        (False, 200, 500, "/", "500 from the site"),
        (False, 401, 200, "/running", "401"),
    ],
)
# Without a session answer the door itself is closed.
def test_visitors_see_back_soon_during_a_release_and_an_error_when_the_site_is_broken(
    tmp_path: Path, closed: bool, session: int | None, site: int, path: str, answer: str
) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("requires Docker to run the sign-in door")
    # Its own folder, because nginx answers as a user who can't look into the test's.
    status = tmp_path / "release-status"
    status.mkdir()
    status.chmod(0o755)
    if session is None:
        (status / "closed").touch()
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "web_base_url": f"https://{SITE}",
                "proxy_address": "127.0.0.1",
                "admin_login": "admin@example.invalid",
                "admin_name": "Proof",
                "authentik": {"base_url": "https://signin.example", "client_id": "app", "application_slug": "control"},
            }
        )
    )
    door = subprocess.run(  # noqa: S603
        [sys.executable, "production/settings.py", "--render-control-door", settings, "19443"],
        cwd=DEPLOY,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    config = tmp_path / "default.conf"
    config.write_text(
        door.replace("https://127.0.0.1:19443", "http://127.0.0.1:9000")
        + ROUTE % ("add_header Retry-After 60 always;" if closed else "", session or 200, site)
    )
    ask = f"nginx && curl -s -H 'Host: {SITE}' -w '\\n%{{http_code}}' http://127.0.0.1:8780{path}"
    said = subprocess.run(  # noqa: S603
        [
            *(docker, "run", "--rm", "--network", "none", "--entrypoint", "sh"),
            *("-v", f"{config}:/etc/nginx/conf.d/default.conf:ro"),
            *("-v", f"{DEPLOY}/production/session-headers.conf:/etc/nginx/launchplane-session-headers.conf:ro"),
            *("-v", f"{status}:/run/launchplane-release:ro"),
            *("nginx:stable-alpine", "-ec", ask),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    body, _, code = said.rpartition("\n")
    expected, _, words = answer.partition(" ")
    assert code == expected
    assert words in body
    assert words == "Back soon" or "Back soon" not in body
