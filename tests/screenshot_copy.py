import argparse
import os
import re
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import Browser, BrowserContext, Error, Page, TimeoutError, sync_playwright

from .screenshot_view import READY, VIEWPORTS, context_for

COPY = re.compile(r"https://(launchplane-testing|pr-[1-9][0-9]*\.launchplane-preview)\.shinycomputers\.com")
SIGN_IN = "https://auth.shinycomputers.com/"
# Both the account and the name its password has in the Keychain.
AGENT = "launchplane-watch-viewer"
SIGNED_OUT = 100
OFFER_WAIT = 5_000
SUBMIT = re.compile(r"^(continue|log in|sign in|next|submit)$", re.IGNORECASE)


HOW_TO_USE = """\
Look at a page yourself before you send the Director its link:

1. Work on the Mac whose login Keychain holds the agent's password, in any checkout of this repository.
   The first time there, run: uv run playwright install chromium
2. uv run python -m tests.screenshot_copy ADDRESS --output FOLDER
   ADDRESS is a page on Launchplane's Testing, or on a preview: https://pr-NUMBER.launchplane-preview.shinycomputers.com/odoo/...
   FOLDER is your task's private evidence folder.
3. Open the pictures it names: a computer, a phone, an iPad upright and sideways, and dark mode.
   The Director mostly works on an iPad. Look for what a person would trip over.
4. The pictures show real names and tickets. Never post them, and delete them when you're done.

If the Keychain asks for permission, stop. Only the Director answers that.
If a page still shows that it is loading, name something it shows when ready: --ready "CSS SELECTOR"
"""


def copy_address(address: str) -> tuple[str, str]:
    url = urlsplit(address)
    origin = f"{url.scheme}://{url.netloc}"
    if not COPY.fullmatch(origin):
        raise ValueError("Give a full address on Launchplane's Testing or one of its previews.")
    return origin, url._replace(scheme="", netloc="").geturl() or "/"


def picture_folder(path: Path) -> Path:
    folder = path.resolve()
    if any((parent / ".git").exists() for parent in (folder, *folder.parents)):
        raise ValueError("Copies show real names and tickets. Keep the pictures in private task evidence, outside every checkout.")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def agent_password() -> str:
    command = ["/usr/bin/security", "find-generic-password", "-s", AGENT, "-a", AGENT, "-w"]
    try:
        found = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)  # noqa: S603
    except subprocess.TimeoutExpired:
        raise RuntimeError("The Keychain is asking for permission. Only the Director answers that. Stop and say so.") from None
    if found.returncode or not (password := found.stdout.strip()):
        raise RuntimeError(f"The login Keychain on this Mac gave no password for {AGENT}.")
    return password


# A preview runs code nobody has reviewed. None of it runs in this browser before the password is typed.
def sign_in(page: Page, origin: str, path: str) -> None:
    query = urlencode({"redirect": path})
    asked = page.context.request.get(f"{origin}/authentik/login?{query}", max_redirects=0)
    link = asked.headers.get("location", "")
    if not link.startswith(SIGN_IN):
        raise RuntimeError(f"{origin} didn't lead to the sign-in server, so the password was not typed.")
    page.goto(link, wait_until="domcontentloaded")
    page.locator('input[name="uidField"]:visible').fill(AGENT)
    page.get_by_role("button", name=SUBMIT).click()
    field = page.locator('ak-stage-password input[type="password"]:visible')
    field.wait_for()
    try:
        field.fill(agent_password())
    except Error:
        # Playwright's own message quotes what it was typing.
        raise RuntimeError("The password could not be typed.") from None
    page.get_by_role("button", name=SUBMIT).click()
    # The server may offer to remember this browser. A copy's own pages can have a No as well.
    with suppress(TimeoutError):
        page.locator("ak-flow-executor").get_by_role("button", name="No", exact=True).click(timeout=OFFER_WAIT)
    try:
        page.wait_for_url(f"{origin}/**")
    except TimeoutError:
        raise RuntimeError(f"The sign-in server did not return to {origin}.") from None
    if urlsplit(page.url).path == "/web/login":
        raise RuntimeError(f"{origin} refused the agent.")


def ask(context: BrowserContext, address: str, **params: object) -> dict[str, object]:
    answer = context.request.post(address, data={"jsonrpc": "2.0", "method": "call", "params": params})
    if not answer.ok or not (said := answer.json()).get("result"):
        raise RuntimeError(f"{urlsplit(address).path} did not answer the agent.")
    return said


