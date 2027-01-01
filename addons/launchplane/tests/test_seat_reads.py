from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.tests import HttpCase

from launchplane.act import Work
from launchplane.record import COMMAND_HISTORY_PREFIX, Stands
from launchplane.secret_boundary import JsonValue

from .. import boundary, inventory, requests, seat_reads
from ..home import PublicCheck
from ..preview_idle import PreviewReading
from ..reports import LIVE
from ..requests import MoveRequest, records
from ..seat_reads import ABOUT_SETTINGS, NOT_CHECKED, NOTHING_HERE, UNKNOWN
from .test_assistant_waits import AssistantCase
from .test_home import TestHome
from .test_seats import api_key


def unfiltered(_row: MoveRequest, body: dict[str, JsonValue], _checks: object) -> dict[str, JsonValue]:
    return body


class TestSeatReads(AssistantCase):
    def setUp(self) -> None:
        super().setUp()
        cast(TestCase, self).addCleanup(patch.stopall)
        patch.object(requests, "executor_running", return_value=True).start()
        self.reading = patch.object(seat_reads, "read_preview", return_value=PreviewReading("")).start()

    def _get(self, path: str, seat: models.BaseModel | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {api_key(seat or self.seat)}"}
        response = cast(HttpCase, self).url_open(f"/lanes{path}", headers=headers)  # pyright: ignore[reportUnknownMemberType]
        return response.status_code, response.json()

    def _read(self, path: str, seat: models.BaseModel | None = None) -> dict[str, Any]:
        status, body = self._get(path, seat)
        self.assertEqual(status, HTTPStatus.OK, body)
        return body

    def _request(self, lane: str = "preview-12", **values: object) -> MoveRequest:
        asked = {
            "product": "bikes",
            "product_id": self.bikes.id,
            "lane": lane,
            "work": Work.MOVE,
            "run": "7",
            "build": "image@sha256:1",
        }
        return records(self.env, MoveRequest).create([asked | {"stands": Stands.FAILED} | values])

    def _change(self, reading: PreviewReading) -> dict[str, Any]:
        self.reading.return_value = reading
        return self._read("/bikes/changes/12")

    def test_another_seats_product_and_one_that_does_not_exist_get_the_same_refusal(self) -> None:
        number = self._request().id
        for rest in ("", "/changes/12", f"/requests/{number}"):
            with self.subTest(rest=rest):
                self._read(f"/bikes{rest}")
                refused = self._get(f"/bikes{rest}", self.boats_seat)
                self.assertEqual(refused[0], HTTPStatus.FORBIDDEN)
                self.assertEqual(self._get(f"/no-such-site{rest}", self.boats_seat), refused)
        self.assertEqual(self._get(f"/boats/requests/{number}", self.boats_seat)[0], HTTPStatus.NOT_FOUND)

    def test_a_seat_finds_only_its_own_products_and_which_of_them_waits_for_an_agent(self) -> None:
        self.assertEqual(self._read("")["products"], [{"product": "bikes", "waits_for_agent": False}])
        self._request("testing", stands=Stands.WORKING, saved_error="Help.", waiting_for="Control administrator")
        self.assertEqual(self._read("")["products"], [{"product": "bikes", "waits_for_agent": True}])
        self.assertEqual(self._read("", self.boats_seat)["products"], [{"product": "boats", "waits_for_agent": False}])

    def test_one_server_that_answers_says_nothing_about_a_lane_on_another(self) -> None:
        up, down = (TestHome._external_host(cast(TestHome, self), name) for name in ("up", "down"))  # pyright: ignore[reportPrivateUsage]
        self.testing["host_id"], self.preview["host_id"] = up, down
        empty = inventory.read_hosts(self.env, set())

        def read(_env: object, _products: object, host: models.BaseModel) -> inventory.Snapshot:
            if host == down:
                raise inventory.InventoryUnavailable
            return empty

        def connect(host: models.BaseModel) -> models.BaseModel:
            return host

        with (
            patch.object(inventory, "inventory_hosts", return_value=[up, down]),
            patch.object(seat_reads, "host_connection", side_effect=connect),
            patch.object(inventory, "read_from_host", side_effect=read),
        ):
            body = self._read("/bikes")
        lanes = {lane["lane"]: lane for lane in body["lanes"]}
        self.assertEqual(body["unread_servers"], 1)
        self.assertNotIn("Healthy", {lane["state"] for lane in body["lanes"]})
        self.assertEqual((lanes["preview-12"]["state"], lanes["preview-12"]["version"]), (UNKNOWN, UNKNOWN))
        self.assertEqual(lanes["testing"]["version"], UNKNOWN, "An answer without the lane doesn't say what runs there.")

    def test_a_live_site_that_another_tool_runs_says_so_beside_its_health(self) -> None:
        self.boats.write({"production_use": LIVE, "public_address": "https://boats.example"})
        self.assertFalse(self._read("/boats", self.boats_seat)["live_site_runs_here"])
        now = datetime.now(UTC).replace(tzinfo=None)
        seen = {"product_id": self.boats.id, "address": "https://boats.example", "health_path": "/", "outcome": "Healthy"}
        records(self.env, PublicCheck).create([seen | {"observed": now, "checked": now, "latest": True}])
        body = self._read("/boats", self.boats_seat)
        live = next(lane for lane in body["lanes"] if lane["lane"] == "production")
        self.assertEqual((live["state"], body["live_site_runs_here"]), ("Healthy", False))

    def test_a_text_about_settings_is_left_out_whatever_the_setting_is_called(self) -> None:
        plain = "The page did not open."
        cases = {
            "Testing setting us changed. Check its test value.": ABOUT_SETTINGS,
            "Credential file billing-old could not be read.": ABOUT_SETTINGS,
            "The value of SHOP_MODE is missing.": ABOUT_SETTINGS,
            f"{plain}{COMMAND_HISTORY_PREFIX}one ran with us.": plain,
        }
        for error, shown in cases.items():
            row = self._request(saved_error=error)
            with self.subTest(error=error), patch.object(boundary, "mask_history", unfiltered):
                self.assertEqual(self._read(f"/bikes/requests/{row.id}")["error"], shown)

    def test_no_read_passes_on_a_text_that_was_not_checked_for_secrets(self) -> None:
        private = "the-hidden-part"
        row = self._request("testing", stands=Stands.WORKING, saved_error=private, needs_operator=True, waiting_for="Director")
        failed = self._request(saved_error=private)
        product = self._read("/bikes")
        self.assertIn(row.id, [lane["request"]["request"] for lane in product["lanes"] if lane["request"]])
        change, request = self._change(PreviewReading("")), self._read(f"/bikes/requests/{failed.id}")
        self.assertEqual((change["request"]["error"], request["error"]), (NOT_CHECKED, NOT_CHECKED))
        for body in (product, change, request):
            self.assertNotIn(private, str(body))

    def test_a_preview_is_called_missing_only_when_launchplane_knows_it(self) -> None:
        unread, silent = PreviewReading(None), PreviewReading("")
        self.assertEqual(self._change(unread)["preview"], UNKNOWN)
        never_asked = self._change(silent)
        self.assertEqual((never_asked["preview"], never_asked["request"]), ("None", None))
        cases = {Stands.FAILED: "None", Stands.CANCELLED: "None", Stands.DONE: UNKNOWN}
        for stands, preview in cases.items():
            with self.subTest(stands=stands):
                row = self._request(stands=stands)
                told = self._change(silent)
                self.assertEqual((told["preview"], told["request"]["request"]), (preview, row.id))
                self.assertEqual(self._change(unread)["preview"], UNKNOWN)

    def test_an_older_version_that_still_runs_is_not_taken_for_the_newest(self) -> None:
        self._request(stands=Stands.DONE)
        running = PreviewReading("image@sha256:1", address="pr-12.bikes.example")
        told = self._change(running)
        self.assertEqual((told["preview"], told["version"]["run"], told["address"]), ("Running", "7", "pr-12.bikes.example"))
        self._request(run="8", build="image@sha256:2")
        behind = self._change(running)
        self.assertNotEqual(behind["preview"], told["preview"])
        self.assertEqual((behind["version"]["run"], behind["request"]["run"]), ("7", "8"))

    def test_a_wait_on_a_person_is_not_called_something_launchplane_does_by_itself(self) -> None:
        self._request(stands=Stands.WAITING)
        by_itself = self._change(PreviewReading(""))
        self._request(stands=Stands.WORKING, saved_error="Help.", waiting_for="Control administrator")
        needs_someone = self._change(PreviewReading(""))
        self.assertEqual((by_itself["next"], needs_someone["next"]), ("Launchplane", "An agent"))
        self.assertNotEqual(by_itself["solve"], needs_someone["solve"])

    def test_a_lane_nobody_set_up_is_not_called_unknown(self) -> None:
        records(self.env, type(self.testing)).search([("product_id", "=", self.boats.id)]).unlink()
        states = {lane["lane"]: lane["state"] for lane in self._read("/boats", self.boats_seat)["lanes"]}
        self.assertEqual(states["testing"], NOTHING_HERE)
