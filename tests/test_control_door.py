import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from launchplane.down_alert import BACK_SOON_TITLE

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
    # The limit gives calls back so slowly here that a slow machine can't earn one during a test. Above ten a second, the
    # real one would no longer slow a guesser.
    door, limits = re.subn(r"rate=(?:[1-9]|10)r/s", "rate=1r/m", door)
    assert limits == 2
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
    # The outside check reads only the beginning, and takes this page for a release.
    assert (BACK_SOON_TITLE in body[:1024]) == (words == "Back soon")


SEAT_ROUTE = """
server {
    listen 127.0.0.1:9000;
    access_log off;
    location = /launchplane/session {
        if ($http_cookie = "session_id=person") { return 204; }
        return 401;
    }
    location = /launchplane/seat {
        if ($http_authorization = "Bearer seat-key") { return 204; }
        if ($http_authorization = "Bearer person-key") { return 403; }
        return 401;
    }
    location / {
        add_header Set-Cookie "session_id=nobody";
        return 200 "$request_method $request_uri host=$host cookie=[$http_cookie] key=[$http_authorization]";
    }
}
"""


@pytest.mark.parametrize(
    ("mode", "destination", "path", "answer"),
    [
        ("navigate", "document", "/odoo/a-page", "GET /authentik/login "),
        # The app's background program passes a page on this way.
        ("navigate", "empty", "/odoo/a-page", "GET /authentik/login "),
        ("cors", "empty", "/odoo/a-page", "<html>"),
        ("same-origin", "empty", "/odoo/a-page", "<html>"),
        ("navigate", "empty", "/web/dataset/call_kw", "<html>"),
    ],
)
def test_a_signed_out_page_gets_the_sign_in_and_a_scripts_call_does_not(
    tmp_path: Path, mode: str, destination: str, path: str, answer: str
) -> None:
    headers = f"-H 'Sec-Fetch-Mode: {mode}' -H 'Sec-Fetch-Dest: {destination}' -H 'Accept: text/html'"
    ask = f"curl -s -H 'Host: {SITE}' {headers} http://127.0.0.1:8780{path}"
    assert ask_door(tmp_path, SEAT_ROUTE, ask).stdout.startswith(answer)


