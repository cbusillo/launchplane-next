import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Browser, Page, Request, expect

from tests.bed import (
    LAUNCHPLANE_URL,
    ask,
    move_lane,
    needs_test_bed,
    odoo_directory,
    on_control,
    on_scratch,
    request_ended,
    wait_for,
)
from tests.test_bed_planned_release import NEW, OLD, SAYS, Site, in_worker
from tests.test_bed_stuck_site import DIRECTOR, PICTURES, RANDOM_KEY, SECOND, begun, in_database, optional_bed_fixture, web_of
from tests.test_bed_stuck_site import browser as browser
from tests.test_bed_stuck_site import site as site

pytestmark = [
    needs_test_bed,
    pytest.mark.isolated_bed(shared_as="home_go_back"),
    optional_bed_fixture(not SECOND, reason="needs a second server for Testing"),
]
SHOP = "Example Shop"
# Production has no default server. The setting names one, so another name for this pair's server takes that role away.
OWN_SERVER = """
[name] = payload
env.cr.execute("UPDATE launchplane_host SET name = %s WHERE name = 'paired-scratch' RETURNING id", [name])
[[number]] = env.cr.fetchall()
env.cr.commit()
print(json.dumps(number))
"""


class Home:
    def __init__(self, browser: Browser, site: Site) -> None:
        account = {"login": f"director-{uuid4().hex[:6]}", "password": secrets.token_urlsafe()}
        in_worker(DIRECTOR, *account.values(), site.name)
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, timezone_id="America/New_York")
        context.add_init_script(RANDOM_KEY)
        params = {"db": "launchplane_odoo", **account}
        signed_in = context.request.post(f"{LAUNCHPLANE_URL}/web/session/authenticate", data={"jsonrpc": "2.0", "params": params})
        assert signed_in.json().get("result", {}).get("uid"), "The Director could not sign in."
        self.page: Page = context.new_page()
        self.said: list[str] = []
        self.began = time.monotonic()
        self.page.on("pageerror", lambda error: self.note(f"PAGE ERROR {error}"))
        self.loads = 0
        self.page.on("request", self.count_loads)
        self.page.goto(f"{LAUNCHPLANE_URL}/odoo/launchplane-home", wait_until="domcontentloaded")
        self.row = self.page.locator(f'details[data-product="{SHOP}"]')
        self.live = self.row.locator('[data-column="Live site"]')

    def count_loads(self, request: Request) -> None:
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            self.loads += 1
            self.note(f"PAGE LOAD {request.url}")

    def note(self, line: str) -> None:
        self.said.append(f"{time.monotonic() - self.began:6.1f} s  {line}")

    def watch(self, reached: Callable[[], bool], seconds: float) -> None:
        last = ""
        until = time.monotonic() + seconds
        while True:
            parts = [
                self.live.inner_text(),
                *self.row.locator(".lp_home_box:visible, [name=site_release_line]:visible").all_inner_texts(),
            ]
            shown = " | ".join(" ".join(part.split()) for part in parts)
            if shown != last:
                self.note(shown)
                last = shown
            if reached():
                return
            assert time.monotonic() < until, f"Home did not get there in {seconds} s. It said: {self.said[-12:]}"
            self.page.wait_for_timeout(500)

    def is_up(self) -> bool:
        return self.live.locator(".bg-success").count() == 1

    def picture(self, name: str) -> None:
        if PICTURES:
            self.page.screenshot(path=Path(PICTURES) / f"home-{name}.png", animations="disabled", full_page=True)

    def open(self) -> None:
        if self.row.get_attribute("open") is None:
            self.row.locator("summary").click(position={"x": 150, "y": 50})
        expect(self.row.locator(".o_form_view")).to_be_visible(timeout=30_000)


def running_database(site: Site) -> str:
    [name] = on_scratch(f"docker ps --filter name=^/{site.name}-production-database- --format '{{{{.Names}}}}'").split()
    return name


def visitors_get(site: Site) -> str:
    try:
        return site.answers
    except Exception as error:  # noqa: BLE001 any failure is what a visitor would meet
        return f"nothing ({type(error).__name__})"


def test_go_back_from_home_returns_the_earlier_version_with_todays_data(site: Site, browser: Browser) -> None:
    give_the_site_its_own_server()
    home = Home(browser, site)
    try:
        go_back(site, home)
    except Exception:
        home.picture("unexpected")
        if PICTURES:
            (Path(PICTURES) / "home-unexpected.txt").write_text(home.page.locator("body").inner_text())
            log = on_control(f"cd {odoo_directory()} && docker compose logs --no-color --tail 500 odoo worker")
            (Path(PICTURES) / "odoo.log").write_text(log)
        raise
    finally:
        if PICTURES:
            (Path(PICTURES) / "home-said.txt").write_text("\n".join(home.said) + "\n")


def give_the_site_its_own_server() -> None:
    folder = f"{odoo_directory()}/tls/hosts"
    on_control(f"cp -a {folder}/paired-scratch {folder}/shop-server")
    in_worker(OWN_SERVER, "shop-server")


