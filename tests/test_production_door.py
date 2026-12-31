import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

import pytest
import requests

from launchplane.control_release import PRODUCT

URL = os.environ.get("LAUNCHPLANE_PROOF_URL", "")
HOME = "/odoo/launchplane-home"
NAVIGATION = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
pytestmark = pytest.mark.skipif(not URL, reason="needs the assigned HTTPS control guest and test identity provider")

APP_FILES = [
    "/web/manifest.webmanifest",
    *(f"/launchplane/app/icon-{name}.png" for name in ("180", "192", "512", "mask")),
    "/apple-touch-icon.png",
    "/favicon.ico",
]


@pytest.fixture
def browser() -> Iterator[requests.Session]:
    with requests.Session() as session:
        session.verify = os.environ["LAUNCHPLANE_PROOF_CA"]
        yield session


def test_anonymous_requests_cannot_reach_odoo(browser: requests.Session) -> None:
    routes: list[list[str]] = json.loads(Path(os.environ["LAUNCHPLANE_PROOF_ROUTES"]).read_text())
    routes.extend(
        [
            ["GET", "/missing-route"],
            ["GET", "/web/static/img/favicon.ico"],
            ["GET", "/web/webclient/version_info"],
            ["GET", "/launchplane/session"],
            ["GET", "/_launchplane_session"],
            ["GET", "/web/health"],
            ["GET", "/websocket"],
        ]
    )
    for method, path in routes:
        if method == "GET" and path in ("/authentik/login", "/auth_oauth/signin"):
            continue
        if method == "GET" and path in APP_FILES:
            continue
        if (path == "/client-bar" and method in ("GET", "OPTIONS")) or (method, path) == ("POST", "/house-assistant"):
            continue
        for headers in ({}, NAVIGATION) if method == "GET" else ({},):
            result = browser.request(method, URL + path, headers=headers, allow_redirects=False, timeout=10)
            if result.status_code == 303:
                assert method == "GET"
                assert headers or path in ("/web", "/web/login") or re.match(r"^/odoo(?:/|$)", path)
                assert result.headers["Location"].startswith("/authentik/login?redirect=/")
                continue
            assert result.status_code in (401, 403, 404, 405), (method, path, result.status_code)
    assert browser.get(URL + "/running", headers={"Authorization": "Bearer invalid"}, timeout=10).status_code == 401


def test_a_phone_gets_the_app_files_and_no_new_sign_in(browser: requests.Session) -> None:
    for path in APP_FILES:
        answer = browser.get(URL + path, allow_redirects=False, timeout=10)
        assert (answer.status_code, answer.headers.get("Set-Cookie")) == (200, None), path
    assert browser.get(URL + APP_FILES[0], timeout=10).json()["shortcuts"] == []


def test_the_release_bar_says_nothing_without_a_pass_and_opens_nothing_else(browser: requests.Session) -> None:
    borrowed = {"Authorization": "Bearer invalid"}
    for headers in ({}, borrowed):
        answer = browser.get(URL + "/client-bar", headers=headers, allow_redirects=False, timeout=10)
        assert (answer.status_code, answer.json()["stage"]) == (200, "ended")
    asked = browser.options(URL + "/client-bar", headers={"Origin": "https://testing.example"}, timeout=10)
    assert asked.status_code == 204 and asked.headers["Access-Control-Allow-Headers"] == "Authorization"
    for method, path in (("POST", "/client-bar"), ("GET", "/client-bar/"), ("GET", "/Client-Bar"), ("GET", "/requests")):
        assert browser.request(method, URL + path, headers=borrowed, allow_redirects=False, timeout=10).status_code in (401, 405)


def test_a_ring_from_an_unknown_site_is_not_heard_and_opens_nothing_else(browser: requests.Session) -> None:
    answer = browser.post(URL + "/house-assistant", headers={"Origin": "https://unknown.example"}, data="words", timeout=10)
    assert (answer.status_code, answer.json()) == (200, {"version": 1, "listening": False})
    for method, path in (("GET", "/house-assistant"), ("POST", "/house-assistant/"), ("POST", "/json/2/res.users/read")):
        assert browser.request(method, URL + path, allow_redirects=False, timeout=10).status_code in (401, 405)


