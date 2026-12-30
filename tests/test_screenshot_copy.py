from collections.abc import Callable, Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from playwright.sync_api import Page, sync_playwright

from tests import screenshot_copy
from tests.screenshot_view import VIEWPORTS

COPY = "https://pr-7.launchplane-preview.shinycomputers.com"
FIRST = '<input name="uidField"><button onclick="{done}">Continue</button>'
SECOND = """<ak-stage-password><input type="password"></ak-stage-password>
<button onclick="if (document.querySelector('input').value === 'fixture-only') {{ {done} }}">Log in</button>"""
HOME = "/odoo/launchplane-home"
DESTROY, SIGN_OUT, WHO = "/web/session/destroy", "/flows/-/default/invalidation/", "/api/v3/core/users/me/"
# A page of the copy itself, whose own No must stay unpressed.
NO_BUTTON = """<body><button onclick="location.href='/pressed'">No</button></body>"""
Site = Callable[[dict[str, str]], str]


@pytest.fixture
def page() -> Generator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        opened = browser.new_page()
        opened.set_default_timeout(5_000)
        yield opened
        browser.close()


@pytest.fixture
def visited() -> list[str]:
    return []


# Serves each path as a page, or as a redirect when it holds an address. The callback signs in, and Home needs that.
@pytest.fixture
def site(visited: list[str]) -> Generator[Site]:
    servers: list[ThreadingHTTPServer] = []

    def serve(pages: dict[str, str]) -> str:
        class Answer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                place = self.path.partition("?")[0]
                visited.append(place)
                if place == WHO and SIGN_OUT in visited:
                    self.send_error(int(pages.get(WHO, 403)))
                    return
                signed_out = place == HOME and "session_id=signed-in" not in self.headers.get("Cookie", "")
                body = "/web/login" if signed_out else pages.get(place, NO_BUTTON)
                moved = body.startswith(("http", "/"))
                self.send_response(303 if moved else 200)
                self.send_header("Location" if moved else "Content-Type", body if moved else "text/html")
                if place == "/callback":
                    self.send_header("Set-Cookie", "session_id=signed-in; Path=/; HttpOnly")
                self.end_headers()
                self.wfile.write(b"" if moved else body.encode())

            def do_POST(self) -> None:
                visited.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(pages.get(self.path, '{"result": {"uid": 7}}').encode())

            def log_message(self, format: str, *args: object) -> None:
                pass

        servers.append(ThreadingHTTPServer(("127.0.0.1", 0), Answer))
        Thread(target=servers[-1].serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{servers[-1].server_port}"

    yield serve
    for server in servers:
        server.shutdown()


def go(address: str) -> str:
    return f"location.href='{address}'"


# What the sign-in server serves.
@pytest.fixture
def steps() -> dict[str, str]:
    return {}


@pytest.fixture
def copy(site: Site, steps: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    server = site(steps)
    pages = {"/authentik/login": f"{server}/flow", "/callback": HOME}
    origin = site(pages)
    steps |= {"/flow": FIRST.format(done=go(f"{server}/password")), "/password": SECOND.format(done=go(f"{origin}/callback"))}
    monkeypatch.setattr(screenshot_copy, "SIGN_IN", f"{server}/")
    monkeypatch.setattr(screenshot_copy, "agent_password", lambda: "fixture-only")
    monkeypatch.setattr(screenshot_copy, "OFFER_WAIT", 1_000)
    pages["origin"] = origin
    return pages


def test_the_agent_signs_in_and_the_pictures_never_show_or_print_the_password(
    copy: dict[str, str], visited: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    for name in ("DEBUG", "DEBUGP"):
        monkeypatch.setenv(name, "pw:*")
    copy[HOME] = NO_BUTTON.replace("<body>", "<body><link href='/assets_web_dark.css'>")
    taken = screenshot_copy.take_pictures(copy["origin"], f"{HOME}?token=private", "button", tmp_path)
    assert [picture.name for picture in taken] == [f"127-odoo-launchplane-home-{variant}.png" for variant in VIEWPORTS]
    assert all(picture.stat().st_size for picture in taken)
    assert "/pressed" not in visited, "The copy's own No was pressed."
    assert {DESTROY, SIGN_OUT} <= set(visited), "The agent stayed signed in."
    said = capfd.readouterr()
    assert "fixture-only" not in said.out + said.err


def test_a_page_that_opens_another_one_gives_no_picture(copy: dict[str, str], visited: list[str], tmp_path: Path) -> None:
    copy["/odoo/gone"] = "/odoo/other"
    with pytest.raises(RuntimeError, match="/odoo/gone opened /odoo/other instead"):
        screenshot_copy.take_pictures(copy["origin"], "/odoo/gone", "button", tmp_path)
    assert not list(tmp_path.iterdir())
    assert {DESTROY, SIGN_OUT} <= set(visited), "The agent stayed signed in."


@pytest.mark.parametrize("path", [HOME, "/odoo/gone"])
@pytest.mark.parametrize(
    ("place", "answer"), [("the copy", '{"error": {"code": 0}}'), ("the copy", "not an answer"), ("the sign-in server", "500")]
)
def test_a_failed_sign_out_is_told_and_stops_neither_the_other_nor_the_first_error(
    copy: dict[str, str],
    steps: dict[str, str],
    visited: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    place: str,
    answer: str,
) -> None:
    monkeypatch.setattr(screenshot_copy, "VIEWPORTS", ["desktop"])
    copy |= {"/odoo/gone": "/odoo/other", HOME: NO_BUTTON}
    if place == "the copy":
        copy[DESTROY] = answer
    else:
        steps[WHO] = answer
    with pytest.raises(RuntimeError) as failed:
        screenshot_copy.take_pictures(copy["origin"], path, "button", tmp_path)
    told = [str(failed.value), *getattr(failed.value, "__notes__", [])]
    assert told[-1].startswith(f"The agent may still be signed in on {place}.")
    assert ("opened /odoo/other instead" in told[0]) == (path != HOME)
    assert {DESTROY, SIGN_OUT} <= set(visited)


def test_a_refused_agent_is_told_so(copy: dict[str, str], page: Page) -> None:
    copy["/callback"] = "/web/login?oauth_error=3"
    with pytest.raises(RuntimeError, match="refused the agent"):
        screenshot_copy.sign_in(page, copy["origin"], HOME)


@pytest.mark.parametrize("answer", ["https://auth.shinycomputers.com.example.test/flow", FIRST.format(done="")])
def test_a_copy_that_leads_elsewhere_gets_no_password_and_runs_nothing(
    copy: dict[str, str], page: Page, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    copy["/authentik/login"] = answer
    monkeypatch.setattr(screenshot_copy, "agent_password", lambda: pytest.fail("The password was read."))
    with pytest.raises(RuntimeError, match="password was not typed"):
        screenshot_copy.sign_in(page, copy["origin"], "/")
    assert page.url == "about:blank"


def test_only_a_copy_is_opened_and_its_pictures_stay_out_of_every_checkout(tmp_path: Path) -> None:
    assert screenshot_copy.copy_address(f"{COPY}/odoo/x?a=1") == (COPY, "/odoo/x?a=1")
    for address in (
        "https://launchplane-production.shinycomputers.com/odoo",
        f"{COPY}.example.test/odoo",
        "http://launchplane-testing.shinycomputers.com/",
        "https://launchplane-testing.shinycomputers.com@example.test/",
        "https://launchplane-testing.shinycomputers.com:8443/",
    ):
        with pytest.raises(ValueError, match="Testing"):
            screenshot_copy.copy_address(address)
    assert screenshot_copy.picture_folder(tmp_path / "pictures").is_dir()
    (tmp_path / "another/.git").mkdir(parents=True)
    with pytest.raises(ValueError, match="outside every checkout"):
        screenshot_copy.picture_folder(tmp_path / "another/deep/pictures")