QUESTION, TURN, DECISION, WAIT = (f"/json/2/launchplane.{name}" for name in ("question", "turn", "decision", "assistant.wait"))
OPEN_PICTURE = "/session-pictures/433c3568-3ee5/toolu_01Ab-0"
OPEN_CALLS = [
    ("GET", "/decisions"),
    ("POST", "/people"),
    ("GET", "/agent-session/connect"),
    *(("GET", f"/seat-files/{name}") for name in ("chat-12", "person-5-12")),
    ("POST", OPEN_PICTURE),
    ("POST", "/session-pictures/run.1:a/p"),
    *(
        ("GET", f"/lanes{rest}")
        for rest in ("", "/sample", "/3d-shop", "/sample/release", "/sample/changes/12", "/sample/requests/345")
    ),
    *((method, "/lanes/sample/changes/12/ready") for method in ("GET", "POST")),
    *(("POST", f"{QUESTION}/{call}") for call in ("create", "read", "search_read", "fields_get", "message_post", "withdraw")),
    *(("POST", f"{TURN}/{call}") for call in ("read", "search_read")),
    *(("POST", f"{DECISION}/{call}") for call in ("create", "read", "search_read")),
    *(("POST", f"{WAIT}/{call}") for call in ("read_chat", "answer")),
]
CLOSED_CALLS = [
    *(
        ("GET", path)
        for path in ("/odoo", "/running", "/requests", "/launchplane/seat", "/people", "/web/dataset/call_kw", "/made-up")
    ),
    *(("GET", path) for path in ("/decisions?all=1", "/decisions/", "/people/../decisions", "//decisions")),
    *(("POST", f"/lanes/sample/testing/{call}") for call in ("refresh", "settings")),
    *(
        ("POST", f"/lanes/sample{rest}")
        for rest in ("", "/changes/12", "/changes/12/ready/", "/changes/0/ready", "/requests/345", "/requests/345/cancel")
    ),
    *(
        ("GET", f"/lanes/sample/{rest}")
        for rest in (
            "testing",
            "release/",
            "release?now=1",
            "changes/12/ready?a=1",
            "requests/345/ready",
            "changes/0",
            "requests/345?all=1",
            "changes/",
        )
    ),
    *(("POST", f"/json/2/launchplane.product/{call}") for call in ("search", "read", "assign_lane_host")),
    *(("POST", f"{QUESTION}/{call}") for call in ("action_choose", "unlink", "create/", "create?x=1")),
    *(("POST", f"{WAIT}/{call}") for call in ("listen", "read", "unlink")),
    ("POST", "/json/2/launchplane.request/search_read"),
    ("POST", "/json/2/launchplane%2Equestion/create"),
    *(("GET", f"/seat-files/{name}") for name in ("", "chat", "chat-", "chat-1/", "chat-1?a=1", "../odoo", "chat-%2e%2e", "Chat-1")),
    ("POST", "/seat-files/chat-12"),
    ("GET", OPEN_PICTURE),
    *(
        ("POST", f"/session-pictures/{name}")
        for name in (
            "",
            "s",
            "s/",
            "/p",
            "s/p/",
            "s/p/q",
            "s/p?a=1",
            "../people",
            "../p",
            ".s/p",
            "s/..",
            "s/%2e%2e",
            "s/a.png",
            "s/a%2Fb",
        )
    ),
    ("POST", "/decisions"),
    ("PUT", "/decisions"),
    ("DELETE", "/people"),
    *(
        ("GET", path)
        for path in ("/agent-session/connect?key=1", "/agent-session/connect/", "/Agent-Session/connect", "/agent-session/line")
    ),
    *(("POST", f"/agent-session/{call}") for call in ("connect", "line")),
]


def call_door(method: str, path: str, *, key: str = "", caller: str = "", cookie: str = "", stays: bool = False) -> str:
    headers = {"Host": SITE, "X-Forwarded-For": caller, "Authorization": key and f"Bearer {key}", "Cookie": cookie}
    headers |= {"Upgrade": "websocket", "Connection": "Upgrade"} if stays else {}
    named = " ".join(f"-H '{name}: {value}'" for name, value in headers.items() if value)
    return f"curl -s --path-as-is -X {method} {named} -w ' %{{http_code}}\\n' 'http://127.0.0.1:8780{path}'"


# Quicker than the door allows one caller, so each call comes from its own address.
def from_everywhere(calls: list[tuple[str, str]], key: str, cookie: str = "") -> list[str]:
    return [
        call_door(method, path, key=key, caller=f"203.0.113.{number}", cookie=cookie)
        for number, (method, path) in enumerate(calls, start=1)
    ]


def test_a_seat_key_opens_the_listed_calls_from_anywhere_and_nothing_else(tmp_path: Path) -> None:
    calls = from_everywhere(OPEN_CALLS + CLOSED_CALLS, "seat-key", "session_id=person")
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(calls)).stdout.splitlines()

    assert said[: len(OPEN_CALLS)] == [
        f"{method} {path} host={SITE} cookie=[] key=[Bearer seat-key] 200" for method, path in OPEN_CALLS
    ]
    assert said[len(OPEN_CALLS) :] == ['{"error": "Seats cannot do that here."} 404'] * len(CLOSED_CALLS)


def test_a_seats_session_arrives_as_a_live_connection_and_only_with_its_key(tmp_path: Path) -> None:
    site = SEAT_ROUTE.replace("key=[$http_authorization]", "$http_upgrade $http_connection")
    calls = [call_door("GET", "/agent-session/connect", key=key, stays=True) for key in ("seat-key", "person-key")]
    said = ask_door(tmp_path, site, "\n".join(calls)).stdout.splitlines()

    assert said[0].endswith("websocket upgrade 200")
    assert said[1].endswith(" 403")