def sign_in(
    browser: requests.Session, identity: str, page: str = "/", destination: str = HOME, *, html_accept: bool = False
) -> requests.Response:
    headers = {"Accept": "text/html"} if html_accept else NAVIGATION
    entry = browser.get(URL + page, headers=headers, allow_redirects=False, timeout=10)
    assert entry.status_code == 303 and entry.headers["Location"] == "/authentik/login?" + urlencode(
        {"redirect": destination}, safe="/"
    )
    start = browser.get(
        URL + entry.headers["Location"],
        headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "invalid.example"},
        allow_redirects=False,
        timeout=10,
    )
    assert start.status_code == 303
    begin = start.headers["Location"]
    expected_callback = URL + "/auth_oauth/signin"
    values = parse_qs(urlsplit(begin).query)
    assert values["redirect_uri"] == [expected_callback]
    assert unquote_plus(json.loads(values["state"][0])["r"]) == URL + destination
    provider = browser.get(begin + "&identity=" + identity, allow_redirects=False, timeout=10)
    callback = urlsplit(provider.headers["Location"])
    assert callback._replace(fragment="").geturl() == expected_callback
    assert "<script>" in browser.get(expected_callback, timeout=10).text
    return browser.get(expected_callback + "?" + callback.fragment, allow_redirects=False, timeout=10)


@pytest.mark.parametrize(
    ("page", "destination"),
    [
        ("/web", "/web"),
        ("/odoo", "/odoo"),
        ("/odoo/launchplane-products", "/odoo/launchplane-products"),
        ("/my/account", "/my/account"),
        ("/new/ticket?move_request=17&source=issue%2Bform", "/new/ticket?move_request=17&source=issue%2Bform"),
        ("/web/login", "/web"),
        ("/web/login?redirect=/odoo/launchplane-products", "/odoo/launchplane-products"),
    ],
)
def test_signed_out_page_returns_after_sign_in(browser: requests.Session, page: str, destination: str) -> None:
    response = sign_in(browser, "director", page, destination)
    assert response.status_code == 303
    assert urlsplit(response.headers["Location"])._replace(scheme="", netloc="").geturl() == destination


def test_html_accept_opens_sign_in_without_fetch_headers(browser: requests.Session) -> None:
    page = "/new/ticket?move_request=17"
    response = sign_in(browser, "director", page, page, html_accept=True)
    assert response.status_code == 303 and response.headers["Location"].endswith(page)


def test_expired_odoo_deep_link_recovers_without_browser_navigation_headers(browser: requests.Session) -> None:
    path = "/odoo/launchplane-products?debug=1"
    browser.cookies.set("session_id", "expired-session")
    reply = browser.get(URL + path, allow_redirects=False, timeout=10)
    assert reply.status_code == 303
    assert parse_qs(urlsplit(reply.headers["Location"]).query)["redirect"] == [path]


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/new/ticket?move_request=17", {"Accept": "text/html", "X-Requested-With": "XMLHttpRequest"}),
        ("/new/ticket?move_request=17", {"Accept": "text/html,application/problem+json"}),
        ("/new/ticket?move_request=17", {"Accept": "text/html", "Content-Type": "application/json"}),
        ("/new/ticket?move_request=17", {"Accept": "text/html", "Sec-Fetch-Mode": "cors"}),
        ("/odoo/launchplane-home", {"Sec-Fetch-Mode": "cors"}),
        ("/odoo/launchplane-home", {"Accept": "application/json"}),
        ("/odoo/launchplane-home", {"X-Requested-With": "XMLHttpRequest"}),
        ("/web/dataset/call_kw", NAVIGATION),
        ("/json/2/res.users/search_read", NAVIGATION),
        ("/websocket", NAVIGATION),
        ("/web/static/img/favicon.ico", NAVIGATION),
        ("/web/content/17", NAVIGATION),
        ("/mail/attachment/render_text/17", NAVIGATION),
    ],
)
def test_data_requests_get_a_bare_refusal(browser: requests.Session, path: str, headers: dict[str, str]) -> None:
    result = browser.get(URL + path, headers=headers, allow_redirects=False, timeout=10)
    assert result.status_code in (401, 403) and "Location" not in result.headers


