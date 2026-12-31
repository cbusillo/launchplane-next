import time
from collections.abc import Callable

import pytest
from playwright.sync_api import Browser, Page, expect

from tests.bed import LAUNCHPLANE_URL, ask, move_lane, needs_test_bed, odoo_directory, on_control, on_scratch, request_ended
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


def finished(number: int) -> bool:
    return ask(f"/requests/{number}")[1]["stands"] not in ("waiting", "working")


def test_go_back_from_home_returns_the_earlier_version_with_todays_data() -> None:
    from tests.bed import odoo_shell

    folder = odoo_directory()
    said: list[str] = []

    def run(command: str) -> str:
        return on_control(f"cd {folder} && {command}", timeout=900)

    def write(words: str) -> None:
        odoo_shell(
            f"""env["ir.config_parameter"].set_str("launchplane.drill", {words!r})
env["ir.attachment"].search([("name", "=", "drill")]).unlink()
env["ir.attachment"].create({{"name": "drill", "raw": {words!r}.encode()}})
env.cr.commit()"""
        )

    def read() -> list[str]:
        shown = odoo_shell(
            """print("READ", env["ir.config_parameter"].get_str("launchplane.drill"),
bytes(env["ir.attachment"].search([("name", "=", "drill")]).raw).decode(), sep="|")"""
        )
        return shown.rpartition("READ|")[2].strip().split("|")

    def images() -> list[str]:
        return run("docker compose ps -q odoo worker | xargs docker inspect --format '{{.Image}}'").split()

    def upgrade(argument: str) -> str:
        return run(f"out=$(./upgrade-offline {argument} 2>&1); code=$?; printf '%s\\n' \"$out\" | tail -n 7; echo exit=$code; ls offline-backups")

    run(f"docker tag {images()[0]} drill-base:1")
    build = "docker build -q - <<'FILE'\nFROM drill-base:1" + "\nUSER root\nRUN {}\nUSER ubuntu\nFILE"
    good = run(build.format("touch /opt/good")).strip()
    addon = "/opt/project/addons/launchplane"
    broken = run(
        build.format(
            f"mkdir -p {addon}/upgrades/20.0.99.0.0 && sed -i 's/\"version\": .*/\"version\": \"20.0.99.0.0\",/' {addon}/__manifest__.py && "
            "printf 'def migrate(cr, version):\\n    cr.execute(\"DELETE FROM ir_attachment\")\\n    cr.commit()\\n    raise SystemExit(1)\\n'"
            f" > {addon}/upgrades/20.0.99.0.0/post-drill.py"
        )
    ).strip()
    write("before the good upgrade")
    said.append(upgrade(f"--new {good}"))
    said.append(f"good: {images() == [good] * 2} {read()}")
    write("before the broken upgrade")
    said.append(upgrade(f"--new {broken}"))
    said.append(upgrade(f"--new {good}"))
    said.append(upgrade("--restore"))
    said.append(f"restored: {images() == [good] * 2} {read()}")
    raise RuntimeError("PROOF\n" + "\n".join(said))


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
    watch(lambda: is_up() and "first version" not in live.inner_text(), 120)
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
    said = watch(lambda: finished(back), 400) | watch(lambda: is_up() and "first version" in live.inner_text(), 120)
    assert not [line for line in said if "No earlier version" in line], said
    assert request_ended(back)["stands"] == "done"
    assert site.answers == SAYS[OLD]
    assert in_database(running_database(site), "SELECT string_agg(word, ' ' ORDER BY word) FROM kept") == "after before"
    assert not loads, "Home had to be loaded again."