def test_without_a_seat_key_every_call_gets_the_same_refusal_whether_it_exists_or_not(tmp_path: Path) -> None:
    every = OPEN_CALLS + CLOSED_CALLS
    calls = [call for key in ("wrong-key", "person-key") for call in from_everywhere(every, key)]
    posts = [call for call in every if call[0] == "POST"]
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(calls)).stdout.splitlines()
    (tmp_path / "again").mkdir()
    keyless = ask_door(tmp_path / "again", SEAT_ROUTE, "\n".join(from_everywhere(posts, ""))).stdout

    (refusal,) = set(said[: len(every)])
    assert refusal.endswith(" 401")
    assert "test key" in json.loads(refusal.removesuffix(" 401"))["error"]
    assert set(said[len(every) :]) == {'{"error": "Only a Seat key can call this."} 403'}
    refusals = keyless.split(" 401\n")
    assert len(refusals) == len(posts) + 1
    assert len(set(refusals[:-1])) == 1


def test_the_site_hears_which_call_a_key_is_for_and_a_caller_cannot_say_otherwise(tmp_path: Path) -> None:
    only_sessions = 'if ($http_x_asked_for = "/agent-session/connect") { return 204; } return 403;'
    site = SEAT_ROUTE.replace('if ($http_authorization = "Bearer seat-key") { return 204; }', only_sessions)
    calls = [call_door("GET", path, key="own-key") for path in ("/agent-session/connect", "/decisions")]
    calls.append(calls[1].replace("curl -s", "curl -s -H 'X-Asked-For: /agent-session/connect'"))
    said = ask_door(tmp_path, site, "\n".join(calls)).stdout.splitlines()

    assert [line[-3:] for line in said] == ["200", "403", "403"]


def test_a_seat_call_is_no_larger_than_it_needs_to_be(tmp_path: Path) -> None:
    def sends(path: str, size: int) -> str:
        call = call_door("POST", path, key="seat-key", caller=f"203.0.113.{size % 251}")
        return call.replace("curl -s", f"head -c {size} /dev/zero | curl -s --data-binary @-")

    picture, most, more = "/session-pictures/s/p", 10 * 1024 * 1024, 1_100_000
    others = [path for method, path in OPEN_CALLS if method == "POST" and not path.startswith("/session-pictures/")]
    calls = [sends(picture, most), sends(picture, most + 1), *(sends(path, more + n) for n, path in enumerate(others))]
    site = SEAT_ROUTE.replace("access_log off;", "access_log off; client_max_body_size 128m;")
    said = re.findall(r" (\d{3})$", ask_door(tmp_path, site, "\n".join(calls)).stdout, re.MULTILINE)
    assert said == ["200", "413", *["413"] * len(others)]


def test_a_signed_in_person_uses_the_same_paths_without_a_key_as_before(tmp_path: Path) -> None:
    paths = [("GET", "/decisions"), ("POST", "/people"), ("POST", f"{QUESTION}/create"), ("GET", "/odoo?a=1"), ("POST", "/running")]
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(from_everywhere(paths, "", "session_id=person"))).stdout.splitlines()

    assert said == [f"{method} {path} host={SITE} cookie=[session_id=person] key=[] 200" for method, path in paths]


@pytest.mark.parametrize(
    ("site", "answer"),
    [("releasing", "503 Back soon"), ("door closed", "503 Back soon"), ("out of order", "500"), ("sign-in check fails", "500")],
)
def test_seats_hear_back_soon_during_a_release_and_an_error_when_the_site_is_broken(tmp_path: Path, site: str, answer: str) -> None:
    route = (ROUTE % SITES[site]).replace("/launchplane/session", "/launchplane/seat")
    said = ask_door(tmp_path, route, call_door("GET", "/decisions", key="seat-key"), closed=site == "door closed").stdout
    code, _, words = answer.partition(" ")
    assert said.strip().endswith(code)
    assert ("Back soon" in said) == bool(words)


