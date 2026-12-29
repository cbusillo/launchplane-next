import json
import shlex
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import web_address_of
from tests.bed import (
    ask,
    hold,
    let_go,
    move_lane,
    needs_test_bed,
    odoo_directory,
    odoo_shell,
    on_control,
    on_scratch,
    request_ended,
    request_loop,
    server_answering,
    stopped_executor,
    wait_for,
)
from tests.test_bed_people import rpc, signed_in

# The live sites stay on the pair, which is thrown away.
pytestmark = [needs_test_bed, pytest.mark.isolated_bed(shared_as="planned_releases")]
# Two published versions of one website. The Server header says which one answers.
OLD = "httpd@sha256:968c8b4098fcecb473762b45f6c541a3b2b2cfab2caccb1edbd2cece071ef160"
NEW = "httpd@sha256:0136c2d4462f3b8ecc92bea70efdfef4d06523999ae8d7aa533969dea6db4576"
SAYS = {OLD: "Apache/2.4.66 (Unix)", NEW: "Apache/2.4.67 (Unix)"}

# A live website that Launchplane already released once, with the Client who accepts its next version.
SEED = """
import json
import secrets
from contextlib import closing
from odoo import fields
from launchplane.act import Lanes
from launchplane.instance import LaneBuild, new_generation
from launchplane.product import Product
from launchplane.telling import Witness
from odoo.addons.launchplane.backup_work import ProductionStorage
from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import default_host_record, host_connection

names, build = payload
host_row, plain = default_host_record(env), Product()
people = {}
for name in names:
    password = secrets.token_urlsafe()
    user = env["res.users"].with_context(no_reset_password=True).create({
        "login": name, "name": name, "password": password, "tz": "America/New_York",
        "group_ids": [fields.Command.set(env.ref("launchplane.group_client").ids)],
    })
    product = env["launchplane.product"].create({
        "name": name, "description": {}, "production_use": "live",
        "client_id": user.partner_id.id, "responsible_id": env.ref("base.user_admin").id,
    })
    for lane in ("testing", "production"):
        env["launchplane.lane.registration"].create({"product_id": product.id, "name": lane, "host_id": host_row.id})
    generation = new_generation()
    with closing(host_connection(host_row).connect(process_secrets)) as host:
        proxy = ProductionStorage.for_registration(product).proxy(host)
        target = LaneBuild(product=name, lane="production", build=build, settings_revision=plain.settings_revision)
        moved = Lanes(host, proxy, lambda _name: plain).move(target, generation, 1, Witness(generation=generation, attempt=1))
    assert moved.outcome == "switched", moved
    now = fields.Datetime.now()
    done = {"product": name, "product_id": product.id, "work": "moving", "build": build, "stands": "done", "ended_at": now}
    tested = env["launchplane.request"].create({**done, "lane": "testing", "host_id": host_row.id})
    review = env["launchplane.release.review"].create({
        "product_id": product.id, "client_id": user.partner_id.id, "testing_id": tested.id, "build": build,
        "changes": "The first version", "invited_at": now, "decision": "accept", "decided_by_id": user.id, "decided_at": now,
    })
    env["launchplane.request"].create({
        **done, "lane": "production", "host_id": host_row.id, "generation": generation, "release_verdict": "committed",
        "release_switch_sent": True, "release_review_id": review.id, "release_client_id": user.partner_id.id,
        "accepted_build": build, "accepted_description": plain.model_dump(mode="json"), "invited_at": now, "asked_by_id": user.id,
    })
    people[name] = {"login": name, "password": password, "user": user.id}
env.cr.commit()
print(json.dumps(people))
"""
REVIEW = """
from odoo.addons.launchplane.release_reviews import prepare_review
name, build = payload
product = env["launchplane.product"].search([("name", "=", name)])
print(prepare_review(env, product, build, "A newer version"))
"""


def in_worker(source: str, *payload: object) -> Any:  # noqa: ANN401 whatever the script prints
    said = odoo_shell(f"import json\npayload = json.loads({json.dumps(json.dumps(payload))})\n{source}", executor=True)
    return json.loads(said.strip().splitlines()[-1])


