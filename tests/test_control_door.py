import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy/odoo"
SITE = "control.example"
# One nginx is the door, and beside it stands the site it asks: first who is signed in, then the page.
ROUTE = """
server {
    listen 127.0.0.1:9000;
    location = /launchplane/session { %s; }
    location / { return %s "from the site"; }
}
"""
SITES = {
    "releasing": ("add_header Retry-After 60 always; return 503", 503),
    "door closed": ("return 200", 200),
    "out of order": ("return 503", 503),
    "sign-in check fails": ("return 500", 500),
    "signed in": ("return 200", 200),
    "page fails": ("return 200", 500),
    "signed out": ("return 401", 200),
}


@pytest.mark.parametrize(
    ("site", "path", "answer"),
    [
        ("releasing", "/", "503 Back soon"),
        ("releasing", "/odoo/a-page", "503 Back soon"),
        ("releasing", "/websocket", "503 Back soon"),
        ("releasing", "/web/session/logout", "503 Back soon"),
        ("door closed", "/", "503 Back soon"),
        ("out of order", "/", "500"),
        ("sign-in check fails", "/", "500"),
        ("signed in", "/", "200 from the site"),
        ("page fails", "/", "500 from the site"),
        ("signed out", "/running", "401"),
    ],
)
def test_visitors_see_back_soon_during_a_release_and_an_error_when_the_site_is_broken(
    tmp_path: Path, site: str, path: str, answer: str
) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("requires Docker to run the sign-in door")
    # Its own folder, because nginx answers as a user who can't look into the test's.
    status = tmp_path / "release-status"
    status.mkdir()
    status.chmod(0o755)
    if site == "door closed":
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
    config.write_text(door.replace("https://127.0.0.1:19443", "http://127.0.0.1:9000") + ROUTE % SITES[site])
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
