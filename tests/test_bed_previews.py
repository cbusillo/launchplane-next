import json
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest

from launchplane.act import SERVER_ROOM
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
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]
READ_ROOM = """
import json
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import lane_host
host = lane_host(env, {product!r}, "testing").connect(process_secrets)
server = host.server_use()
free, _ = host.lane_storage().room([])
lane = {product!r}, "preview-9"
size = server.size_of_preview(lane[0]).memory
copies = sum(host.copies_on_disk(server).values())
print(json.dumps({{"free": server.free_for(lane, {{}}).memory, "preview": size, "disk": free, "copies": copies}}))
"""


def filler(product: str) -> str:
    return f"/srv/launchplane/data/{product}-filler"


@pytest.fixture
def product() -> Iterator[str]:
    name = f"room-{uuid4().hex[:8]}"
    describe_bed_product(name, {})
    try:
        yield name
    finally:
        on_scratch(f"docker rm --force {name}-neighbor >/dev/null 2>&1 || true; rm -f {filler(name)}")
        for lane in ("preview-3", "preview-2", "preview-1", "testing"):
            settle_fixture_lane(name, lane)
            retire(name, lane)


def room(product: str) -> dict[str, int]:
    return json.loads(odoo_shell(READ_ROOM.format(product=product), executor=True).strip().splitlines()[-1])


def ask_lane(product: str, lane: str, what: str, body: dict[str, Any]) -> int:
    status, admitted = ask(f"/lanes/{product}/{lane}/{what}", body)
    assert status == 202, admitted
    return admitted["id"]


def reason_to_wait(request: int, words: str) -> str:
    deadline = time.monotonic() + 60
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _, row = ask(f"/requests/{request}")
        assert row["stands"] in ("waiting", "working"), row
        if row["next_actor"] == SERVER_ROOM and words in str(row["wait_reason"]):
            return row["wait_reason"]
        time.sleep(0.5)
    raise AssertionError(row)


def awake(product: str) -> set[str]:
    label = '{{.Label "launchplane.lane"}}'
    return set(on_scratch(f"docker ps --filter label=launchplane.product={product} --format '{label}'").split())


def test_more_previews_than_fit_share_a_server_with_testing_by_room_and_last_use(
    product: str, record_property: Callable[[str, object], None]
) -> None:
    assert move_lane(product, "testing", WEBSITE_A)[0] == 200
    before = room(product)
    # A neighbor with a promised size takes the rest, so the server fits this Testing site and two of its previews.
    promised = before["free"] - before["preview"] * 5 // 2
    on_scratch(f"docker run -d --name {product}-neighbor --memory {promised} --memory-swap {promised} {WEBSITE_A}")
    record_property("room", before | {"promised": promised})
    assert move_lane(product, "preview-1", WEBSITE_A)[0] == 200

    # No disk: the change waits, names what holds it, and nothing is deleted.
    on_scratch(f"fallocate -l {before['disk'] - before['copies']} {filler(product)}")
    second = ask_lane(product, "preview-2", "move", {"build": WEBSITE_A})
    record_property("disk", reason_to_wait(second, "preview 1"))
    assert awake(product) == {"testing", "preview-1"}
    on_scratch(f"rm {filler(product)}")
    assert request_ended(second)["stands"] == "done"

    # No memory: both were just started, so neither is put to sleep, and Testing still gets its next version.
    third = ask_lane(product, "preview-3", "move", {"build": WEBSITE_A})
    record_property("memory", reason_to_wait(third, "preview 1 and preview 2"))
    assert move_lane(product, "testing", WEBSITE_B)[0] == 200
    assert awake(product) == {"testing", "preview-1", "preview-2"}

    # The older preview has a visitor, so the other one makes room once its own visitors would have left.
    asked = time.monotonic()
    with request_loop(lambda: server_answering(web_address_of(product, "preview-1"))) as visitor:
        assert request_ended(third)["stands"] == "done"
        record_property("seconds until the unused preview made room", round(time.monotonic() - asked))
        assert awake(product) == {"testing", "preview-1", "preview-3"}
        woken = ask_lane(product, "preview-2", "maintenance/end", {})
        record_property("wake", reason_to_wait(woken, "preview 1 and preview 3"))
        assert retire(product, "preview-3")[0] == 200
        closed = time.monotonic()
        assert request_ended(woken)["stands"] == "done"
        record_property("seconds from a closed change to an open preview", round(time.monotonic() - closed))
    assert not visitor.failures and len(set(visitor.answers_in_order())) == 1
    assert awake(product) == {"testing", "preview-1", "preview-2"}
    record_property("room at the end", room(product))
