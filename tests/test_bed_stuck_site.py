import json
import os
import secrets
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright

from tests.backup_fixture import on_bed
from tests.bed import (
    CONTROL_SHELL,
    LAUNCHPLANE_URL,
    ask,
    hold,
    kill_held_launchplane,
    let_go,
    move_lane,
    needs_test_bed,
    odoo_directory,
    on_control,
    on_scratch,
    optional_bed_fixture,
    request_ended,
    stopped_executor,
    wait_for,
    wait_until_stopped_at,
)
from tests.bed_old_database import has_file_room, make_old_server, server_id
from tests.bed_setup import prepare_paired_host
from tests.test_bed_planned_release import NEW, OLD, SAYS, SEED, Site, bed_file, in_worker

SECOND = os.getenv("LAUNCHPLANE_SECOND_SHELL", "")
pytestmark = [
    needs_test_bed,
    pytest.mark.isolated_bed(shared_as="stuck_site"),
    optional_bed_fixture(not SECOND, reason="needs a second server for Testing"),
]
PICTURES = os.getenv("LAUNCHPLANE_PICTURES", "")
PLACE_TESTING = """
site, server = payload
host = env["launchplane.host"].with_user(env.ref("base.user_admin")).create({"name": server})
env["launchplane.lane.registration"].search([("product_id.name", "=", site), ("name", "=", "testing")]).host_id = host
env.cr.commit()
print(json.dumps(host.id))
"""
# The practice closes the site with a hotfix, which nobody approved. This shows the window of an approved release.
APPROVE = """
number, approved = payload
review = env["launchplane.request"].browse(number)["release_review_id"]
review.write({"temporary_hotfix": not approved, "decision": "accept" if approved else False})
env.cr.commit()
print(json.dumps(True))
"""
# What the check that alerts the Director last found.
LAST_CHECK = """
[site] = payload
print(json.dumps(env["launchplane.public.check"].search([("product_id.name", "=", site), ("latest", "=", True)]).reason or ""))
"""
DIRECTOR = """
login, password, site = payload
user = env["res.users"].with_context(no_reset_password=True).create({
    "login": login, "name": "Director", "password": password, "tz": "America/New_York",
    "group_ids": [(6, 0, [env.ref("base.group_system").id, env.ref("launchplane.group_director").id])],
})
# Launchplane takes exactly one person for its Director. This pair is thrown away.
params = env["ir.config_parameter"]
params.search([("key", "=", "launchplane.production_admin")]).unlink()
params.create({"key": "launchplane.production_admin", "value": str(user.id)})
# Odoo's welcome tour opens a window, and the site page holds still while one is open.
user.tour_enabled = False
env["res.users.settings"]._find_or_create_for_user(user).dark_mode_device_dependent = True
env["launchplane.product"].search([("name", "=", site)]).label = "Example Shop"
env.cr.commit()
print(json.dumps(env["launchplane.product"].search([("name", "=", site)]).id))
"""
VIEWPORTS: dict[str, tuple[int, int, Literal["light", "dark"]]] = {
    "computer": (1440, 1000, "light"),
    "phone": (390, 844, "light"),
    "dark": (1440, 1000, "dark"),
}
# Browsers give this only to a page behind https, as an installed site is.
RANDOM_KEY = """crypto.randomUUID ??= () => "10000000-1000-4000-8000-100000000000".replace(
    /[018]/g, (digit) => (digit ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (digit / 4)))).toString(16));"""
AGAIN = "Try this update again"


@pytest.fixture(scope="module")
def site() -> Site:
    name = f"stuck-{uuid4().hex[:8]}"
    on_scratch(f"docker pull --quiet {OLD} && docker pull --quiet {NEW}")
    # The worker reads the stand-in for the server's backups when it starts.
    with stopped_executor():
        pass
    made = Site(name, in_worker(SEED, [name], OLD, {"database": {"image": "postgres:18"}})[name])
    prepare_paired_host(
        list(CONTROL_SHELL),
        [SECOND],
        os.environ["LAUNCHPLANE_SECOND_ADDRESS"],
        "testing-server",
        os.environ["LAUNCHPLANE_SECOND_IP"],
    )
    on_bed([SECOND], f"docker pull --quiet {NEW}")
    in_worker(PLACE_TESTING, name, "testing-server")
    return made