# A new account shows the light screens on every device.
def follow_device_colors(context: BrowserContext, origin: str) -> None:
    me = cast(dict[str, object], ask(context, f"{origin}/web/session/get_session_info")["result"])
    change = [[me["uid"]], {"dark_mode_device_dependent": True}]
    ask(context, f"{origin}/web/dataset/call_kw/res.users/write", model="res.users", method="write", args=change, kwargs={})


def ends_on_the_copy(context: BrowserContext, origin: str) -> bool:
    answer = context.request.post(f"{origin}/web/session/destroy", data={"jsonrpc": "2.0", "method": "call", "params": {}})
    # Odoo reports a refusal inside a good answer. This one means nobody was signed in.
    return answer.ok and answer.json().get("error", {}).get("code", SIGNED_OUT) == SIGNED_OUT


def ends_on_the_sign_in_server(context: BrowserContext, _origin: str) -> bool:
    page = context.new_page()
    page.goto(f"{SIGN_IN}flows/-/default/invalidation/")
    with suppress(TimeoutError):
        page.wait_for_load_state("networkidle", timeout=10_000)
    return context.request.get(f"{SIGN_IN}api/v3/core/users/me/").status in (401, 403)


# Both sessions would outlive the browser, so each is ended whatever happened to the other.
def still_signed_in(context: BrowserContext, origin: str) -> str:
    left: list[str] = []
    for name, ends in (("the copy", ends_on_the_copy), ("the sign-in server", ends_on_the_sign_in_server)):
        try:
            ended = ends(context, origin)
        except Error, ValueError:
            ended = False
        if not ended:
            left.append(name)
    return f"The agent may still be signed in on {' and '.join(left)}." if left else ""


@contextmanager
def signed_in(browser: Browser, origin: str, path: str) -> Generator[str]:
    context = browser.new_context()
    page = context.new_page()
    try:
        sign_in(page, origin, path)
        page.close()
        follow_device_colors(context, origin)
        yield next(cookie["value"] for cookie in context.cookies(origin) if cookie["name"] == "session_id")  # pyright: ignore[reportTypedDictNotRequiredAccess]
    except BaseException as error:
        if left := still_signed_in(context, origin):
            error.add_note(left)
        raise
    if left := still_signed_in(context, origin):
        raise RuntimeError(f"{left} The pictures are fine.")


def take_pictures(origin: str, path: str, ready: str, folder: Path) -> list[Path]:
    # With either of these set, Playwright would print every step, the password with it.
    for name in ("DEBUG", "DEBUGP"):
        os.environ.pop(name, None)
    place = urlsplit(path).path
    name = re.sub(r"[^a-z0-9]+", "-", f"{urlsplit(origin).netloc.partition('.')[0]}{place}".lower()).strip("-")
    taken: list[Path] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            with signed_in(browser, origin, path) as session:
                for variant in VIEWPORTS:
                    context = context_for(browser, origin, variant)
                    context.add_cookies([{"name": "session_id", "value": session, "url": origin}])
                    page = context.new_page()
                    page.goto(f"{origin}{path}", wait_until="domcontentloaded")
                    page.locator(ready).first.wait_for()
                    # A page can fill itself in after it opens, and some never stop asking.
                    with suppress(TimeoutError):
                        page.wait_for_load_state("networkidle", timeout=5_000)
                    if variant == "dark" and place.startswith("/odoo"):
                        page.locator("link[href*='assets_web_dark']").first.wait_for(state="attached")
                    page.evaluate("document.fonts.ready")
                    if page.url.partition("?")[0] != f"{origin}{place}":
                        raise RuntimeError(f"{place} opened {urlsplit(page.url).path} instead.")
                    picture = folder / f"{name}-{variant}.png"
                    page.screenshot(path=picture, animations="disabled")
                    taken.append(picture)
                    context.close()
        finally:
            browser.close()
    return taken


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Save pictures of a page on a copy of Launchplane, as the agent.",
        epilog=HOW_TO_USE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "address", help="The full address, such as https://launchplane-testing.shinycomputers.com/odoo/launchplane-home"
    )
    parser.add_argument("--output", required=True, type=Path, help="Private folder for the pictures, outside every checkout")
    parser.add_argument("--ready", help="CSS selector that signals the page has rendered")
    args = parser.parse_args()
    try:
        origin, path = copy_address(args.address)
        folder = picture_folder(args.output)
    except ValueError as error:
        parser.error(str(error))
    for picture in take_pictures(
        origin, path, args.ready or READY.get(path.partition("?")[0].removeprefix("/odoo/"), ".o_action"), folder
    ):
        sys.stdout.write(f"{picture}\n")


if __name__ == "__main__":
    main()
