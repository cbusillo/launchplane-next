import json
import shlex
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest

from launchplane.instance import web_address_of
from tests.bed import (
    ask,
    describe_bed_product,
    move_lane,
    needs_test_bed,
    odoo_shell,
    on_scratch,
    request_ended,
    request_loop,
    retire,
    server_answering,
    settle_fixture_lane,
)
from tests.website_builds import WEBSITE_A, WEBSITE_B, website_without_listener

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]
ROOM_WAIT = "Waiting for room on the server."
# Each site really holds this much, so the proxy and the back soon page cannot tip the balance.
SITE_MEMORY = "256m"
HOLD_MEMORY = f"{{ head -c {SITE_MEMORY} /dev/zero; sleep infinity; }} | tail -c {SITE_MEMORY} > /dev/null &"
READ_ROOM = """
import json
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import lane_host
host = lane_host(env, {product!r}, "testing").connect(process_secrets)
room = host.room_for_previews()
print(json.dumps({{"free": room.free, "preview": room.sites[{product!r}, "testing"], "full": host.lane_storage().is_nearly_full()}}))
"""


@pytest.fixture
def product() -> Iterator[str]:
    name = f"room-{uuid4().hex[:8]}"
    describe_bed_product(name, {})
    try:
        yield name
    finally:
        on_scratch(f"docker rm --force {name}-neighbor >/dev/null 2>&1 || true")
        for lane in ("preview-3", "preview-2", "preview-1", "testing"):
            settle_fixture_lane(name, lane)
            retire(name, lane)


def heavy(website: str) -> str:
    image = f"{website}-heavy"
    script = "/docker-entrypoint.d/90-hold-memory.sh"
    recipe = f"FROM {website}\nRUN echo {shlex.quote(HOLD_MEMORY)} > {script} && chmod +x {script}\n"
    on_scratch(f"docker image inspect {image} >/dev/null 2>&1 || docker build -q -t {image} -", given=recipe)
    return image


def room(product: str) -> dict[str, int]:
    return json.loads(odoo_shell(READ_ROOM.format(product=product), executor=True).strip().splitlines()[-1])


def ask_lane(product: str, lane: str, what: str, body: dict[str, Any]) -> int:
    status, admitted = ask(f"/lanes/{product}/{lane}/{what}", body)
    assert status == 202, admitted
    return admitted["id"]


def waits_for_room(request: int) -> None:
    deadline = time.monotonic() + 60
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _, row = ask(f"/requests/{request}")
        assert row["stands"] in ("waiting", "working"), row
        if row["error"] == ROOM_WAIT:
            return
        time.sleep(0.5)
    raise AssertionError(row)


def awake(product: str) -> set[str]:
    label = '{{.Label "launchplane.lane"}}'
    return set(on_scratch(f"docker ps --filter label=launchplane.product={product} --format '{label}'").split())


def expect_done(ended: tuple[int, dict[str, Any]]) -> None:
    status, answer = ended
    assert status == 200, answer


def test_more_previews_than_fit_share_a_server_with_testing_by_room_and_last_use(
    product: str, record_property: Callable[[str, object], None]
) -> None:
    first, second = heavy(WEBSITE_A), heavy(WEBSITE_B)
    expect_done(move_lane(product, "testing", first))
    before = room(product)
    # A neighbor with a promised size takes the rest, so the server fits this Testing site and two of its previews.
    promised = before["free"] - before["preview"] * 5 // 2
    on_scratch(f"docker run -d --name {product}-neighbor --memory {promised} --memory-swap {promised} {WEBSITE_A}")
    record_property("room", before | {"promised": promised})
    expect_done(move_lane(product, "preview-1", first))

    expect_done(move_lane(product, "preview-2", first))

    # No memory: both were just started, so neither is put to sleep, and Testing still gets its next version.
    third = ask_lane(product, "preview-3", "move", {"build": first})
    waits_for_room(third)
    expect_done(move_lane(product, "testing", second))
    assert awake(product) == {"testing", "preview-1", "preview-2"}

    # The older preview has a visitor, so the other one makes room once its own visitors would have left.
    asked = time.monotonic()
    with request_loop(lambda: server_answering(web_address_of(product, "preview-1"))) as visitor:
        ended = request_ended(third)
        assert ended["stands"] == "done", ended
        record_property("seconds until the unused preview made room", round(time.monotonic() - asked))
        assert awake(product) == {"testing", "preview-1", "preview-3"}
        woken = ask_lane(product, "preview-2", "maintenance/end", {})
        waits_for_room(woken)
        expect_done(retire(product, "preview-3"))
        closed = time.monotonic()
        ended = request_ended(woken)
        assert ended["stands"] == "done", ended
        record_property("seconds from a closed change to an open preview", round(time.monotonic() - closed))
    assert not visitor.failures and len(set(visitor.answers_in_order())) == 1
    assert awake(product) == {"testing", "preview-1", "preview-2"}
    record_property("room with two previews", room(product))

    # With room for one copy, the old one stops before the new one starts.
    expect_done(retire(product, "preview-1"))
    promised += before["preview"]
    on_scratch(f"docker update --memory {promised} --memory-swap {promised} {product}-neighbor")
    assert 0 <= room(product)["free"] < before["preview"]
    updated = time.monotonic()
    expect_done(move_lane(product, "preview-2", second))
    record_property("seconds to update where one copy fits", round(time.monotonic() - updated))
    # The one before it comes back after a version that fails its check, and after one that Docker cannot start.
    status, failed = move_lane(product, "preview-2", website_without_listener())
    assert (status, failed.get("outcome")) == (422, "check failed"), failed
    assert awake(product) == {"testing", "preview-2"}
    unstartable = f"{WEBSITE_A}-unstartable"
    on_scratch(f"docker build -q --network none -t {unstartable} -", given=f'FROM {WEBSITE_A}\nENTRYPOINT ["/missing"]\n')
    status, failed = move_lane(product, "preview-2", unstartable)
    assert status >= 400, failed
    assert server_answering(web_address_of(product, "preview-2")) == server_answering(web_address_of(product, "testing"))
    assert awake(product) == {"testing", "preview-2"}
    record_property("room at the end", room(product))