@pytest.fixture(scope="module")
def browser() -> Generator[Browser]:
    with sync_playwright() as playwright:
        opened = playwright.chromium.launch()
        yield opened
        opened.close()


class SitePage:
    def __init__(self, browser: Browser, site: Site) -> None:
        self.browser, self.site = browser, site.name
        self.shown: Page | None = None
        self.account = {"login": f"director-{uuid4().hex[:6]}", "password": secrets.token_urlsafe()}
        self.url = f"{LAUNCHPLANE_URL}/odoo/launchplane-products/{in_worker(DIRECTOR, *self.account.values(), site.name)}"

    def open(self, size: str = "computer", *, shows: str = AGAIN) -> Page:
        width, height, scheme = VIEWPORTS[size]
        context = self.browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
        context.add_cookies([{"name": "color_scheme", "value": scheme, "url": LAUNCHPLANE_URL}])
        context.add_init_script(RANDOM_KEY)
        signed_in = context.request.post(
            f"{LAUNCHPLANE_URL}/web/session/authenticate",
            data={"jsonrpc": "2.0", "params": {"db": "launchplane_odoo", **self.account}},
        )
        assert signed_in.json().get("result", {}).get("uid"), "The Director could not sign in."
        page = context.new_page()
        page.goto(self.url, wait_until="domcontentloaded")
        self.shown = page
        expect(page.get_by_text(shows).first).to_be_visible(timeout=60_000)
        return page

    # A failure keeps what the requests, the alerts and the server said, and then what the page showed.
    @contextmanager
    def explained(self) -> Generator[None]:
        try:
            yield
        except Exception:
            if PICTURES:
                folder, number = Path(PICTURES), int(self.url.rpartition("/")[2])
                rows = [row for kind in ask("/requests")[1].values() for row in kind if row["product"] == self.site]
                (folder / "requests.json").write_text(json.dumps([reads(row["id"]) for row in rows], indent=1))
                (folder / "alerts.txt").write_text(on_control(f"cat {odoo_directory()}/holds/discord-notices 2>/dev/null || true"))
                log = on_control(f"cd {odoo_directory()} && docker compose logs --no-color --tail 1500 odoo worker")
                (folder / "odoo.log").write_text(log)
                if (page := self.shown) and not page.is_closed():
                    page.screenshot(path=folder / "unexpected.png")
                    (folder / "unexpected.txt").write_text(page.locator("body").inner_text())
                    shown = ["site_progress", "site_hotfix", "site_hotfix_again", "site_testing", "site_retry"]
                    site = self.call(page, "launchplane.product", "read", [[number], shown], context={"site_reading": number})
                    (folder / "why.json").write_text(json.dumps(site, indent=1))
            raise

    def call(self, page: Page, model: str, method: str, args: list[object], **more: object) -> object:
        params = {"model": model, "method": method, "args": args, "kwargs": more}
        reply = page.request.post(f"{LAUNCHPLANE_URL}/web/dataset/call_kw", data={"jsonrpc": "2.0", "params": params})
        return reply.json()

    def window(self, name: str, says: str) -> None:
        for size in VIEWPORTS:
            page = self.open(size)
            page.get_by_role("button", name=AGAIN).click()
            window = page.get_by_role("dialog")
            expect(window.get_by_text(says)).to_be_visible()
            expect(page.get_by_text("Needs you · Checked")).to_be_visible()
            if PICTURES:
                page.wait_for_timeout(500)
                page.screenshot(path=Path(PICTURES) / f"{name}-{size}.png", animations="disabled")
            window.get_by_role("button", name="Cancel").click()
            page.context.close()

    def picture(self, name: str) -> None:
        for size in VIEWPORTS if PICTURES else ():
            page = self.open(size)
            if size == "dark":
                page.locator("link[href*='assets_web_dark']").first.wait_for(state="attached")
            page.wait_for_timeout(1500)
            page.screenshot(path=Path(PICTURES) / f"{name}-{size}.png", animations="disabled")
            page.context.close()


