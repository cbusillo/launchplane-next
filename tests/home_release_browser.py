import os
import re
import secrets
import time
from uuid import uuid4

from playwright.sync_api import Browser, BrowserContext, ConsoleMessage, Page, ViewportSize, expect, sync_playwright

from tests.screenshot_view import HOME, ODOO, compose, context_for, serve_reading, wait_for_odoo

LOGIN = "home-release-fixture"
PRODUCT = "Example Parts"
REASON = "The new catalog could not load its pricing table."
ODOO_TEST_SIZES: dict[str, ViewportSize] = {"desktop": {"width": 1366, "height": 768}, "mobile": {"width": 375, "height": 667}}
FIXTURE = """\
from datetime import UTC, datetime

from odoo import Command

from launchplane.judge import Work

viewer = env["res.users"].create({
    "name": "Home fixture operator",
    "login": login,
    "password": password,
    "group_ids": [Command.set([env.ref("base.group_system").id])],
})
env["res.users.settings"]._find_or_create_for_user(viewer).dark_mode_device_dependent = True
host = env["launchplane.host"].create({"name": fixture_host})
key = ("fixture-parts", "production")
product = env["launchplane.product"].create({
    "name": key[0], "label": product_name, "description": {"health_path": "/"},
    "client_id": viewer.partner_id.id, "responsible_id": viewer.id, "host_id": host.id,
})
now = datetime.now(UTC)
request = {
    "product": key[0], "product_id": product.id, "host_id": host.id, "lane": key[1],
    "work": Work.MOVE, "ended_at": now.replace(tzinfo=None),
}
serving = env["launchplane.request"].create(request | {
    "stands": "done", "build": "fixture-site:accepted", "attempt_ids": [Command.create({"ended": "done"})],
})
failed = env["launchplane.request"].create(request | {
    "stands": "failed", "build": "fixture-site:failed", "error": reason, "release_original": f"{'-'.join(key)}-web",
    "rollback_of_id": serving.id, "attempt_ids": [Command.create({"ended": "failed"})],
})
env["launchplane.lane.registration"].create({"product_id": product.id, "name": key[1], "host_id": host.id})
env.cr.commit()
details = {"failed": failed.id, "product": product.id}
"""


def sign_in(context: BrowserContext, origin: str, password: str) -> Page:
    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort())
    reply = context.request.post(
        f"{origin}/web/session/authenticate",
        data={"jsonrpc": "2.0", "params": {"db": "launchplane_odoo", "login": LOGIN, "password": password}},
    )
    assert reply.ok and reply.json().get("result", {}).get("uid"), "The disposable fixture operator could not sign in."
    return context.new_page()


def check_release_home(origin: str, password: str, fixture: dict[str, str | int], variant: str) -> None:
    wait_for_odoo(origin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = sign_in(context_for(browser, origin, variant), origin, password)
        page.goto(f"{origin}/odoo/{HOME}?product={fixture['product']}")
        row = page.locator(f'[data-product="{PRODUCT}"]')
        expect(row.locator(".lp_home_cell").first).to_be_in_viewport()
        reason = row.locator(".o_form_view .lp_home_fact").filter(has_text=REASON).get_by_role("link")
        expect(row.get_by_text("Update failed", exact=True)).to_be_visible()
        expect(row.get_by_text("Still up")).to_be_visible()
        expect(row.get_by_text("Updated ", exact=False).first).to_be_visible()
        row.locator("summary").click()
        expect(row.locator(".o_form_view .lp_home_fact").get_by_text("Needs", exact=False).first).to_be_visible()
        expect(reason).to_have_attribute("href", f"/odoo/launchplane-requests/{fixture['failed']}")
        reason.click()
        expect(page.locator(".o_form_view")).to_contain_text(REASON)
        browser.close()


# The theme brings a color of its own for the open app, so an update of the shared add-ons can win over ours.
def check_dark_menu(origin: str, password: str) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = sign_in(context_for(browser, origin, "dark"), origin, password)
        page.goto(f"{origin}/odoo/{HOME}")
        page.locator("link[href*='assets_web_dark']").first.wait_for(state="attached")
        menu = page.locator(".mk_apps_sidebar_menu > li.active > a")
        ours = menu.evaluate("""(link) => {
            const own = link.appendChild(document.createElement("i"));
            own.style.background = "var(--lp-brand)";
            return getComputedStyle(own).backgroundColor;
        }""")
        expect(menu).to_have_css("background-color", ours)
        browser.close()


def start_screen_tests(browser: Browser, origin: str, password: str, preset: str) -> tuple[Page, list[ConsoleMessage]]:
    # Odoo's test clock stands still in time zones west of UTC.
    context = browser.new_context(viewport=ODOO_TEST_SIZES[preset], has_touch=preset == "mobile", timezone_id="UTC")
    page = sign_in(context, origin, password)
    said: list[ConsoleMessage] = []
    page.on("console", lambda message: said.append(message))
    page.goto(f'{origin}/web/tests?headless&loglevel=2&preset={preset}&timeout=15000&filter="@launchplane/"')
    return page, said


def ends_the_run(message: ConsoleMessage) -> bool:
    # A test file that can't load never reaches a result. Odoo's own runner also stops at an error without [HOOT].
    return bool(re.match(r"\[HOOT\] (Passed|Failed) \d", message.text)) or (message.type == "error" and "[HOOT]" not in message.text)


def check_screen_tests(origin: str, password: str) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        runs = {preset: start_screen_tests(browser, origin, password, preset) for preset in ODOO_TEST_SIZES}
        deadline = time.monotonic() + 180
        problems: list[str] = []
        for preset, (page, said) in runs.items():
            while not (ended := next(filter(ends_the_run, said), None)):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"The {preset} browser tests did not finish:\n" + "\n".join(line.text for line in said[-20:]))
                page.wait_for_timeout(250)
            print(f"{preset}: {ended.text}")  # noqa: T201
            if not re.match(r"\[HOOT\] Passed [1-9]", ended.text):
                problems += [f"{preset}: {ended.text}", *(line.text for line in said if '" failed:' in line.text)]
        browser.close()
    if problems:
        raise RuntimeError("The screens' browser tests need a look:\n" + "\n".join(problems))


def main() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true" or not os.environ.get("COMPOSE_PROJECT_NAME"):
        raise RuntimeError("Run the failed-release browser check on the disposable CI Odoo.")
    command = ["docker", "compose", "-f", str(ODOO / "compose.yaml")]
    address = compose(command, "port", "odoo", "8069", capture=True)
    password = secrets.token_hex()
    name = f"home-release-{uuid4().hex[:12]}"
    source = (
        f"fixture_host = {name!r}\nlogin = {LOGIN!r}\npassword = {password!r}\n"
        f"product_name = {PRODUCT!r}\nreason = {REASON!r}\n{FIXTURE}"
    )
    with serve_reading(command, ODOO / "tls", name, source) as fixture:
        # noinspection HttpUrlsUsage
        origin = f"http://{address}"
        for variant in ("desktop", "ipad", "ipad-wide"):
            check_release_home(origin, password, fixture, variant)
        check_dark_menu(origin, password)
        check_screen_tests(origin, password)


if __name__ == "__main__":
    main()
