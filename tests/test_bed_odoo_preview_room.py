"""An Odoo preview on a server with room for one copy: two updates that fail, then one that works."""

import json
import shlex
from collections.abc import Callable, Iterator

import pytest

from launchplane.odoo import SERVER
from tests.bed import (
    ask_and_wait,
    needs_test_bed,
    odoo_shell,
    on_control,
    on_scratch,
    read_running,
    remove_product_copies,
)
from tests.bed_fixture import FIELD, FIXTURE, IMAGE, NEW_RUN, OLD_RUN, publish_builds, remove_builds
from tests.bed_odoo import (
    SignedIn,
    describe,
    publisher_directory,
    pull_builds,
    retire_with_its_data,
    seed,
    serve_recorded_git_host,
    stop_recorded_git_host,
)
from tests.website_builds import WEBSITE_A

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]
PRODUCT, LANE = "room-odoo", "preview-1"
BROKEN_RUN = 3
PARTNER = "Written before the updates"
READ_ROOM = f"""
import json
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import lane_host
room = lane_host(env, {PRODUCT!r}, {LANE!r}).connect(process_secrets).room_for_previews()
print(json.dumps({{"free": room.free, "own": room.awake[{PRODUCT!r}, {LANE!r}][0]}}))
"""
REFUSE_THE_FIELD = """
create function refuse_the_field() returns event_trigger language plpgsql as
$$ begin raise exception 'this test lets no table be altered'; end $$;
create event trigger refuse_the_field on ddl_command_start when tag in ('ALTER TABLE') execute function refuse_the_field();
"""


def room() -> dict[str, int]:
    return json.loads(odoo_shell(READ_ROOM, executor=True).strip().splitlines()[-1])


# A failed update can leave its own copy of the data for a while, so the one that serves is named.
def in_database(sql: str) -> None:
    parts = read_running()["instances"]
    [data_set] = [part["data_set"] for part in parts if part["receives_visitors_for"] == f"{LANE}.{PRODUCT}.test"]
    database = f"{PRODUCT}-{LANE}-database-{data_set}"
    on_scratch(f"docker exec -i {database} psql -U postgres -d app -v ON_ERROR_STOP=1 -q", given=sql)


def move(run: int) -> tuple[int, dict[str, object]]:
    return ask_and_wait(f"/lanes/{PRODUCT}/{LANE}/move", {"run": run}, timeout=420)


# Which build answers at the preview's address, and whether the record is there as its own Odoo reads it.
def serving() -> tuple[str, int]:
    site = SignedIn(PRODUCT, LANE)
    fields = site.call("website", "fields_get", [FIELD])
    return "new" if fields else "old", site.call("res.partner", "search_count", [("name", "=", PARTNER)])


@pytest.fixture
def builds() -> Iterator[dict[int, str]]:
    pull_builds()
    made = publish_builds()
    # The old addons with a start that reads a field they do not have, so the site never comes up.
    recipe = f'FROM {IMAGE}:{OLD_RUN}\nUSER root\nRUN sed -i \'s/"name"/"{FIELD}"/\' {SERVER}\nUSER ubuntu\n'
    on_scratch(f"docker build -q --network none -t {IMAGE}:{BROKEN_RUN} -", given=recipe)
    made[BROKEN_RUN] = f"{IMAGE}@{on_scratch(f"docker image inspect -f '{{{{.Id}}}}' {IMAGE}:{BROKEN_RUN}").strip()}"
    on_control(f"cat > {shlex.quote(publisher_directory())}/builds.json", given=json.dumps(made))
    serve_recorded_git_host()
    describe(PRODUCT, FIXTURE)
    try:
        yield made
    finally:
        on_scratch(f"docker rm --force {PRODUCT}-neighbor >/dev/null 2>&1 || true")
        retire_with_its_data(PRODUCT, LANE)
        remove_product_copies(PRODUCT)
        stop_recorded_git_host()
        on_scratch(f"docker image rm --force {IMAGE}:{BROKEN_RUN} >/dev/null 2>&1 || true")
        remove_builds()


def test_an_odoo_preview_updates_in_place_and_keeps_its_old_copy_and_data_when_that_fails(
    builds: dict[int, str], record_property: Callable[[str, object], None]
) -> None:
    move(OLD_RUN)
    seed(PRODUCT, LANE, ["website", "lp_fixture"], build=builds[OLD_RUN])
    status, moved = move(OLD_RUN)
    assert (status, moved["outcome"]) == (200, "switched"), moved
    SignedIn(PRODUCT, LANE).call("res.partner", "create", [{"name": PARTNER}])
    assert serving() == ("old", 1)

    before = room()
    promised = before["free"] - before["own"] // 2
    on_scratch(f"docker run -d --name {PRODUCT}-neighbor --memory {promised} --memory-swap {promised} {WEBSITE_A}")
    after = room()
    record_property("room", {"copy": before["own"], "free": after["free"]})
    assert 0 <= after["free"] < before["own"], "Both copies must not fit."

    in_database(REFUSE_THE_FIELD)
    status, failed = move(NEW_RUN)
    record_property("addon update fails", (status, failed.get("outcome"), failed.get("error")))
    in_database("drop event trigger refuse_the_field; drop function refuse_the_field();")
    assert (status, failed["outcome"]) == (422, "not updated"), failed
    assert serving() == ("old", 1)

    status, failed = move(BROKEN_RUN)
    record_property("site does not start", (status, failed.get("outcome"), failed.get("error")))
    assert status >= 400, failed
    assert serving() == ("old", 1)

    status, moved = move(NEW_RUN)
    record_property("addon update works", (status, moved.get("outcome"), moved.get("error")))
    assert (status, moved["outcome"]) == (200, "switched"), moved
    assert serving() == ("new", 1)