def go_back(site: Site, home: Home) -> None:
    page, row = home.page, home.row
    in_database(running_database(site), "CREATE TABLE kept (word text); INSERT INTO kept VALUES ('before the update')")
    status, tested = move_lane(site.name, "testing", NEW)
    assert status == 200, tested
    # No update yet, so its server has never backed it up.
    home.watch(lambda: "No backup" in home.live.inner_text(), 120)
    home.open()
    home.picture("0-before")
    loads = home.loads
    home.note("--- update from the open row")
    row.get_by_role("button", name="Start hotfix").click(timeout=60_000)
    window = page.get_by_role("dialog")
    window.get_by_role("textbox").fill("Fix the checkout.")
    window.get_by_role("button", name="Start").click()
    update = begun(site, set())
    home.watch(lambda: ask(f"/requests/{update}")[1]["stands"] not in ("waiting", "working"), 400)
    ended = request_ended(update, seconds=60)
    assert ended["stands"] == "done", ended
    assert site.answers == SAYS[NEW]
    home.watch(home.is_up, 120)
    in_database(running_database(site), "INSERT INTO kept VALUES ('after the update')")

    home.open()
    backed_up = row.get_by_text(re.compile(r"Backed up today at \d+:\d\d [AP]M"))
    expect(backed_up).to_be_visible(timeout=90_000)
    said = backed_up.inner_text()
    home.note(f"backup line: {said}; the update began {ended['attempts'][0]['began_at']}")
    eastern = ZoneInfo("America/New_York")
    began = datetime.fromisoformat(ended["attempts"][0]["began_at"]).astimezone(eastern).replace(second=0, microsecond=0)
    clock = datetime.strptime(said.rsplit(" at ", 1)[1], "%I:%M %p").time()  # noqa: DTZ007 only the clock is read
    taken = datetime.combine(began.date(), clock, eastern)
    assert began <= taken <= began + timedelta(minutes=5), said
    home.picture("1-updated")

    web = web_of(site)
    home.note("--- the new version breaks")
    # Its web part runs, but nothing listens where visitors come in. They get an error page.
    config = "/usr/local/apache2/conf/httpd.conf"
    on_scratch(f"docker exec {web} sed -i 's/^Listen 80$/Listen 8081/' {config} && docker restart {web} >/dev/null")
    wait_for(lambda: visitors_get(site) != SAYS[NEW], seconds=30)
    state = on_scratch(f"docker inspect --format '{{{{.State.Status}}}}' {web}").strip()
    home.note(f"visitors get: {visitors_get(site)}; the web part is {state}")
    home.watch(lambda: "Down" in home.live.inner_text(), 180)
    home.open()
    seen = len(home.said)
    until = time.monotonic() + 45
    home.watch(lambda: time.monotonic() > until, 60)
    assert all("Down No answer" in line for line in home.said[seen:]), home.said[seen:]
    assert row.get_attribute("data-place") == "0", "A down site leads the page."
    lead = row.locator(".lp_home_box .lp_home_fact").first
    assert lead.get_attribute("data-tone") == "danger", lead.inner_text()
    press = row.get_by_role("button", name="Go back")
    expect(press).to_be_visible(timeout=90_000)
    expect(row.get_by_text("An earlier version is ready.")).to_be_visible()
    home.picture("2-down")

    home.note("--- Go back, then Cancel, then Go back")
    press.click()
    window = page.get_by_role("dialog")
    expect(window.get_by_text("Today's data stays.")).to_be_visible()
    home.note(f"window: {' '.join(window.inner_text().split())}")
    page.wait_for_timeout(500)
    home.picture("3-window")
    window.get_by_role("button", name="Cancel").click()
    assert not [each for each in ask("/requests")[1]["unfinished"] if each["product"] == site.name], "Cancel started something."
    press.click()
    page.get_by_role("dialog").get_by_role("button", name="Go back").click()
    back = begun(site, {update})
    pressed = len(home.said)
    page.wait_for_timeout(3000)
    home.picture("4-going-back")
    home.watch(lambda: ask(f"/requests/{back}")[1]["stands"] not in ("waiting", "working"), 400)
    ended = request_ended(back, seconds=60)
    home.note(f"request ended {ended['stands']}; visitors get: {visitors_get(site)}")
    assert ended["stands"] == "done", ended
    home.watch(home.is_up, 120)
    home.picture("5-back")

    assert home.loads == loads, home.said
    assert not [line for line in home.said[pressed:] if "No earlier version" in line], home.said[pressed:]
    assert site.answers == SAYS[OLD]
    words = in_database(running_database(site), "SELECT string_agg(word, ', ' ORDER BY word) FROM kept")
    home.note(f"data now: {words}")
    assert words == "after the update, before the update"
    assert "first version" in home.live.inner_text().lower(), home.live.inner_text()
    assert not [line for line in home.said if "PAGE ERROR" in line], home.said
