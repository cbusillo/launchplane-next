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
    access_log off;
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


def ask_door(tmp_path: Path, site: str, ask: str, *, closed: bool = False) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("requires Docker to run the sign-in door")
    # Its own folder, because nginx answers as a user who can't look into the test's.
    status = tmp_path / "release-status"
    status.mkdir()
    status.chmod(0o755)
    if closed:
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
    config.write_text(door.replace("https://127.0.0.1:19443", "http://127.0.0.1:9000") + site)
    return subprocess.run(  # noqa: S603
        [
            *(docker, "run", "--rm", "--network", "none", "--entrypoint", "sh"),
            *("-v", f"{config}:/etc/nginx/conf.d/default.conf:ro"),
            *("-v", f"{DEPLOY}/production/session-headers.conf:/etc/nginx/launchplane-session-headers.conf:ro"),
            *("-v", f"{status}:/run/launchplane-release:ro"),
            *("nginx:stable-alpine", "-ec", f"nginx\n{ask}"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )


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
    ask = f"curl -s -H 'Host: {SITE}' -w '\\n%{{http_code}}' http://127.0.0.1:8780{path}"
    said = ask_door(tmp_path, ROUTE % SITES[site], ask, closed=site == "door closed").stdout
    body, _, code = said.rpartition("\n")
    expected, _, words = answer.partition(" ")
    assert code == expected
    assert words in body
    assert words == "Back soon" or "Back soon" not in body


SEAT_ROUTE = """
server {
    listen 127.0.0.1:9000;
    access_log off;
    location = /launchplane/seat {
        if ($http_authorization = "Bearer seat-key") { return 204; }
        if ($http_authorization = "Bearer person-key") { return 403; }
        return 401;
    }
    location / { return 200 "site=$host cookie=[$http_cookie]"; }
}
"""
HOME = "192.168.7.9"


def call_seats(path: str, *, method: str = "POST", key: str = "seat-key", caller: str = HOME, cookie: str = "") -> str:
    headers = {"X-Forwarded-For": caller, "Authorization": key and f"Bearer {key}", "Cookie": cookie}
    named = " ".join(f"-H '{name}: {value}'" for name, value in headers.items() if value)
    return f"curl -s --path-as-is -X {method} {named} -w ' %{{http_code}}\\n' 'http://127.0.0.1:8781{path}'"


def test_the_seat_address_opens_its_listed_calls_and_nothing_else_the_key_can_do(tmp_path: Path) -> None:
    question, turn, decision = (f"/json/2/launchplane.{name}" for name in ("question", "turn", "decision"))
    opened = [
        call_seats("/decisions", method="GET", cookie="session_id=person"),
        call_seats("/people"),
        *(call_seats(f"{question}/{call}") for call in ("create", "read", "search_read", "fields_get", "message_post", "withdraw")),
        *(call_seats(f"{turn}/{call}") for call in ("read", "search_read")),
        *(call_seats(f"{decision}/{call}") for call in ("create", "read", "search_read")),
    ]
    shut = [
        *(call_seats(path, method="GET") for path in ("/", "/running", "/requests", "/web/login", "/launchplane/seat", "/people")),
        *(
            call_seats(path, method="GET")
            for path in ("/decisions?all=1", "/decisions/", "/people/../decisions", "/_launchplane_seat")
        ),
        *(call_seats(f"/lanes/sample/testing/{call}") for call in ("refresh", "settings")),
        *(call_seats(f"/json/2/launchplane.product/{call}") for call in ("search", "read", "assign_lane_host")),
        *(call_seats(f"{question}/{call}") for call in ("action_choose", "unlink", "create/", "create?x=1")),
        call_seats("/json/2/launchplane.request/search_read"),
        call_seats("/json/2/launchplane%2Equestion/create"),
        call_seats("/decisions"),
    ]
    # Quicker than the address allows one caller, so each asks from its own.
    calls = [call.replace(HOME, f"192.168.7.{number}") for number, call in enumerate(opened + shut, start=1)]
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(calls)).stdout.splitlines()

    assert said[: len(opened)] == [f"site={SITE} cookie=[] 200"] * len(opened)
    assert [answer.rpartition(" ")[2] for answer in said[len(opened) :]] == ["404"] * len(shut)


def test_the_seat_address_refuses_everyone_without_a_seat_key_on_the_private_network(tmp_path: Path) -> None:
    no_key = [
        call_seats("/decisions", method="GET", key=""),
        call_seats("/decisions", method="GET", key="", cookie="session_id=person"),
        call_seats("/decisions", method="GET", key="wrong-key"),
    ]
    not_here = [
        call_seats("/decisions", method="GET", key="person-key"),
        call_seats("/decisions", method="GET", caller="203.0.113.9"),
        call_seats("/decisions", method="GET", caller=f"{HOME}, 203.0.113.9"),
        call_seats("/decisions", method="GET", caller=f"{HOME}' -H 'X-Forwarded-For: 203.0.113.9"),
        call_seats("/decisions", method="GET", caller=""),
        # Past the front proxy, straight to the server.
        call_seats("/decisions", method="GET").replace("//127.0.0.1", "//127.0.0.2").replace("curl", "curl --interface 127.0.0.2"),
    ]
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(no_key + not_here)).stdout.splitlines()

    assert all(
        line.endswith(" 401") and "current Seat key" in json.loads(line.removesuffix(" 401"))["error"]
        for line in said[: len(no_key)]
    )
    assert said[len(no_key) :] == ['{"error": "Not allowed here. Use a Seat key, from the private network."} 403'] * len(not_here)


@pytest.mark.parametrize(
    ("site", "answer"),
    [
        ("releasing", "503 Back soon"),
        ("door closed", "503 Back soon"),
        ("out of order", "500 did not answer"),
        ("sign-in check fails", "500 did not answer"),
    ],
)
def test_seats_hear_back_soon_during_a_release_and_an_error_when_the_site_is_broken(tmp_path: Path, site: str, answer: str) -> None:
    route = (ROUTE % SITES[site]).replace("/launchplane/session", "/launchplane/seat")
    said = ask_door(tmp_path, route, call_seats("/decisions", method="GET"), closed=site == "door closed").stdout
    code, _, words = answer.partition(" ")
    assert words in json.loads(said.rpartition(" ")[0])["error"]
    assert said.strip().endswith(code)


def test_wrong_keys_are_slowed_for_their_caller_only_and_no_key_is_logged(tmp_path: Path) -> None:
    guess = call_seats("/decisions", method="GET", key="wrong-key")
    in_the_address = call_seats("/decisions?key=seat-key", method="GET", caller="192.168.7.10")
    other = call_seats("/decisions", method="GET", caller="192.168.7.11")
    ran = ask_door(tmp_path, SEAT_ROUTE, f"for _ in $(seq 60); do {guess}; done\n{in_the_address}\n{other}")
    *guesses, misplaced, answered = [line.rpartition(" ")[2] for line in ran.stdout.splitlines()]

    assert set(guesses) == {"401", "429"}
    assert guesses.count("401") < len(guesses) / 2
    assert (misplaced, answered) == ("404", "200")
    assert "-key" not in ran.stderr
