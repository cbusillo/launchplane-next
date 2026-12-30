from collections.abc import Callable, Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from playwright.sync_api import Page, sync_playwright

from tests import screenshot_copy

COPY = "https://pr-7.launchplane-preview.shinycomputers.com"
FIRST = '<input name="uidField"><button onclick="{done}">Continue</button>'
SECOND = '<ak-stage-password><input type="password"></ak-stage-password><button onclick="{done}">Log in</button>'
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


# Serves each path as a page, or as a redirect when it holds an address.
@pytest.fixture
def site() -> Generator[Site]:
    servers: list[ThreadingHTTPServer] = []

    def serve(pages: dict[str, str]) -> str:
        class Answer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = pages.get(self.path.partition("?")[0], NO_BUTTON)
                moved = body.startswith("http")
                self.send_response(303 if moved else 200)
                self.send_header("Location" if moved else "Content-Type", body if moved else "text/html")
                self.end_headers()
                self.wfile.write(b"" if moved else body.encode())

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


@pytest.mark.parametrize(("lands", "refusal"), [("/odoo/launchplane-home", ""), ("/web/login", "refused the agent")])
def test_the_agent_signs_in_and_hears_when_the_copy_refuses_it(
    page: Page, site: Site, monkeypatch: pytest.MonkeyPatch, lands: str, refusal: str
) -> None:
    asked = 0

    def password() -> str:
        nonlocal asked
        asked += 1
        return "fixture-only"

    steps: dict[str, str] = {}
    server = site(steps)
    copy = site({"/authentik/login": f"{server}/flow"})
    steps |= {"/flow": FIRST.format(done=go(f"{server}/password")), "/password": SECOND.format(done=go(f"{copy}{lands}"))}
    monkeypatch.setattr(screenshot_copy, "SIGN_IN", f"{server}/")
    monkeypatch.setattr(screenshot_copy, "agent_password", password)
    if refusal:
        with pytest.raises(RuntimeError, match=refusal):
            screenshot_copy.sign_in(page, copy, "/odoo/launchplane-home")
    else:
        screenshot_copy.sign_in(page, copy, "/odoo/launchplane-home")
    assert (page.url, asked) == (f"{copy}{lands}", 1)


@pytest.mark.parametrize("starts_well", [False, True])
def test_a_copy_that_leads_elsewhere_gets_no_password(
    page: Page, site: Site, monkeypatch: pytest.MonkeyPatch, *, starts_well: bool
) -> None:
    elsewhere = site({"/": SECOND.format(done=""), "/flow": FIRST.format(done="")})
    server = site({"/flow": FIRST.format(done=go(elsewhere))})
    copy = site({"/authentik/login": f"{server if starts_well else elsewhere}/flow"})
    monkeypatch.setattr(screenshot_copy, "SIGN_IN", f"{server}/")
    monkeypatch.setattr(screenshot_copy, "agent_password", lambda: pytest.fail("The password was read."))
    with pytest.raises(RuntimeError, match="password was not typed"):
        screenshot_copy.sign_in(page, copy, "/")


def test_only_a_copy_is_opened_and_its_pictures_stay_out_of_the_checkout(tmp_path: Path) -> None:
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
    with pytest.raises(ValueError, match="outside the checkout"):
        screenshot_copy.picture_folder(screenshot_copy.ROOT / "pictures")
