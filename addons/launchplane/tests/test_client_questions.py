from contextlib import nullcontext
from http import HTTPStatus
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from odoo import models

from launchplane.git_host import MergeHost
from launchplane.public_check import Outcome
from launchplane.record import Stands

from .. import client_questions, merges
from ..merges import MergeReceipt
from ..preview_idle import PreviewReading
from ..recovery import version_date
from ..reports import PRELAUNCH, Product
from ..requests import records
from ..signin import STARTS
from .test_client_bar import ClientBarCase
from .test_merges import BASE, BUILD, CHANGE, FIXTURE, HEAD, LANDED
from .test_release_reviews import BASELINE

TITLE = "Order totals include shipping."


class TestClientQuestions(ClientBarCase):
    def setUp(self) -> None:
        super().setUp()
        self.change = self._ask_change(CHANGE.number)

    def _ask_change(self, number: int, **values: object) -> MergeReceipt:
        asked = {
            "repository": str(FIXTURE.repository_id),
            "product_id": self.product.id,
            "client_id": self.client["partner_id"].id,
            "change": number,
            "target": CHANGE.target,
            "head": HEAD,
            "base": BASE,
            "preview_build": BUILD,
            "title": TITLE,
            "reason": "Review",
            "actor_id": self.env.uid,
            "finished": False,
        }
        return records(self.env, MergeReceipt).create(asked | values)

    def _call(self, model: str, method: str, *args: object, **named: object) -> Any:  # noqa: ANN401 each method answers its own way
        call: dict[str, Any] = {"model": model, "method": method, "args": args, "kwargs": named}
        sent: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "params": call}
        return self.url_open("/web/dataset/call_kw", json=sent).json()  # pyright: ignore[reportUnknownMemberType]

    def _site(self, person: models.BaseModel, product: Product | None = None) -> dict[str, list[tuple[str, str]]]:
        self.authenticate(person["login"], person["login"])  # pyright: ignore[reportUnknownMemberType]
        lists = ("site_waiting", "site_answers")
        words: dict[str, dict[str, str]] = {"headline": {}, "state": {}}
        asked = {name: {"fields": words} for name in lists}
        (shown,) = self._call("launchplane.product", "web_read", (product or self.product).ids, specification=asked)["result"]
        return {name: [(row["headline"], row["state"]) for row in shown[name]] for name in lists}

    def test_a_client_starts_on_their_only_site_and_on_the_list_when_they_have_more(self) -> None:
        def landed(path: str) -> str:
            return urlsplit(self._open(self.client, path).headers["Location"]).path

        # The two lists that are gone are in messages people already have.
        paths = (*STARTS, "/release-reviews", "/change-reviews")
        site = f"/odoo/launchplane-products/{self.product.id}"
        self.assertEqual({landed(path) for path in paths}, {site})
        second = {"name": "bar-second", "client_id": self.client["partner_id"].id, "responsible_id": self.env.uid}
        records(self.env, Product).create([second])
        self.assertEqual({landed(path) for path in paths}, {"/odoo/launchplane-products"})

    def test_an_archived_site_leads_to_the_list_and_asks_only_about_a_live_urgent_fix(self) -> None:
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]

        def landed(path: str) -> str:
            reply = self.url_open(path, headers={"Accept": "text/html"}, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            return urlsplit(reply.headers["Location"]).path

        release = f"/release-reviews/{self.review.ids[0]}"
        self.product.active = False
        paths = (*STARTS, "/release-reviews", "/change-reviews", release, f"/change-reviews/{self.change.ids[0]}")
        self.assertEqual({landed(path) for path in paths}, {"/odoo/launchplane-products"})
        self.assertEqual(self._call("launchplane.client.question", "search_count", [])["result"], 0)
        self.review.temporary_hotfix = True
        self.assertEqual(landed(release).rpartition("/")[2], str(2 * self.review.ids[0] + 1))

    def test_one_site_page_shows_every_question_and_nobody_elses(self) -> None:
        theirs = records(self.env, Product).create(
            [{"name": "bar-theirs", "client_id": self.other["partner_id"].id, "responsible_id": self.env.uid}]
        )
        self._ask_change(7, product_id=theirs.id, client_id=self.other["partner_id"].id, title="Someone else's change")
        release = f"{self.product.display_name}, {version_date(self.review['testing_id'])}"
        self.assertEqual(self._site(self.client), {"site_waiting": [(release, "Asked"), (TITLE, "Asked")], "site_answers": []})
        mine = self._call("launchplane.client.question", "search_read", [], ["headline"])["result"]
        self.assertNotIn("Someone else's change", [row["headline"] for row in mine])
        self.assertIn("error", self._call("launchplane.merge.receipt", "search_read", [], ["head"]))
        self.assertEqual(self._site(self.other, theirs)["site_waiting"], [("Someone else's change", "Asked")])
        (listed,) = self._call("launchplane.product", "read", theirs.ids, ["site_waits"])["result"]
        self.assertEqual(listed["site_waits"], "Someone else's change")
        self.assertIn("error", self._call("launchplane.product", "web_read", self.product.ids, specification={"site_waiting": {}}))

    def test_a_question_that_no_longer_counts_does_not_wait(self) -> None:
        self.change.finished = True
        self.review.invited_at = self._ago(hours=25)
        self.assertEqual(self._site(self.client), {"site_waiting": [], "site_answers": []})
        self._ask_change(CHANGE.number, head=LANDED)
        self.assertEqual(self._site(self.client)["site_waiting"], [(TITLE, "Asked")])
        self.review.invited_at = self._ago(hours=1)
        self.assertEqual(len(self._site(self.client)["site_waiting"]), 2)
        self._request("testing", BASELINE, release_verdict="committed", ended_at=self._ago(minutes=1))
        self.assertEqual(self._site(self.client)["site_waiting"], [(TITLE, "Asked")], "Testing moved on to another version.")

    def test_an_answer_about_an_earlier_version_stays_when_we_ask_again(self) -> None:
        self.change.write({"declined_by_id": self.client.id, "finished": True})
        self._ask_change(CHANGE.number, head=LANDED)
        shown = self._site(self.client)
        self.assertEqual(shown["site_waiting"][-1], (TITLE, "Asked"))
        ((title, answer),) = shown["site_answers"]
        self.assertEqual(title, TITLE)
        self.assertEqual(answer, "Declined")

    def test_a_release_nobody_asked_the_client_about_is_not_theirs_to_read(self) -> None:
        self.review.write({"production_use": PRELAUNCH, "decision": "accept"})
        self.assertEqual(self._site(self.client)["site_answers"], [])
        read = self._call("launchplane.client.question", "search_read", [], ["headline"])["result"]
        self.assertEqual([row["headline"] for row in read], [TITLE])
        self.product.sudo().production_use = PRELAUNCH
        self.assertEqual(self._call("launchplane.client.question", "search_count", [])["result"], 0)

    def test_work_that_waits_for_the_client_leads_to_the_release_they_were_asked_about(self) -> None:
        behind = self._request("testing", BASELINE, stands="waiting", waiting_for="Client")
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        action = self._call("launchplane.request", "action_review", behind.ids)["result"]
        self.assertEqual((action["res_model"], action["res_id"]), ("launchplane.client.question", 2 * self.review.ids[0] + 1))

    def _answer(self, question: int, button: str, reason: str = "") -> dict[str, Any]:
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        opened = self._call("launchplane.client.question", button, [question])["result"]
        reply = self._call("launchplane.client.answer", "action_send", [opened["res_id"]], context={"reason": reason})
        self.env.invalidate_all()
        return reply

    def test_looks_right_can_be_undone_until_the_merge_is_sent_and_the_label_says_where_the_change_is(self) -> None:
        question = 2 * self.change.ids[0]
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        opened = self._call("launchplane.client.question", "action_agree", [question])["result"]
        (window,) = self._call("launchplane.client.answer", "read", [opened["res_id"]], ["means"])["result"]
        self.assertFalse(window["means"])

        def shown() -> tuple[str, bool, bool]:
            self.env.invalidate_all()
            fields = ["state", "can_undo", "release_unsettled"]
            (row,) = self._call("launchplane.client.question", "read", [question], fields)["result"]
            return row["state"], row["can_undo"], row["release_unsettled"]

        host = Mock(spec=MergeHost, identity=FIXTURE)
        host.change.return_value, host.merge_base.return_value, host.review_body.return_value = CHANGE, BASE, ""
        with (
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
            patch.object(merges, "review_host", return_value=nullcontext(host)),
        ):
            self._answer(question, "action_agree")
            self.assertEqual(shown(), ("Approved", True, True))
            self.assertEqual(self._site(self.client)["site_answers"], [(TITLE, "Approved")])
            merge = records(self.env, MergeReceipt).create(
                self.change.copy_data({"review_id": self.change.id, "tree": BASE, "approved_by_id": False})
            )
            self.assertEqual(shown(), ("Adding", False, True))
            self.assertIn("error", self._call("launchplane.client.question", "action_undo", [question]))
            merge.unlink()
            undone = self._call("launchplane.client.question", "action_undo", [question])
            self.assertNotIn("error", undone)
            again = merges.current_review(self.env, self.product, CHANGE.number)
            self.assertIn(str(2 * again.ids[0]), undone["result"]["url"])
            self.assertEqual(self._site(self.client)["site_waiting"][-1], (TITLE, "Asked"))
            self.assertEqual(self._site(self.client)["site_answers"], [])
        self.change.write({"withdrawn": False, "landed": LANDED})
        self.assertEqual(shown(), ("Added", False, False))

    def test_not_right_needs_the_clients_words_and_can_be_taken_back_on_the_site_page(self) -> None:
        question = 2 * self.change.ids[0]
        self.assertIn("error", self._answer(question, "action_refuse", "  "))
        self.assertFalse(self.change.finished)
        self.assertNotIn("error", self._answer(question, "action_refuse", "The total is wrong"))
        self.assertEqual(self.change.declined_because, "The total is wrong")
        shown = self._site(self.client)
        self.assertNotIn((TITLE, "Asked"), shown["site_waiting"])
        self.assertEqual([title for title, _answer in shown["site_answers"]], [TITLE])
        host = Mock(spec=MergeHost, identity=FIXTURE)
        host.change.return_value = CHANGE
        with patch.object(merges, "review_host", return_value=nullcontext(host)):
            undone = self._call("launchplane.client.question", "action_undo", [question])["result"]
        # Asked again as a new question, which opens in its place.
        self.assertNotEqual(undone["url"].rpartition("/")[2], str(question))
        self.assertTrue(undone["url"].startswith(f"/odoo/launchplane-products/{self.product.id}/"))
        self.env.invalidate_all()
        shown = self._site(self.client)
        self.assertIn((TITLE, "Asked"), shown["site_waiting"])
        self.assertEqual(shown["site_answers"], [])
        self._ask_change(CHANGE.number, head=LANDED)
        self.assertEqual(self._site(self.client)["site_answers"], [], "An answer they took back returned.")

    def test_a_question_asked_again_elsewhere_still_opens(self) -> None:
        self.change.write({"declined_by_id": self.client.id, "finished": True})
        # The new question is saved by another transaction, so this one can't read it.
        unseen = merges.Result("review_reopened", "", status=HTTPStatus.OK, review=999_999)
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        with patch.object(client_questions, "undo_answer", return_value=unseen):
            undone = self._call("launchplane.client.question", "action_undo", [2 * self.change.ids[0]])
        self.assertTrue(undone["result"]["url"].endswith(f"/{2 * 999_999}"), undone)

    def test_looks_right_and_accept_stay_on_the_site_page_as_answers(self) -> None:
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertNotIn("error", self._answer(2 * self.change.ids[0], "action_agree"))
        self._accept(Stands.WAITING)
        shown = self._site(self.client)
        self.assertEqual(shown["site_waiting"], [])
        self.assertEqual(len(shown["site_answers"]), 2)
        self.assertCountEqual([state for _title, state in shown["site_answers"]], ["Approved", "Going live"])

    def test_live_needs_a_fresh_check_and_a_taken_back_answer_says_so(self) -> None:
        def label(question: int) -> str:
            return self._call("launchplane.client.question", "read", [question], ["state"])["result"][0]["state"]

        self._accept(Stands.DONE, release_verdict="committed", ended_at=self._ago(minutes=30))
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        release = 2 * self.review.ids[0] + 1
        self.assertEqual(label(release), "Released")
        (shown,) = self._call("launchplane.client.question", "read", [release], ["details"])["result"]
        self.assertNotIn("Live", shown["details"], "Details claimed what no check had seen.")
        self._see(Outcome.HEALTHY, self._ago(seconds=5))
        self.assertEqual(label(release), "Live")
        self._see(Outcome.DOWN, self._ago(seconds=5))
        self.assertEqual(label(release), "Released")
        self.review.write({"decision": "reject", "reopened_review_id": self.review.copy({"decision": False}).ids[0]})
        self.assertEqual(label(release), "Taken back")
        self.change.write({"declined_by_id": self.client.id, "finished": True, "withdrawn": True})
        self.assertEqual(label(2 * self.change.ids[0]), "Taken back")

    def test_the_form_keeps_reading_until_a_check_has_seen_the_release(self) -> None:
        self._accept(Stands.DONE, release_verdict="committed", ended_at=self._ago(seconds=10))
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]

        def shown() -> tuple[str, bool]:
            asked = ["state", "release_unsettled"]
            (row,) = self._call("launchplane.client.question", "read", [2 * self.review.ids[0] + 1], asked)["result"]
            return row["state"], row["release_unsettled"]

        self.assertEqual(shown(), ("Going live", True))
        self._see(Outcome.HEALTHY, self._ago(seconds=1))
        self.assertEqual(shown(), ("Live", False))

    def test_a_rejected_urgent_fix_keeps_its_own_name_after_going_back(self) -> None:
        earlier = self._request("production", BASELINE, release_verdict="committed", ended_at=self._ago(days=9))
        fix = self._accept(Stands.DONE, release_verdict="committed", ended_at=self._ago(days=3))
        question = self.env["launchplane.client.question"].browse(2 * self.review.ids[0] + 1)
        self.review.temporary_hotfix = True
        name = question["headline"]
        self.review.decision = "reject"
        back = {"rollback_of_id": fix.id, "rollback_to_id": earlier.id}
        self._request("production", BASELINE, release_verdict="committed", ended_at=self._ago(minutes=5), **back)
        question.invalidate_recordset()
        self.assertEqual(question["headline"], name)

    def test_a_version_testing_has_left_offers_no_accept_on_its_own_link(self) -> None:
        self._request("testing", BASELINE, release_verdict="committed", ended_at=self._ago(minutes=1))
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        shown = self._call("launchplane.client.question", "read", [2 * self.review.ids[0] + 1], ["state", "can_agree"])["result"][0]
        self.assertEqual((shown["state"], shown["can_agree"]), ("Replaced", False))

    def test_a_released_version_says_what_it_changed(self) -> None:
        released = self._accept(Stands.DONE, release_verdict="committed", ended_at=self._ago(minutes=1))
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        (row,) = self._call("launchplane.request", "read", released.ids, ["site_note"])["result"]
        self.assertEqual(row["site_note"], "Each part shows which bikes it fits.")

    def test_a_client_reports_a_problem_with_the_exact_update(self) -> None:
        def offered() -> bool:
            (shown,) = self._call("launchplane.client.question", "read", [question], ["can_report"])["result"]
            return shown["can_report"]

        question = 2 * self.review.ids[0] + 1
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        self.assertFalse(offered(), "Nothing has gone out yet, and Reject asks what is wrong.")
        self.assertIn("error", self._call("launchplane.client.question", "action_report", [question]))
        sent = self._accept(Stands.DONE, release_verdict="committed", ended_at=self._ago(minutes=30))
        self.assertTrue(offered())
        opened = self._call("launchplane.client.question", "action_report", [question])["result"]
        self.assertEqual(opened, sent.action_file_issue())
        self.assertEqual(self._open(self.client, opened["url"]).status_code, HTTPStatus.OK)
        self.assertNotEqual(self._open(self.other, opened["url"]).status_code, HTTPStatus.OK)
        self.assertIn("error", self._call("launchplane.client.question", "action_report", [question]), "Not their release.")

    def test_another_client_cannot_answer_or_open_the_pop_up_for_someone_elses_question(self) -> None:
        self.authenticate(self.other["login"], self.other["login"])  # pyright: ignore[reportUnknownMemberType]
        question = 2 * self.change.ids[0]
        for button in ("action_agree", "action_refuse", "action_undo", "action_open", "action_report"):
            self.assertIn("error", self._call("launchplane.client.question", button, [question]), button)
        forged: dict[str, Any] = {"question": question, "kind": "change", "decision": "accept"}
        window = self._call("launchplane.client.answer", "create", [forged])["result"]
        self.assertIn("error", self._call("launchplane.client.answer", "action_send", window))
        self.env.invalidate_all()
        self.assertFalse(self.change["approved_by_id"] or self.change.finished)

    def test_a_raw_call_cannot_answer_in_a_way_the_form_never_offers(self) -> None:
        change, release = 2 * self.change.ids[0], 2 * self.review.ids[0] + 1
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        with patch.object(client_questions, "send_decision") as sent:
            for question, button in ((change, "action_retry"), (release, "action_retry"), (change, "action_release_now")):
                self.assertIn("error", self._call("launchplane.client.question", button, [question]), button)
            forged: dict[str, Any] = {"question": change, "kind": "release", "decision": "release_now"}
            window = self._call("launchplane.client.answer", "create", [forged])["result"]
            self.assertIn("error", self._call("launchplane.client.answer", "action_send", window, context={"reason": "Now"}))
            sent.assert_not_called()
        self.env.invalidate_all()
        self.assertFalse(self.change.finished or self.review.decision)

    def test_a_scheduled_release_names_its_time_only_while_it_will_keep_it(self) -> None:
        release = self._accept(Stands.WAITING, waiting_for="Release window", retry_at=self._ago(hours=-3))
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]

        def said() -> str:
            question = [2 * self.review.ids[0] + 1]
            return self._call("launchplane.client.question", "read", question, ["state"])["result"][0]["state"]

        scheduled = said()
        self.product.releases_held = True
        held = said()
        release.write({"waiting_for": "Lane worker", "retry_at": False})
        self.assertEqual(said(), held, "A release about to start ignored the pause.")
        self.product.releases_held = False
        release.write({"waiting_for": "Release window", "retry_at": self._ago(hours=-3)})
        self.assertEqual(said(), scheduled)
        release.retry_at = self._ago(minutes=1)
        self.assertNotEqual(scheduled, held)
        self.assertEqual(said(), held)

    def test_the_form_names_who_answered(self) -> None:
        self.change.write({"approved_by_id": self.other.ids[0]})
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        (form,) = self._call("launchplane.client.question", "read", [2 * self.change.ids[0]], ["details"])["result"]
        self.assertIn(self.other["name"], form["details"])

    def test_an_accepted_release_can_be_rejected_on_its_form_until_it_starts(self) -> None:
        release = self._accept(Stands.WAITING)
        question = [2 * self.review.ids[0] + 1]
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]

        def offered() -> bool:
            return self._call("launchplane.client.question", "read", question, ["can_refuse"])["result"][0]["can_refuse"]

        self.assertTrue(offered())
        release.stands = Stands.WORKING
        self.assertFalse(offered())