def test_a_phone_gets_the_app_files_without_a_sign_in_and_nothing_beside_them(tmp_path: Path) -> None:
    files = {
        "/web/manifest.webmanifest": "/web/manifest.webmanifest",
        "/apple-touch-icon.png": "/launchplane/app/icon-180.png",
        "/favicon.ico": "/launchplane/app/icon-192.png",
        # Another spelling still gets the listed file, never what was typed.
        "/x/../Favicon%2eico": "/launchplane/app/icon-192.png",
        **{path: path for path in (f"/launchplane/app/icon-{name}.png" for name in ("180", "192", "512", "mask"))},
    }
    beside = [
        *(
            "/web/manifest.scoped_app_manifest",
            "/web/manifest.webmanifest/",
            "/web/service-worker.js",
            "/web/static/img/favicon.ico",
        ),
        *("/launchplane/app/icon-999.png", "/launchplane/app/", "/launchplane/app/icon-180.png/x", "/_launchplane_app"),
        *("/launchplane/static/app/icon.svg", "/scoped_app_icon_png?app_id=web"),
    ]
    calls = [
        *(call_door("GET", f"{path}?debug=1", cookie="session_id=person").replace("-s", "-s -D /dev/stderr", 1) for path in files),
        *(call_door("GET", path) for path in beside),
        call_door("POST", "/favicon.ico"),
    ]
    door = ask_door(tmp_path, SEAT_ROUTE, "\n".join(calls))
    answers = [line for line in door.stdout.splitlines() if re.search(r" \d{3}$", line)]

    assert answers[: len(files)] == [f"GET {path} host={SITE} cookie=[] key=[] 200" for path in files.values()]
    assert {line.rpartition(" ")[2] for line in answers[len(files) : -1]} <= {"401", "404"}
    assert answers[-1].endswith("405")
    # A new sign-in cookie here would sign the person out.
    assert door.stderr.count("HTTP/1.1 200") == len(files)
    assert "set-cookie" not in door.stderr.lower()


MAIL = "/mail_resend_inbound/webhook"


def test_only_a_call_about_new_mail_passes_without_a_sign_in_and_nothing_that_looks_like_it(tmp_path: Path) -> None:
    spelled = [MAIL, f"{MAIL}?db=other", f"/{MAIL}", f"/running/..{MAIL}", "/mail%5fresend_inbound/webhook"]
    beside = [
        *(f"{MAIL}/", f"{MAIL}x", f"{MAIL}/x", f"{MAIL}/../../running", f"{MAIL}%2f..", f"{MAIL}%00", f"{MAIL};x", f"/x{MAIL}"),
        *("/Mail_Resend_Inbound/webhook", "/mail_resend_inbound", "/mail_resend_inbound/", "/mail_resend_inbound/other"),
        *("/mail-resend-inbound/webhook", "/web/dataset/call_kw", "/my/orders/1/accept"),
    ]
    other_ways = [("GET", MAIL), ("PUT", MAIL), ("DELETE", MAIL), ("OPTIONS", MAIL)]
    asked = [*(("POST", path) for path in spelled + beside), *other_ways]
    said = ask_door(tmp_path, SEAT_ROUTE, "\n".join(from_everywhere(asked, ""))).stdout
    (tmp_path / "known").mkdir()
    known = [call_door("POST", MAIL, cookie="session_id=person"), call_door("POST", MAIL, key="seat-key")]
    from_known = ask_door(tmp_path / "known", SEAT_ROUTE, "\n".join(known)).stdout

    heard = f"POST {MAIL} host={SITE} cookie=[] key=[] 200"
    assert said.splitlines()[: len(spelled)] == [heard] * len(spelled)
    assert said.count(" host=") == len(spelled)
    assert set(re.findall(r" (\d{3})$", said.partition(f"{heard}\n" * len(spelled))[2], re.MULTILINE)) <= {"400", "401", "404"}
    # The site never learns who is signed in, or a caller's key.
    assert "session_id" not in from_known and "seat-key" not in from_known
    assert from_known.splitlines()[0] == heard