def database_of(site: Site) -> str:
    return on_scratch(f"docker ps -a --filter name=^/{site.name}-production-database- --format '{{{{.Names}}}}'").split()[0]


def web_of(site: Site) -> str:
    marks = f"--filter label=launchplane.product={site.name} --filter label=launchplane.lane=production"
    [web] = [
        name
        for name in on_scratch(f"docker ps {marks} --format '{{{{.Names}}}}'").split()
        if not name.startswith(f"{site.name}-production-database-")
    ]
    return web


def in_database(database: str, statement: str) -> str:
    return on_scratch(f'docker exec {database} psql -XAt -U postgres -d app -c "{statement}"').strip()


def reads(number: int) -> dict[str, Any]:
    return ask(f"/requests/{number}")[1]


def begun(site: Site, known: set[int]) -> int:
    found: list[int] = []

    def is_there() -> bool:
        waiting = [row for row in ask("/requests")[1]["unfinished"] if (row["product"], row["lane"]) == (site.name, "production")]
        found[:] = [int(row["id"]) for row in waiting if row["id"] not in known]
        return bool(found)

    wait_for(is_there, seconds=60)
    return found[0]


def press_again(page: Page) -> None:
    page.get_by_role("button", name=AGAIN).click()
    page.get_by_role("button", name="Try again", exact=True).click()


def test_a_site_stuck_on_back_soon_takes_its_own_update_again_from_its_page(site: Site, browser: Browser) -> None:
    pages, database = SitePage(browser, site), database_of(site)
    with bed_file("discord-notices") as notices, pages.explained():
        go_through(site, pages, database, notices)


# It belongs on the server of the repaired site above, whose old alert must not come back.
# Production's server is not Testing's here, so the check of production doesn't see the release.
def test_a_release_that_takes_long_sends_no_alert(site: Site, browser: Browser) -> None:
    pages = SitePage(browser, site)
    with bed_file("discord-notices") as notices, pages.explained():
        status, tested = move_lane(site.name, "testing", site.other_build)
        assert status == 200, tested
        held = f"before.proxy.check_instance?only={site.name}-production"
        hold(held)
        try:
            number = start_hotfix(site, pages)
            wait_until_stopped_at(held, 240)
            time.sleep(200)
            assert reads(number)["stands"] == "working"
        finally:
            let_go(held)
        assert request_ended(number, seconds=300)["stands"] == "done"
        assert not alerts(notices)


@pytest.mark.isolated_bed(shared_as="old_database_server")
def test_a_release_replaces_only_an_old_database_server_and_only_after_its_merge(site: Site, browser: Browser) -> None:
    pages, database = SitePage(browser, site), database_of(site)
    in_database(database, "CREATE TABLE carried (word text); INSERT INTO carried VALUES ('before')")

    def release() -> int:
        status, tested = move_lane(site.name, "testing", site.other_build)
        assert status == 200, tested
        return start_hotfix(site, pages)

    def ended_with(number: int, stands: str) -> None:
        ended = request_ended(number, seconds=600)
        assert ended["stands"] == stands, ended
        running = on_scratch(f"docker ps --filter name=^/{site.name}-production-database- --format '{{{{.Names}}}}'").split()
        assert running == [database]
        assert in_database(database, "SELECT word FROM carried") == "before"

    old = make_old_server(on_scratch, database)
    removed = f"after.host.retire_instance?only={database}"
    hold(removed)
    try:
        cut_off = release()
        wait_until_stopped_at(removed, 300)
        assert not on_scratch(f"docker ps -aq --filter name=^/{database}$").strip()
        kill_held_launchplane()
    finally:
        let_go(removed)
    ended_with(cut_off, "done")
    replaced = server_id(on_scratch, database)
    assert replaced != old
    assert has_file_room(on_scratch, database)

    ended_with(release(), "done")
    assert server_id(on_scratch, database) == replaced

    on_scratch("docker tag postgres:18 postgres-by-another-name:18")
    other_image = make_old_server(on_scratch, database, "postgres-by-another-name:18")
    ended_with(release(), "done")
    assert server_id(on_scratch, database) == other_image

    untouched, serves = make_old_server(on_scratch, database, "postgres:18"), site.answers
    refused = f"refuse.host.start_instance?only={site.name}-production"
    hold(refused)
    try:
        ended_with(release(), "failed")
    finally:
        let_go(refused)
    assert server_id(on_scratch, database) == untouched
    assert site.answers == serves


