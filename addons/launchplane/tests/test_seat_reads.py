from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.tests import HttpCase

from launchplane.act import Work
from launchplane.product import ProductError
from launchplane.record import Stands
from launchplane.secret_boundary import JsonValue

from .. import boundary, inventory, requests, seat_reads
from ..home import PublicCheck
from ..preview_idle import PreviewReading
from ..reports import LIVE
from ..requests import MoveRequest, records
from ..seat_reads import LEFT_OUT, NOT_SEEN, UNKNOWN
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

    def test_a_failure_says_which_step_it_was_and_never_what_the_site_wrote(self) -> None:
        log = "The new version failed its checks.\nIts last log lines:\nPat Example, 12 Main Street"
        row = self._request(saved_error=log, saved_answer={"outcome": "check failed", "error": log})
        early = self._request("testing", saved_error=log)
        with patch.object(boundary, "mask_history", unfiltered):
            told = [self._read(f"/bikes/requests/{each.id}") for each in (row, early)]
            shown = [*told, self._read("/bikes"), self._change(PreviewReading(""))]
        self.assertEqual(told[0]["failed"], "check failed")
        self.assertNotEqual(told[1]["failed"], told[0]["failed"])
        for body in shown:
            self.assertNotIn("Pat Example", str(body))
            self.assertIn(f"/{row.id}", str(shown[0]["page"]))

    def test_a_wait_is_told_unless_it_is_about_settings_has_more_than_one_line_or_was_not_checked(self) -> None:
        plain = "Waiting for room on the server."
        cases = {
            plain: True,
            "Testing setting us changed.": False,
            "Credential file old could not be read.": False,
            "It said:\nus": False,
        }
        row = self._request(stands=Stands.WORKING, waiting_for="Control administrator")
        path = f"/bikes/requests/{row.id}"
        for said, is_told in cases.items():
            row["saved_error"] = said
            with self.subTest(said=said):
                with patch.object(boundary, "mask_history", unfiltered):
                    self.assertEqual(self._read(path)["waits_for"] == said, is_told)
                unchecked = self._read(path)
                self.assertNotIn(said, str(unchecked))
                self.assertEqual((unchecked["waits_for"], unchecked["next"]), (LEFT_OUT, "An agent"))

    def test_only_a_preview_that_answers_is_called_running(self) -> None:
        def says(reading: PreviewReading) -> str:
            return self._change(reading)["preview"]

        silent, serving = PreviewReading(""), PreviewReading("image@sha256:1")
        for stands in (None, Stands.FAILED, Stands.CANCELLED, Stands.DONE, Stands.WAITING):
            with self.subTest(last_request=stands):
                row = self._request(stands=stands) if stands else None
                told = self._change(silent)
                self.assertEqual(told["request"] and told["request"]["request"], row and row.id)
                self.assertTrue(told["why"] and told["next"] and told["solve"])
                states = says(PreviewReading(None)), says(silent), says(serving)
                self.assertEqual(states, (UNKNOWN, NOT_SEEN, "Running"))

    def test_a_running_preview_says_when_its_newest_version_failed(self) -> None:
        self._request(stands=Stands.DONE)
        running = PreviewReading("image@sha256:1", address="pr-12.bikes.example")
        told = self._change(running)
        self.assertEqual((told["version"]["run"], told["address"], told["why"]), ("7", "pr-12.bikes.example", ""))
        self._request(run="8", build="image@sha256:2")
        behind = self._change(running)
        self.assertEqual((behind["version"]["run"], behind["request"]["run"]), ("7", "8"))
        self.assertTrue(behind["why"])

    def test_a_wait_on_a_person_is_not_called_something_launchplane_does_by_itself(self) -> None:
        self._request(stands=Stands.WAITING)
        by_itself = self._change(PreviewReading(""))
        self._request(stands=Stands.WORKING, saved_error="Help.", waiting_for="Control administrator")
        needs_someone = self._change(PreviewReading(""))
        self.assertEqual((by_itself["next"], needs_someone["next"]), ("Launchplane", "An agent"))
        self.assertNotEqual(by_itself["solve"], needs_someone["solve"])

    def test_a_lane_without_evidence_is_unknown_and_not_empty_or_fine(self) -> None:
        self.boats.write({"production_use": LIVE, "public_address": "https://boats.example"})
        body = self._read("/boats", self.boats_seat)
        self.assertEqual({lane["state"] for lane in body["lanes"]}, {UNKNOWN})
        self.assertEqual({str(lane["version"]) for lane in body["lanes"]}, {UNKNOWN})

    def test_a_broken_description_of_another_product_is_said_and_not_hidden(self) -> None:
        with patch.object(seat_reads, "home_rows", side_effect=ProductError("private words")):
            status, body = self._get("/bikes")
        self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertNotIn("private words", str(body))