@pytest.mark.parametrize(
    "target", ["https://outside.invalid/", "//outside.invalid/", "%2f%2foutside.invalid", "/%255coutside.invalid"]
)
def test_direct_sign_in_refuses_external_return_targets(browser: requests.Session, target: str) -> None:
    response = browser.get(f"{URL}/authentik/login?redirect={target}", allow_redirects=False, timeout=10)
    state = parse_qs(urlsplit(response.headers["Location"]).query)["state"][0]
    assert unquote_plus(json.loads(state)["r"]) == URL + HOME


def check_home_requires_sign_in(browser: requests.Session) -> None:
    home = browser.get(URL + HOME, headers=NAVIGATION, allow_redirects=False, timeout=10)
    assert home.status_code == 303 and home.headers["Location"] == "/authentik/login?redirect=" + HOME
    assert browser.get(URL + "/running", timeout=10).status_code == 401


def test_refused_sign_in_ends_at_a_static_page(browser: requests.Session) -> None:
    refusal = sign_in(browser, "other")
    assert refusal.status_code == 303 and refusal.headers["Location"].startswith("/web/login?oauth_error=")
    page = browser.get(URL + refusal.headers["Location"], timeout=10)
    assert page.status_code == 403 and "<h1>Sign-in refused</h1>" in page.text and not page.history
    assert page.headers["Content-Type"].partition(";")[0] == "text/html"
    assert '<a href="/authentik/login">Sign in</a>' in page.text
    check_home_requires_sign_in(browser)


def test_door_refuses_the_bed_app_token_pair(browser: requests.Session) -> None:
    refusal = sign_in(browser, "launchplane-beds")
    assert refusal.status_code == 303 and refusal.headers["Location"].startswith("/web/login?oauth_error=")
    check_home_requires_sign_in(browser)


def test_director_sees_one_product_and_can_sign_out(browser: requests.Session) -> None:
    result = sign_in(browser, "director")
    assert result.status_code == 303 and result.headers["Location"].endswith(HOME)
    home = browser.get(URL + HOME, timeout=10)
    assert home.status_code == 200
    rpc = browser.post(
        URL + "/web/dataset/call_kw/launchplane.product/home_dashboard",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "call",
            "params": {"model": "launchplane.product", "method": "home_dashboard", "args": [], "kwargs": {}},
        },
        timeout=10,
    )
    products = rpc.json()["result"]["rows"]
    registration = browser.post(
        URL + "/web/dataset/call_kw/launchplane.product/search_read",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "call",
            "params": {
                "model": "launchplane.product",
                "method": "search_read",
                "args": [[]],
                "kwargs": {
                    "fields": ["name", "display_name"],
                },
            },
        },
        timeout=10,
    ).json()["result"]
    assert len(registration) == 1
    assert registration[0]["name"] == PRODUCT
    assert registration[0]["display_name"] != PRODUCT
    assert [(row["id"], row["name"], row["client"]) for row in products] == [
        (registration[0]["id"], registration[0]["display_name"], "Director")
    ]
    assert products[0]["production"]["label"] == ""
    session = browser.post(URL + "/web/session/get_session_info", json={"jsonrpc": "2.0", "id": 2}, timeout=10)
    info = session.json()["result"]
    assert info["show_environment_banner"] is False
    version = info["bus_info"]["worker_version"]
    headers = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Origin": URL,
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Sec-WebSocket-Version": "13",
    }
    with browser.get(URL + "/websocket", params={"version": version}, headers=headers, stream=True, timeout=10) as socket:
        assert socket.status_code == 101
    csrf = re.search(r"""csrf_token\s*:\s*['"]([^'"]+)['"]""", home.text)
    assert csrf
    logout = browser.post(URL + "/web/session/logout", data={"csrf_token": csrf[1]}, allow_redirects=False, timeout=10)
    assert logout.status_code == 303 and urlsplit(logout.headers["Location"]).path == "/web/login"
    page = browser.get(URL + logout.headers["Location"], timeout=10)
    assert page.status_code == 403 and "<h1>Signed out</h1>" in page.text and not page.history
    assert page.headers["Content-Type"].partition(";")[0] == "text/html"
    assert '<a href="/authentik/login">Sign in</a>' in page.text
    check_home_requires_sign_in(browser)