@dataclass
class Site:
    name: str
    account: dict[str, Any]

    @property
    def answers(self) -> str:
        return server_answering(web_address_of(self.name, "production"))

    # Testing gets the version, the Client opens the question and picks the time in the window.
    def accept(self, build: str, at: datetime) -> int:
        status, moved = move_lane(self.name, "testing", build)
        assert status == 200, moved
        question = 2 * in_worker(REVIEW, self.name, build) + 1
        client = signed_in(self.account)
        opened = rpc(client, "launchplane.client.question", "action_agree", [[question]])["result"]
        picked = {"start": "pick", "pick_at": f"{at.astimezone(UTC):%Y-%m-%d %H:%M:%S}"}
        rpc(client, opened["res_model"], "write", [[opened["res_id"]], picked])
        answered = rpc(client, opened["res_model"], "action_send", [[opened["res_id"]]])
        assert "error" not in answered, answered
        waiting = [row for row in ask("/requests")[1]["unfinished"] if row["product"] == self.name]
        assert [(row["lane"], row["stands"]) for row in waiting] == [("production", "waiting")], waiting
        return int(waiting[0]["id"])


def in_a_moment(seconds: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=seconds)


def started_at(request: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(request["attempts"][0]["began_at"])


@contextmanager
def bed_file(name: str) -> Generator[str]:
    path = shlex.quote(f"{odoo_directory()}/holds/{name}")
    on_control(f": > {path} && chmod 666 {path}")
    try:
        yield path
    finally:
        on_control(f"rm -f {path}")


@pytest.fixture(scope="module")
def sites() -> tuple[Site, Site]:
    names = [f"planned-{uuid4().hex[:8]}" for _ in range(2)]
    on_scratch(f"docker pull --quiet {OLD} && docker pull --quiet {NEW}")
    # The worker reads the stand-in for the server's backups when it starts.
    with stopped_executor():
        pass
    people = in_worker(SEED, names, OLD)
    return Site(names[0], people[names[0]]), Site(names[1], people[names[1]])


def test_two_sites_planned_for_the_same_time_both_go_live(sites: tuple[Site, Site]) -> None:
    at = in_a_moment(90)
    releases = {site.name: site.accept(NEW, at) for site in sites}
    assert datetime.now(UTC) < at, "Accepting both took longer than the wait."
    assert [site.answers for site in sites] == [SAYS[OLD]] * 2
    for site in sites:
        ended = request_ended(releases[site.name], seconds=240)
        assert ended["stands"] == "done", ended
        assert started_at(ended) >= at
        assert site.answers == SAYS[NEW]


def test_a_planned_release_waits_for_another_backup_with_the_site_up_and_then_finishes(sites: tuple[Site, Site]) -> None:
    site = sites[0]
    with bed_file("other-backup") as backup, request_loop(lambda: site.answers) as visits:
        number = site.accept(OLD, in_a_moment(15))

        def says_why() -> bool:
            return ask(f"/requests/{number}")[1]["wait_reason"] == OTHER_BACKUP

        wait_for(says_why, seconds=90)
        attempts = len(ask(f"/requests/{number}")[1]["attempts"])
        wait_for(lambda: len(ask(f"/requests/{number}")[1]["attempts"]) > attempts + 1, seconds=120)
        assert ask(f"/requests/{number}")[1]["stands"] == "working"
        assert site.answers == SAYS[NEW]
        on_control(f"rm {backup}")
        ended = request_ended(number, seconds=240)
        assert ended["stands"] == "done", ended
    assert site.answers == SAYS[OLD]
    assert not visits.failures, visits.failures[:5]


def test_a_planned_release_that_fails_leaves_the_earlier_version_up_and_says_so_once(sites: tuple[Site, Site]) -> None:
    site = sites[1]
    with bed_file("discord-notices") as notices, request_loop(lambda: site.answers) as visits:
        number = site.accept(OLD, in_a_moment(15))
        hold(f"refuse.host.start_instance?only={site.name}-production")
        try:
            ended = request_ended(number, seconds=240)
        finally:
            let_go("refuse.host.start_instance")
        assert ended["stands"] == "failed", ended

        def told() -> list[str]:
            return [line for line in on_control(f"cat {notices}").splitlines() if site.name in line]

        wait_for(lambda: bool(told()), seconds=240)
        assert len(told()) == 1, told()
        assert "release failed. The earlier version is still running." in told()[0]
    assert set(visits.answers) == {SAYS[NEW]}
    assert not visits.failures, visits.failures[:5]