# The bed has another live site that nothing checks, and Launchplane reports that one too.
def alerts(notices: str) -> list[str]:
    return [line for line in on_control(f"cat {notices}").splitlines() if "Example Shop" in line]


def start_hotfix(site: Site, pages: SitePage) -> int:
    live = pages.open(shows="Start hotfix")
    live.get_by_role("button", name="Start hotfix").click()
    window = live.get_by_role("dialog")
    window.get_by_role("textbox").fill("Fix the checkout.")
    window.get_by_role("button", name="Start").click()
    return begun(site, set())


def go_through(site: Site, pages: SitePage, database: str, notices: str) -> None:
    in_database(database, "CREATE TABLE kept (word text); INSERT INTO kept VALUES ('today')")
    status, tested = move_lane(site.name, "testing", NEW)
    assert status == 200, tested
    # The new version can't start this time, and the old one never again, so the site stays closed.
    old = web_of(site)
    hold(f"refuse.host.start_instance?only={site.name}-production")
    try:
        number = start_hotfix(site, pages)
        wait_for(lambda: on_scratch(f"docker inspect --format '{{{{.State.Status}}}}' {old}").strip() == "exited", seconds=120)
        on_scratch(f"echo Broken > /tmp/broken.conf && docker cp /tmp/broken.conf {old}:/usr/local/apache2/conf/httpd.conf")
        wait_for(lambda: reads(number)["next_actor"] == "Director" or reads(number)["stands"] == "failed", seconds=400)
    finally:
        let_go("refuse.host.start_instance")

    page = pages.open()
    expect(page.get_by_role("button", name=AGAIN)).to_be_visible(timeout=30_000)
    expect(page.get_by_text("Needs you", exact=True)).to_be_visible()
    pages.picture("1-closed")
    wait_for(lambda: in_worker(LAST_CHECK, site.name).startswith("Needs you"), seconds=120)
    wait_for(lambda: bool(alerts(notices)), seconds=240)
    found = alerts(notices)
    assert len(found) == 1, found
    assert "Needs you" in found[0] and "Back soon since" in found[0], found
    pages.window("1-window", "before the Client approves it")
    in_worker(APPROVE, number, True)
    pages.window("2-window-approved", "live. Today's data stays.")
    in_worker(APPROVE, number, False)

    # The site's own database came up again, as after a restart of the server.
    on_scratch(f"docker start {database}")
    page = pages.open()
    pages.picture("3-database-runs")

    on_scratch("docker pause launchplane-folder-reader")
    try:
        unread = pages.open()
        press_again(unread)
        expect(unread.get_by_text("Couldn't read the site's storage. Try again.")).to_be_visible(timeout=60_000)
        assert not [row for row in ask("/requests")[1]["unfinished"] if row["product"] == site.name and row["id"] != number]
        if PICTURES:
            unread.screenshot(path=Path(PICTURES) / "4-storage-unread-computer.png")
    finally:
        on_scratch("docker unpause launchplane-folder-reader")

    # Held right after its switch, the second try serves visitors and hasn't ended.
    held = f"before.host.retire_instance?only={old}"
    hold(held)
    try:
        press_again(pages.open())
        second = begun(site, {number})
        wait_until_stopped_at(held, 240)
        wait_for(lambda: any("is back" in each for each in alerts(notices)), seconds=180)
        # Failed releases are reported every 30 seconds. The first try stays silent now, and also once the second is done.
        time.sleep(75)
        assert reads(second)["stands"] == "working"
        assert len(alerts(notices)) == 2, alerts(notices)
    finally:
        let_go(held)
    ended = request_ended(second, seconds=300)
    assert ended["stands"] == "done", ended
    time.sleep(75)
    told = alerts(notices)
    assert len(told) == 2 and "is back" in told[1], told
    assert site.answers == SAYS[NEW]
    assert in_database(database_of(site), "SELECT word FROM kept") == "today"
