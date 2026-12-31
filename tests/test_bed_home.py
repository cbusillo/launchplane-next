import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial

import pytest
from playwright.sync_api import Browser, Page, expect

from launchplane.docker_answers import NO_PRIVATE_NETWORK
from launchplane.updating import COPY_REFUSED
from tests.bed import (
    LAUNCHPLANE_URL,
    ask,
    hold,
    let_go,
    move_lane,
    needs_test_bed,
    odoo_directory,
    on_control,
    on_scratch,
    request_ended,
    request_loop,
)
from tests.test_bed_planned_release import NEW, OLD, SAYS, Site, in_worker
from tests.test_bed_stuck_site import SECOND, SitePage, begun, in_database, optional_bed_fixture, web_of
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
env.cr.execute("UPDATE launchplane_host SET name = %s WHERE name = 'paired-scratch'", [name])
env.cr.commit()
print(json.dumps(name))
"""


def running_database(site: Site) -> str:
    [name] = on_scratch(f"docker ps --filter name=^/{site.name}-production-database- --format '{{{{.Names}}}}'").split()
    return name


@contextmanager
def no_free_networks() -> Generator[None]:
    on_scratch("n=0; while docker network create full-$n >/dev/null 2>&1; do n=$((n+1)); done")
    try:
        yield
    finally:
        on_scratch("docker network ls --quiet --filter name=^full- | xargs -r docker network rm")


@contextmanager
def refused_part(site: Site, part: str) -> Generator[None]:
    hold(f"refuse.host.{part}?only={site.name}")
    try:
        yield
    finally:
        let_go(f"refuse.host.{part}")


def finished(number: int) -> bool:
    return ask(f"/requests/{number}")[1]["stands"] not in ("waiting", "working")


def test_go_back_from_home_returns_the_earlier_version_with_todays_data(site: Site, browser: Browser) -> None:
    servers = f"{odoo_directory()}/tls/hosts"
    on_control(f"cp -a {servers}/paired-scratch {servers}/shop-server")
    in_worker(OWN_SERVER, "shop-server")
    in_database(running_database(site), "CREATE TABLE kept (word text); INSERT INTO kept VALUES ('before')")
    status, tested = move_lane(site.name, "testing", NEW)
    assert status == 200, tested
    pages = SitePage(browser, site)
    with pages.explained():
        go_back(site, pages.open(shows=SHOP))


# One Home tab from beginning to end, as someone leaves it open.
def go_back(site: Site, page: Page) -> None:
    page.goto(f"{LAUNCHPLANE_URL}/odoo/launchplane-home")
    row = page.locator(f'details[data-product="{SHOP}"]')
    live = row.locator('[data-column="Live site"]')
    window = page.get_by_role("dialog")
    # No update yet, so its server has never backed it up.
    expect(live).to_contain_text("No backup", timeout=120_000)
    loads: list[str] = []
    page.on(
        "request", lambda sent: loads.append(sent.url) if sent.is_navigation_request() and sent.frame == page.main_frame else None
    )

    def watch(reached: Callable[[], bool], seconds: float) -> set[str]:
        said: set[str] = set()
        ends = time.monotonic() + seconds
        while not reached():
            assert time.monotonic() < ends, f"Home did not get there in {seconds} s. It said: {said}"
            said.add(" ".join(row.inner_text().split()))
            page.wait_for_timeout(500)
        return said

    def is_up() -> bool:
        return live.locator(".bg-success").count() == 1

    # The opened row names the version that runs.
    def running() -> str:
        return " ".join(row.locator(".o_kanban_record").filter(has_text="Running now").all_inner_texts())

    def open_row() -> None:
        if row.get_attribute("open") is None:
            row.locator("summary").click(position={"x": 150, "y": 50})

    open_row()
    row.get_by_role("button", name="Start hotfix").click(timeout=60_000)
    window.get_by_role("textbox").fill("Fix the checkout.")
    window.get_by_role("button", name="Start").click()
    update = begun(site, set())
    watch(lambda: finished(update), 400)
    ended = request_ended(update)
    assert (ended["stands"], site.answers) == ("done", SAYS[NEW]), ended
    watch(lambda: is_up() and running() != "" and "first version" not in running(), 120)
    # Nothing else could have backed it up since.
    expect(row.get_by_text("Backed up ")).to_be_visible(timeout=90_000)
    in_database(running_database(site), "INSERT INTO kept VALUES ('after')")

    # Its web part runs, but nothing listens where visitors come in. They get an error page.
    web, config = web_of(site), "/usr/local/apache2/conf/httpd.conf"
    on_scratch(f"docker exec {web} sed -i 's/^Listen 80$/Listen 8081/' {config} && docker restart {web} >/dev/null")
    watch(lambda: "Down" in live.inner_text(), 180)
    open_row()
    press = row.get_by_role("button", name="Go back")
    expect(press).to_be_visible(timeout=90_000)
    until = time.monotonic() + 45
    assert all("Down No answer" in said for said in watch(lambda: time.monotonic() > until, 60)), "A broken site stays red."
    expect(row.locator(".lp_home_box .lp_home_fact").first).to_have_attribute("data-tone", "danger")

    press.click()
    expect(window.get_by_text("Today's data stays.")).to_be_visible(timeout=60_000)
    window.get_by_role("button", name="Go back").click()
    back = begun(site, {update})
    said = watch(lambda: finished(back), 400) | watch(lambda: is_up() and "Went back" in running(), 120)
    assert not [line for line in said if "No earlier version" in line], said
    assert request_ended(back)["stands"] == "done"
    assert site.answers == SAYS[OLD]
    assert in_database(running_database(site), "SELECT string_agg(word, ' ' ORDER BY word) FROM kept") == "after before"

    # A server without a free network turns the next update away while the site is still open. When it refuses a part of
    # the copy after the site closed, the version that ran opens again by itself.
    known = {update, back}
    for turned_away, why, closes in (
        (no_free_networks(), NO_PRIVATE_NETWORK, False),
        (refused_part(site, "create_data_set_network"), COPY_REFUSED, True),
        (refused_part(site, "create_database"), COPY_REFUSED, True),
    ):
        open_row()
        row.get_by_role("button", name="Start hotfix").click(timeout=60_000)
        window.get_by_role("textbox").fill("Fix the checkout again.")
        with turned_away, request_loop(lambda: site.answers) as visits:
            window.get_by_role("button", name="Start").click()
            refused = begun(site, known)
            watch(partial(finished, refused), 300)
        known.add(refused)
        ended = request_ended(refused)
        assert ended["stands"] == "failed", ended
        assert why in ended["error"], ended
        assert (set(visits.answers), site.answers) == ({SAYS[OLD]}, SAYS[OLD])
        assert bool(visits.failures) is closes, visits.failures
        assert visits.longest_outage < 120, "The version that ran opens again within two minutes."
        watch(is_up, 120)
        open_row()
        expect(row).to_contain_text(why, timeout=60_000)
    assert not loads, "Home had to be loaded again."