def test_calls_about_new_mail_are_small_and_few(tmp_path: Path) -> None:
    large = call_door("POST", MAIL, caller="203.0.113.1").replace("curl -s", "head -c 300000 /dev/zero | curl -s --data-binary @-")
    call = call_door("POST", MAIL, caller="203.0.113.2")
    other = call_door("POST", MAIL, caller="203.0.113.3")
    said = ask_door(tmp_path, SEAT_ROUTE, f"{large}\nfor n in $(seq 40); do {call}; done\n{other}").stdout
    codes = re.findall(r" (\d{3})$", said, re.MULTILINE)

    assert codes[0] == "413"
    assert (codes[1], codes[-2], codes[-1]) == ("200", "429", "200")
    assert codes.count("200") < 30


# It answers with the address it was given, and says which one the sign-in check was given.
ADDRESS_ROUTE = """
log_format visitor "$uri checked $http_x_forwarded_for";
server {
    listen 127.0.0.1:9000;
    access_log off;
    location ~ ^/launchplane/(?:session|seat)$ { access_log /dev/stderr visitor; return 200; }
    location / { return 200 "$http_x_forwarded_for"; }
}
"""


def test_the_site_gets_the_address_the_front_proxy_wrote_and_never_the_one_a_caller_chose(tmp_path: Path) -> None:
    claimed, real = "198.51.100.77", "203.0.113.9"
    calls = [
        call_door(method, path, key=key, caller=f"{claimed}, {real}")
        for method, path, key in (
            ("GET", "/odoo", ""),
            ("GET", "/websocket", ""),
            ("GET", "/client-bar", ""),
            ("POST", "/house-assistant", ""),
            ("POST", MAIL, ""),
            ("GET", "/authentik/login", ""),
            ("GET", "/launchplane/release-status?revision=1", ""),
            ("GET", "/decisions", "seat-key"),
            ("GET", "/agent-session/connect", "seat-key"),
        )
    ]
    # The one page open to everyone, asked by someone who did not come through the front proxy.
    around = call_door("GET", "/launchplane/release-status?revision=1", caller=claimed).replace("curl", "curl --interface 127.0.0.2")
    ran = ask_door(tmp_path, ADDRESS_ROUTE, "\n".join([*calls, around]))

    assert ran.stdout.splitlines() == [f"{real} 200"] * len(calls) + ["127.0.0.2 200"]
    assert f"/launchplane/session checked {real}" in ran.stderr
    assert claimed not in ran.stderr


def test_wrong_keys_are_slowed_for_their_own_caller_whatever_address_they_claim_and_no_key_is_logged(tmp_path: Path) -> None:
    # The front proxy adds the real address last.
    guess = call_door("GET", "/decisions", key="wrong-key", caller="198.51.100.$n, 203.0.113.9").replace(
        "'X-Forwarded-For: 198.51.100.$n, 203.0.113.9'", '"X-Forwarded-For: 198.51.100.$n, 203.0.113.9"'
    )
    twice = call_door("GET", "/decisions", key="seat-key", caller="198.51.100.77' -H 'X-Forwarded-For: 203.0.113.9")
    seat = call_door("GET", "/decisions", key="seat-key", caller="203.0.113.9, 192.0.2.7")
    in_the_address = call_door("GET", "/decisions?key=seat-key", caller="192.0.2.8")
    ran = ask_door(tmp_path, SEAT_ROUTE, f"for n in $(seq 60); do {guess}; done\n{twice}\n{seat}\n{in_the_address}")
    *guesses, same_caller, other_caller = [
        line.rpartition(" ")[2] for line in ran.stdout.splitlines() if line.startswith(("{", "GET"))
    ]

    assert set(guesses) == {"401", "429"}
    assert guesses.count("401") < len(guesses) / 2
    assert (same_caller, other_caller) == ("429", "200")
    assert "-key" not in ran.stderr
    assert "203.0.113" not in ran.stderr
