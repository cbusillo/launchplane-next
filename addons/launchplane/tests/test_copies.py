import os
from datetime import UTC, datetime
from re import escape
from typing import Any, LiteralString, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase
from odoo.tools.misc import file_open

from launchplane.docker_answers import ContainerHostError
from launchplane.instance import SITE_LANE_VARIABLE, TEST_COPY_ONLY
from launchplane.judge import Work
from launchplane.public_check import Outcome
from launchplane.record import Asked, Stands

from .. import home
from ..boundary import mask_history
from ..hosts import HostRecord, host_connection
from ..moves import admit_request
from ..operations import call_operation
from ..reports import LIVE, Product
from ..requests import MoveRequest, records
from . import test_home


class TestCopies(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        client = self.env["res.partner"].create([{"name": "Copied Client"}])
        site = {"name": "copied-site", "production_use": LIVE, "client_id": client.id, "responsible_id": self.env.uid}
        self.product = records(self.env, Product).create([site])
        self.requests = records(self.env, MoveRequest)
        self.host = test_home.TestHome._external_host(cast(test_home.TestHome, self), "live-server")  # pyright: ignore[reportPrivateUsage]
        self.lane = self.env["launchplane.lane.registration"].create(
            [{"product_id": self.product.id, "name": "production", "host_id": self.host.id}]
        )
        self.asked = {"product": "copied-site", "product_id": self.product.id, "lane": "testing", "work": Work.MOVE}

    def _on(self, lane: str) -> None:
        TestCase.enterContext(cast(TestCase, self), patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}))

    def test_a_copy_asks_no_server_and_saves_no_request(self) -> None:
        for lane in ("testing", "preview"):
            with self.subTest(lane=lane), patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
                with cast(TestCase, self).assertRaisesRegex(UserError, escape(TEST_COPY_ONLY)):
                    self.requests.create(self.asked)
                with cast(TestCase, self).assertRaisesRegex(ContainerHostError, escape(TEST_COPY_ONLY)):
                    host_connection(cast(HostRecord, self.host))
                self.assertEqual((self.host["problem"], self.host["checked"]), (TEST_COPY_ONLY, ""))
                self.host.invalidate_recordset()
                reply = call_operation(self.env, "cancel", {"number": 1}, seconds=1)
                self.assertEqual((reply.status, reply.body), (403, {"error": TEST_COPY_ONLY}))
                refused = admit_request(self.env, Asked(product="copied-site", lane="testing", work=Work.REFRESH), "key")
                self.assertEqual((refused.status_code, refused.get_json()), (403, {"error": TEST_COPY_ONLY}))
        self.assertFalse(self.requests.search_count([("product_id", "=", self.product.id)]))

    def test_home_on_a_copy_says_when_each_site_was_last_seen_and_never_calls_one_up(self) -> None:
        check: dict[str, Any] = {
            "product_id": self.product.id,
            "address": "https://copied.example",
            "health_path": "/",
            "latest": True,
            "observed": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
        }
        self.product["public_address"] = check["address"]
        row = self.env["launchplane.public.check"].create([check | {"outcome": Outcome.HEALTHY}])
        self.assertTrue(records(self.env, home.HomeProduct).home_dashboard()["hosts"])
        self._on("testing")
        labels = {Outcome.HEALTHY: "Up when copied", Outcome.DOWN: "Down when copied", Outcome.STUCK: "Not checked"}
        for outcome, word in labels.items():
            row["outcome"] = outcome
            answer = records(self.env, home.HomeProduct).home_dashboard()
            shown = next(each for each in answer["rows"] if each["id"] == self.product.id)
            self.assertTrue(shown["production"]["label"].startswith(word), shown["production"])
            self.assertIsNone(shown["production"]["observed"])
            self.assertFalse(answer["hosts"])
            self.assertIn(answer["copied"], shown["production"]["label"] if word != "Not checked" else answer["copied"])
            self.assertTrue(answer["copied"])

    def test_a_copy_shows_what_its_requests_recorded(self) -> None:
        recorded: dict[str, Any] = {"error": "The candidate did not answer.", "product": "copied-site"}
        row = self.requests.create(self.asked | {"stands": Stands.FAILED, "error": recorded["error"]})
        self.assertNotEqual(mask_history(row, recorded, {}), recorded)
        self._on("preview")
        self.assertEqual(mask_history(row, recorded, {}), recorded)

    def test_cleaning_a_copy_ends_unfinished_work_and_keeps_the_rest(self) -> None:
        unfinished = self.requests.create(self.asked | {"stands": Stands.WORKING, "needs_operator": True, "waiting_for": "Director"})
        attempt = self.env["launchplane.attempt"].create([{"request_id": unfinished.id}])
        ended_at = datetime(2026, 12, 1, tzinfo=UTC).replace(tzinfo=None)
        finished = self.requests.create(self.asked | {"stands": Stands.DONE, "ended_at": ended_at})
        lane = self.env["launchplane.lane.registration"].create([{"product_id": self.product.id, "name": "testing"}])
        ring = self.env["launchplane.assistant.ring"].create([{"lane_id": lane.id, "rung_at": ended_at}])
        self.env["launchplane.release.start"].create([{"product_id": self.product.id, "key": "a value the key check would refuse"}])
        chat = {"ring_id": ring.id, "chat": 1, "message": 1, "who": "Someone", "since": ended_at}
        wait = self.env["launchplane.assistant.wait"].create([chat])
        address = self.env["ir.config_parameter"].sudo().search([("key", "=", "web.base.url")])
        self.assertTrue(address)
        self.env.flush_all()

        with file_open("launchplane/data/neutralize.sql") as cleaning:
            self.env.cr.execute(cast(LiteralString, cleaning.read()))  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()

        self.assertEqual((unfinished.stands, unfinished.needs_operator), (Stands.CANCELLED, False))
        self.assertTrue(attempt["ended_at"])
        self.assertEqual((finished.stands, finished.ended_at), (Stands.DONE, ended_at))
        self.assertFalse(ring.exists() or wait.exists())
        self.assertFalse(address.exists() or self.env["launchplane.release.start"].search_count([]))
