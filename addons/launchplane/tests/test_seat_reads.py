from http import HTTPStatus
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.tests import HttpCase

from launchplane.act import Work
from launchplane.record import COMMAND_HISTORY_PREFIX, Stands
from launchplane.secret_boundary import JsonValue

from .. import boundary, requests, seat_reads
from ..home import Observed
from ..preview_idle import PreviewReading
from ..requests import MoveRequest, records
from ..seat_reads import NAMES_A_SETTING, NOT_CHECKED, NOT_RUN_HERE, UNKNOWN
from .test_assistant_waits import AssistantCase
from .test_seats import api_key

SETTING = "shop.mode"


def unfiltered(_row: MoveRequest, body: dict[str, JsonValue], _checks: object) -> dict[str, JsonValue]:
    return body


class TestSeatReads(AssistantCase):
    def setUp(self) -> None:
        super().setUp()
        cast(TestCase, self).addCleanup(patch.stopall)
        patch.object(requests, "executor_running", return_value=True).start()
        self.read = patch.object(seat_reads, "observe_product", return_value=(None, Observed(unavailable=True))).start()

    def _get(self, path: str, seat: models.BaseModel | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {api_key(seat or self.seat)}"}
        response = cast(HttpCase, self).url_open(f"/lanes/{path}", headers=headers)  # pyright: ignore[reportUnknownMemberType]
        return response.status_code, response.json()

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

    def _why(self, **snapshot: Any) -> dict[str, Any]:  # noqa: ANN401
        self.read.return_value = (object(), Observed())
        with patch.object(seat_reads, "describe_preview", return_value=PreviewReading("", **snapshot)):
            status, body = self._get("bikes/changes/12")
        self.assertEqual(status, HTTPStatus.OK)
        return body

    def test_another_seats_product_and_one_that_does_not_exist_get_the_same_refusal(self) -> None:
        number = self._request().id
        for rest in ("", "/changes/12", f"/requests/{number}"):
            with self.subTest(rest=rest):
                self.assertEqual(self._get(f"bikes{rest}")[0], HTTPStatus.OK)
                refused = self._get(f"bikes{rest}", self.boats_seat)
                self.assertEqual(refused[0], HTTPStatus.FORBIDDEN)
                self.assertEqual(self._get(f"no-such-site{rest}", self.boats_seat), refused)
        self.assertEqual(self._get(f"boats/requests/{number}", self.boats_seat)[0], HTTPStatus.NOT_FOUND)

    def test_a_server_that_does_not_answer_leaves_every_state_unknown(self) -> None:
        _, body = self._get("bikes")
        lanes = {lane["lane"]: lane for lane in body["lanes"]}
        self.assertEqual((body["servers"], lanes["testing"]["state"], lanes["testing"]["version"]), (UNKNOWN, UNKNOWN, UNKNOWN))
        self.assertEqual(lanes["testing"]["read_at"], UNKNOWN)
        self.assertEqual(self._get("bikes/changes/12")[1]["preview"], UNKNOWN)

    def test_a_request_says_what_it_waits_for_and_who_acts_next(self) -> None:
        row = self._request("testing", stands=Stands.WAITING)
        with patch.object(boundary, "mask_history", unfiltered):
            [told] = self._get("bikes")[1]["requests"]
        self.assertEqual((told["request"], told["stands"], told["waits_for"]), (row.id, "waiting", row.wait_reason))
        self.assertEqual(told["next"], "Launchplane")
        self.assertEqual([seat_reads.acts_next(who) for who in ("Administrator", "Change author", "")], ["Director", "An agent", ""])

    def test_an_error_is_left_out_when_it_names_a_setting_or_could_not_be_checked_for_secrets(self) -> None:
        self.bikes["description"] = self._with_a_setting()
        plain = "The page did not open."
        cases = {
            f"Testing setting {SETTING} changed.": NAMES_A_SETTING,
            "The value of SHOP_TOKEN is missing.": NAMES_A_SETTING,
            f"{plain}{COMMAND_HISTORY_PREFIX}one ran with {SETTING}.": plain,
        }
        for error, shown in cases.items():
            row = self._request(saved_error=error)
            with self.subTest(error=error), patch.object(boundary, "mask_history", unfiltered):
                self.assertEqual(self._get(f"bikes/requests/{row.id}")[1]["error"], shown)
        row = self._request(saved_error=plain)
        self.assertEqual(self._get(f"bikes/requests/{row.id}")[1]["error"], NOT_CHECKED)

    def test_no_read_passes_on_a_text_that_was_not_checked_for_secrets(self) -> None:
        private = "the-private-part"
        late = {"stands": Stands.WORKING, "needs_operator": True, "next_actor": "Lane worker", "wait_reason": private}
        row = self._request("testing", saved_error=private, **late)
        self._request(saved_error=private)
        testing = self._get("bikes")[1]["lanes"][0]
        self.assertEqual(testing["request"]["request"], row.id)
        for path in ("bikes", "bikes/changes/12", f"bikes/requests/{row.id}"):
            self.assertNotIn(private, str(self._get(path)[1]), path)

    def _with_a_setting(self) -> dict[str, Any]:
        description: dict[str, Any] = dict(self.bikes["description"])
        odoo: dict[str, Any] = dict(description["odoo"])
        odoo["testing"] = dict(odoo.get("testing") or {}) | {"parameters": {SETTING: ["test"]}}
        return description | {"odoo": odoo}

    def test_a_missing_preview_says_why_and_what_solves_it(self) -> None:
        asleep = self._why(paused=True)
        self.assertEqual((asleep["preview"], bool(asleep["solve"])), ("Asleep", True))
        reasons = [self._why()["why"]]
        for stands in (Stands.CANCELLED, Stands.FAILED, Stands.WAITING):
            self._request(stands=stands)
            told = self._why()
            self.assertEqual(told["request"]["stands"], stands)
            self.assertTrue(told["next"] and told["solve"])
            reasons.append(told["why"])
        self.assertEqual(len(set(reasons)), 4, "Each cause reads differently.")

    def test_a_live_site_that_runs_elsewhere_is_not_called_healthy_or_missing(self) -> None:
        records(self.env, type(self.testing)).search([("product_id", "=", self.boats.id), ("name", "=", "production")]).unlink()
        lanes = {lane["lane"]: lane["state"] for lane in self._get("boats", self.boats_seat)[1]["lanes"]}
        self.assertEqual(lanes["production"], NOT_RUN_HERE)
