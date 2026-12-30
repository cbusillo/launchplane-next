import argparse
import os
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import Error, Page, TimeoutError, sync_playwright

from .screenshot_view import ROOT, VIEWPORTS, context_for

COPY = re.compile(r"https://(launchplane-testing|pr-[1-9][0-9]*\.launchplane-preview)\.shinycomputers\.com")
SIGN_IN = "https://auth.shinycomputers.com/"
# Both the account and the name its password has in the Keychain.
AGENT = "launchplane-watch-viewer"
SUBMIT = re.compile(r"^(continue|log in|sign in|next|submit)$", re.IGNORECASE)


def copy_address(address: str) -> tuple[str, str]:
    url = urlsplit(address)
    origin = f"{url.scheme}://{url.netloc}"
    if not COPY.fullmatch(origin):
        raise ValueError("Give a full address on Launchplane's Testing or one of its previews.")
    return origin, url._replace(scheme="", netloc="").geturl() or "/"


def picture_folder(path: Path) -> Path:
    folder = path.resolve()
    if folder.is_relative_to(ROOT):
        raise ValueError("Copies show real names and tickets. Keep the pictures in private task evidence, outside the checkout.")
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


def require_sign_in_server(page: Page) -> None:
    if not page.url.startswith(SIGN_IN):
        raise RuntimeError("This address didn't lead to the sign-in server, so the password was not typed.")


# A preview runs code nobody has reviewed, so the password is typed only on the sign-in server itself.
def sign_in(page: Page, origin: str, path: str) -> None:
    page.goto(f"{origin}/authentik/login?{urlencode({'redirect': path})}", wait_until="domcontentloaded")
    require_sign_in_server(page)
    page.locator('input[name="uidField"]:visible').fill(AGENT)
    page.get_by_role("button", name=SUBMIT).click()
    field = page.locator('ak-stage-password input[type="password"]:visible')
    field.wait_for()
    require_sign_in_server(page)
    try:
        field.fill(agent_password())
    except Error:
        # Playwright's own message quotes what it was typing.
        raise RuntimeError("The password could not be typed.") from None
    page.get_by_role("button", name=SUBMIT).click()
    # The server may offer to remember this browser. A copy's own pages can have a No as well.
    with suppress(TimeoutError):
        page.locator("ak-flow-executor").get_by_role("button", name="No", exact=True).click(timeout=5_000)
    try:
        page.wait_for_url(f"{origin}/**")
    except TimeoutError:
        raise RuntimeError(f"The sign-in server did not return to {origin}.") from None
    if urlsplit(page.url).path == "/web/login":
        raise RuntimeError(f"{origin} refused the agent.")


def take_pictures(origin: str, path: str, ready: str, folder: Path) -> list[Path]:
    # With this set, Playwright would write every step to the terminal, the password with it.
    os.environ.pop("DEBUG", None)
    taken: list[Path] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            session = browser.new_context()
            sign_in(session.new_page(), origin, path)
            cookies = [cookie for cookie in session.cookies(origin) if cookie.get("name") != "color_scheme"]
            session.close()
            for variant in VIEWPORTS:
                context = context_for(browser, origin, variant)
                context.add_cookies(cookies)  # pyright: ignore[reportArgumentType]
                page = context.new_page()
                answer = page.goto(f"{origin}{path}", wait_until="domcontentloaded")
                if not answer or not answer.ok or not page.url.startswith(f"{origin}/"):
                    raise RuntimeError(f"{path} did not open: {answer.status if answer else 'no answer'}.")
                page.locator(ready).first.wait_for()
                if variant == "dark" and path.startswith("/odoo"):
                    page.locator("link[href*='assets_web_dark']").first.wait_for(state="attached")
                page.evaluate("document.fonts.ready")
                picture = folder / f"{re.sub(r'[^a-z0-9]+', '-', path.lower()).strip('-') or 'front'}-{variant}.png"
                page.screenshot(path=picture, animations="disabled")
                taken.append(picture)
                context.close()
        finally:
            browser.close()
    return taken


def main() -> None:
    parser = argparse.ArgumentParser(description="Save pictures of a page on a copy of Launchplane, as the agent.")
    parser.add_argument(
        "address", help="The full address, such as https://launchplane-testing.shinycomputers.com/odoo/launchplane-home"
    )
    parser.add_argument("--output", required=True, type=Path, help="Private folder for the pictures, outside the checkout")
    parser.add_argument("--ready", help="CSS selector that signals the page has rendered")
    args = parser.parse_args()
    try:
        origin, path = copy_address(args.address)
        folder = picture_folder(args.output)
    except ValueError as error:
        parser.error(str(error))
    for picture in take_pictures(origin, path, args.ready or (".o_action" if path.startswith("/odoo") else "body"), folder):
        sys.stdout.write(f"{picture}\n")


if __name__ == "__main__":
    main()
