from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.tests import HttpCase

from launchplane.act import Work
from launchplane.git_host import GitHostError, Standing
from launchplane.instance import Verdict
from launchplane.product import Product as ProductDescription
from launchplane.record import RELEASE_HELD, Stands

from .. import inventory, requests, seat_reads
from ..home import PublicCheck
from ..preview_idle import PreviewReading
from ..reports import LIVE
from ..requests import MoveRequest, records
from ..seat_reads import NOT_SEEN, UNKNOWN
from ..store import ROOM_WAIT
from .test_assistant_waits import AssistantCase
from .test_home import TestHome
from .test_release_reviews import ODOO_DESCRIPTION
from .test_seats import api_key


class TestSeatReads(AssistantCase):
    def setUp(self) -> None:
        super().setUp()
        cast(TestCase, self).addCleanup(patch.stopall)
        patch.object(requests, "executor_running", return_value=True).start()
        self.reading = patch.object(seat_reads, "read_preview", return_value=PreviewReading("")).start()
        self.github = patch.object(seat_reads, "change_standing", return_value=Standing.OPEN).start()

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
        for rest in ("", "/release", "/changes/12", f"/requests/{number}"):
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

    def test_a_failure_or_a_wait_is_told_only_in_launchplanes_fixed_sentences(self) -> None:
        private = (
            "The new version failed its checks.\nIts last log lines:\nPat Example, 12 Main Street",
            "PLATFORM_INSTANCE must be set to us.",
            "The websocket route of boats.example points to another instance.",
        )
        row = self._request(saved_answer={"outcome": "check failed"})
        waits = self._request("testing", stands=Stands.WORKING, waiting_for="Control administrator")
        for text in private:
            row["saved_error"] = waits["saved_error"] = text
            shown = [self._read(f"/bikes/requests/{each.id}") for each in (row, waits)]
            with self.subTest(text=text):
                self.assertEqual([each["next"] for each in shown], ["An agent", "An agent"])
                self.assertTrue(shown[0]["failed"] and shown[0]["solve"] and shown[1]["waits_for"])
                for body in (*shown, self._read("/bikes"), self._change(PreviewReading(""))):
                    for line in text.splitlines():
                        self.assertNotIn(line, str(body))

    def test_a_seat_reads_what_stopped_our_own_check_and_nothing_else_of_the_log(self) -> None:
        odoo: Any = ProductDescription.model_validate(ODOO_DESCRIPTION).odoo
        script = odoo.check_testing_data({})[-1].split("<<'ODOO'\n", 1)[1].rsplit("\nODOO", 1)[0]
        parameters: Any = self.env["ir.config_parameter"].sudo()
        parameters.set_str("database.is_neutralized", False)
        with TestCase.assertRaises(cast(TestCase, self), SystemExit) as stopped:
            exec(script, {"env": self.env})  # noqa: S102 the worker runs this script on the copy
        private = "Pat Example, 12 Main Street"
        log = f"It ended with code 1.\nIts last log lines:\n{private}\n{stopped.exception.code}\nprofiling: {private}"
        both: tuple[dict[str, Any], ...] = ({"saved_answer": {"outcome": "not updated", "error": log}}, {"saved_error": log})
        for kept in both:
            with self.subTest(kept=list(kept)):
                told = self._read(f"/bikes/requests/{self._request(**kept).id}")
                self.assertEqual(told["reason"], "The restored database has not been neutralized.")
                self.assertNotIn(private, str(told))
        quoted = self._request(saved_answer={"outcome": "not updated", "error": f"It stopped.\n{private}"})
        self.assertEqual(self._read(f"/bikes/requests/{quoted.id}")["reason"], seat_reads.CANT_TELL)
        running = self._request(stands=Stands.WORKING, saved_error=log)
        self.assertEqual(self._read(f"/bikes/requests/{running.id}")["reason"], "")

    def test_what_launchplane_has_a_sentence_for_is_told_apart_from_what_it_cannot_tell(self) -> None:
        def failed(**kept: Any) -> tuple[str, str]:  # noqa: ANN401
            body = self._read(f"/bikes/requests/{self._request(**kept).id}")
            return body["failed"], body["solve"]

        outcomes = [failed(saved_answer={"outcome": each}) for each in seat_reads.FAILED]
        causes = [failed(saved_error=f"The start stopped. {each} More.") for each in seat_reads.CAUSES]
        unknown = failed(saved_error="Something else.")
        quoted = failed(saved_answer={"outcome": "check failed"}, saved_error=f"It wrote: {next(iter(seat_reads.CAUSES))}")
        self.assertIn(quoted, outcomes)
        back = self._request("production", stands=Stands.DONE)
        step_back = failed(saved_answer={"outcome": "check failed"}, rollback_to_id=back.id)
        self.assertNotIn(step_back[1], [solve for _, solve in outcomes])
        self.assertEqual(len({*outcomes, *causes, unknown}), len(outcomes) + len(causes) + 1)
        row = self._request(stands=Stands.WAITING, saved_error=ROOM_WAIT, waiting_for="Launchplane")
        row.stands = Stands.WORKING
        self.assertEqual(self._read(f"/bikes/requests/{row.id}")["waits_for"], ROOM_WAIT)

    def test_a_hold_on_releases_waits_for_the_director_and_not_for_an_agent(self) -> None:
        held = {"stands": Stands.WORKING, "saved_error": RELEASE_HELD, "waiting_for": "Control administrator"}
        row = self._request("production", **held)
        self.assertEqual(self._read(f"/bikes/requests/{row.id}")["next"], "Director")
        self.assertEqual(self._read("")["products"], [{"product": "bikes", "waits_for_agent": False}])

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

    def test_a_change_that_is_over_sends_nobody_to_start_a_preview(self) -> None:
        unasked = self._change(PreviewReading(""))
        self._request(work=Work.RETIRE, stands=Stands.DONE)
        for reading in (PreviewReading(""), PreviewReading(None, has_server=False)):
            with self.subTest(reading=reading):
                self.github.return_value = Standing.MERGED
                merged = self._change(reading)
                self.assertEqual((merged["preview"], merged["next"]), (NOT_SEEN, ""))
                self.github.return_value = Standing.CLOSED
                closed = self._change(reading)
                self.assertEqual(closed["next"], "An agent")
                self.assertEqual(len({unasked["why"], merged["why"], closed["why"]}), 3)
        self.github.return_value = Standing.MERGED
        self.assertEqual(self._change(PreviewReading(None))["preview"], UNKNOWN, "Its server didn't answer.")
        removal = self._request(work=Work.RETIRE, stands=Stands.WORKING, saved_error="Help.", waiting_for="Control administrator")
        self.assertEqual(self._change(PreviewReading(""))["next"], "An agent", "Its removal still waits for someone.")
        removal.stands = Stands.DONE
        self.github.return_value = Standing.MISSING
        self.reading.return_value = PreviewReading("")
        self.assertEqual(self._get("/bikes/changes/12")[0], HTTPStatus.NOT_FOUND)

    def test_a_silent_github_is_said_and_never_taken_for_an_open_change(self) -> None:
        opened = self._change(PreviewReading(""))
        self.github.side_effect = GitHostError("Secret of another product.")
        silent = self._change(PreviewReading(""))
        self.assertNotEqual(silent["why"], opened["why"])
        self.assertNotIn("Secret", str(silent))

    def test_a_running_preview_names_the_request_that_started_it_and_says_when_a_newer_one_failed(self) -> None:
        start = datetime(2026, 12, 31, 20, 0, tzinfo=UTC).replace(tzinfo=None)
        first = self._request(stands=Stands.DONE, release_verdict=Verdict.COMMITTED, ended_at=start)
        self._request(run="8", stands=Stands.DONE)
        running = PreviewReading("image@sha256:1", address="pr-12.bikes.example", generation=str(first.generation))
        told = self._change(running)
        self.assertEqual((told["version"]["run"], told["version"]["started_by_request"]), ("7", first.id))
        self.assertEqual((told["address"], told["why"]), ("pr-12.bikes.example", ""))
        self._request(run="9", build="image@sha256:2")
        behind = self._change(running)
        self.assertEqual((behind["version"]["run"], behind["request"]["run"]), ("7", "9"))
        self.assertTrue(behind["why"])
        refreshed = self._request(work=Work.REFRESH, run=False, stands=Stands.DONE, ended_at=start + timedelta(hours=2))
        again = self._change(PreviewReading("image@sha256:1", generation=str(refreshed.generation)))["version"]
        self.assertEqual((again["run"], again["started_by_request"]), ("7", refreshed.id), "Run 8 changed nothing.")
        asked_later = {"run": "10", "stands": Stands.DONE, "release_verdict": Verdict.COMMITTED}
        self._request(**asked_later, ended_at=start + timedelta(hours=1))
        self._request(**asked_later | {"run": "11"}, ended_at=start + timedelta(hours=3))
        again = self._change(PreviewReading("image@sha256:1", generation=str(refreshed.generation)))["version"]
        self.assertEqual(again["run"], "10", "It switched before the refresh ended, though it was asked for later.")
        relabelled = self._change(PreviewReading("image@sha256:other", generation=str(first.generation)))["version"]
        self.assertEqual(relabelled["run"], UNKNOWN)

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

    def test_a_broken_description_stops_only_its_own_product(self) -> None:
        self.boats.write({"production_use": LIVE, "public_address": "https://boats.example"})
        self.env.cr.execute("UPDATE launchplane_product SET description = '{\"old\": 1}' WHERE id = %s", (self.boats.id,))  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()
        self._read("/bikes")
        for path in ("/boats", "/boats/changes/12"):
            self.assertEqual(self._get(path, self.boats_seat)[0], HTTPStatus.SERVICE_UNAVAILABLE)
