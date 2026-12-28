from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from lxml.html import document_fromstring
from odoo import fields, models
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools.misc import hash_sign  # pyright: ignore[reportUnknownVariableType]
from requests import RequestException, Response

from launchplane.git_host import MergedChange
from launchplane.judge import Work
from launchplane.public_check import Outcome
from launchplane.record import Stands

from .. import client_bar, client_email, release_reviews, release_start, requests
from ..operations import Reply
from ..reports import Product
from ..requests import MoveRequest, records
from ..reviews import ReleaseReview
from ..sites import describe_update
from .test_release_reviews import BASELINE, BUILD, ODOO_DESCRIPTION

TESTING = "https://testing.bikes.example"


class ClientBarCase(HttpCase):
    @classmethod
    def _user(cls, login: str) -> models.BaseModel:
        return new_test_user(cls.env, login=login, groups="launchplane.group_client")  # pyright: ignore[reportUnknownVariableType]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.client = cls._user("bar-client")
        cls.other = cls._user("bar-other")
        cls.product = records(cls.env, Product).create(
            [
                {
                    "name": "bar-fixture",
                    "client_id": cls.client["partner_id"].id,
                    "responsible_id": cls.env.uid,
                    "public_address": "https://bikes.example",
                    "testing_address": TESTING,
                    "description": ODOO_DESCRIPTION,
                }
            ]
        )
        cls.baseline = cls._request("production", BASELINE, release_verdict="committed")
        cls.review = records(cls.env, ReleaseReview).create(
            {
                "product_id": cls.product.id,
                "client_id": cls.client["partner_id"].id,
                "testing_id": cls._request("testing", BUILD).id,
                "baseline_id": cls.baseline.id,
                "build": BUILD,
                "baseline": BASELINE,
                "changes": "Client change: Each part shows which bikes it fits.\n• Search parts by bike.\n-10% on clearance.",
                "invited_at": cls._ago(hours=1),
            }
        )

    def setUp(self) -> None:
        super().setUp()
        running = patch.object(requests, "executor_running", return_value=True)
        running.start()
        cast(TestCase, self).addCleanup(running.stop)
        site = patch.object(client_bar, "get", return_value=self._answers(HTTPStatus.OK, client_bar.BAR_SCRIPT))
        self.bar = site.start()
        cast(TestCase, self).addCleanup(site.stop)

    @staticmethod
    def _answers(status: HTTPStatus, text: str = "") -> Mock:
        return Mock(status_code=status, text=text)

    @staticmethod
    def _ago(**passed: int) -> datetime:
        return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(**passed)

    @classmethod
    def _request(cls, lane: str, build: str, **values: object) -> MoveRequest:
        place = {"product": cls.product.name, "product_id": cls.product.id, "lane": lane}
        return records(cls.env, MoveRequest).create(place | {"work": Work.MOVE, "build": build, "stands": "done"} | values)

    def _accept(self, stands: Stands, **values: object) -> MoveRequest:
        self.review.write({"decision": "accept", "decided_by_id": self.client.id, "decided_at": self._ago(minutes=5)})
        return self._request("production", BUILD, release_review_id=self.review.id, stands=stands.value, **values)

    def _see(self, outcome: Outcome, checked: datetime) -> None:
        model = self.env["launchplane.public.check"]
        model.search([("product_id", "=", self.product.id)]).unlink()
        place = {"product_id": self.product.id, "address": self.product.public_address, "health_path": "/", "latest": True}
        model.create([place | {"outcome": outcome, "observed": checked, "checked": checked}])

    def _ask(self, signed: str) -> Response:
        return self.url_open("/client-bar", headers={"Authorization": f"Bearer {signed}", "Origin": TESTING})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    def _shown(self) -> dict[str, Any]:
        return self._ask(client_bar.sign_pass(self.review)).json()

    def _open(self, person: models.BaseModel, path: str) -> Response:
        self.authenticate(person["login"], person["login"])  # pyright: ignore[reportUnknownMemberType]
        return self.url_open(path, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]


class TestClientBar(ClientBarCase):
    def test_only_the_asked_client_gets_a_pass_and_it_never_reaches_a_server(self) -> None:
        sent = self._open(self.client, f"/release-reviews/{self.review.id}/testing")
        landing = urlsplit(sent.headers["Location"])
        self.assertEqual(f"{landing.scheme}://{landing.netloc}", TESTING)
        self.assertFalse(landing.query)
        sent_on = parse_qs(landing.fragment)
        self.assertEqual(sent_on["to"], ["/odoo"])
        self.assertEqual(self._ask(sent_on["pass"][0]).json()["stage"], "ready")
        refused = self._open(self.other, f"/release-reviews/{self.review.id}/testing")
        self.assertEqual((refused.status_code, "Location" in refused.headers), (404, False))

    def test_only_the_reviewed_testing_site_can_read_the_answer(self) -> None:
        answer = self._ask(client_bar.sign_pass(self.review))
        self.assertEqual(answer.headers["Access-Control-Allow-Origin"], TESTING)
        self.assertNotIn("Access-Control-Allow-Credentials", answer.headers)
        self.assertEqual(
            [change["text"] for change in answer.json()["changes"]],
            ["Each part shows which bikes it fits.", "Search parts by bike.", "-10% on clearance."],
        )

    def test_a_change_leads_to_its_page_and_every_list_says_the_same_words(self) -> None:
        notes = (
            "[Each part shows which bikes it fits.](/odoo/parts)",
            "Search parts by [bike](/odoo/parts-by-bike).",
            "Clear alerts with the new command (/clear).",
        )
        merged = tuple(MergedChange(title="", body=f"## Client test notes\nClient change: {note}") for note in notes)
        self.review.changes = release_start.summarize(merged)
        self.assertEqual(
            self._shown()["changes"],
            [
                {"text": "Each part shows which bikes it fits.", "path": "/odoo/parts"},
                {"text": "Search parts by bike.", "path": "/odoo/parts-by-bike"},
                {"text": "Clear alerts with the new command (/clear).", "path": None},
            ],
        )
        said = [change["text"] for change in self._shown()["changes"]]
        director = describe_update({"run": "1", "changes": self.review.changes}).splitlines()
        self.assertEqual(len(director), len(said))
        for line, words in zip(director, said, strict=True):
            self.assertTrue(line.endswith(words), line)
        landing = urlsplit(self._open(self.client, f"/release-reviews/{self.review.id}/testing").headers["Location"])
        self.assertEqual(parse_qs(landing.fragment)["to"], ["/odoo/parts"])

    def test_only_a_page_on_the_same_site_becomes_a_link(self) -> None:
        for place in ("https://elsewhere.example/parts", "//elsewhere.example", "/\\elsewhere.example", "javascript:alert(1)"):
            with self.subTest(place=place):
                self.review.changes = f"[New parts page]({place})"
                self.assertIsNone(self._shown()["changes"][0]["path"])

    def test_each_button_asks_its_own_question_of_the_asked_client_only(self) -> None:
        shown = self._shown()
        self.assertEqual(shown["review"], self.review.id)
        for answer in ("accept", "reject"):
            path = f"/release-reviews/{self.review.id}/{answer}"
            self.assertEqual(shown[answer], f"{self.base_url()}{path}?to=")
            window = document_fromstring(self._open(self.client, path).content)
            self.assertIn(self.product.display_name, window.text_content())
            self.assertEqual([button.get("value") for button in window.findall(".//form//button")], [answer])
            self.assertEqual(self._open(self.other, path).status_code, 404)

    def _ways_back(self, page: Response) -> list[str | None]:
        return [link.get("href") for link in document_fromstring(page.content).iter("a") if link.get("data-lp-dialog")]

    def _answer(self, to: str, status: int) -> Response:
        page = self._open(self.client, f"/release-reviews/{self.review.id}/accept?{urlencode({'to': to})}")
        sent = {str(field.get("name")): field.get("value") for field in document_fromstring(page.content).findall(".//form//input")}
        reply = Reply(status=status, body={"error": "Changed."} if status >= HTTPStatus.BAD_REQUEST else {})
        with patch.object(release_reviews, "call_operation", return_value=reply) as asked:
            path = f"/release-reviews/{self.review.id}/decision"
            answered = self.url_open(path, data=sent | {"decision": "accept"}, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        # The decision refuses anything it doesn't know, so the way back must not reach it.
        self.assertEqual(asked.call_args.args[2], {"number": self.review.id, "decision": "accept"})
        return answered

    def _is_card(self, page: Response) -> bool:
        return bool(document_fromstring(page.content).find_class("lp_card"))

    def test_the_way_back_is_always_on_the_reviews_own_testing_site(self) -> None:
        for place, back in {
            "/odoo/parts?bike=1#fits": "/odoo/parts?bike=1#fits",
            "https://elsewhere.example/": "/",
            "//elsewhere.example": "/",
            "/\\elsewhere.example": "/",
            ".elsewhere.example": "/",
            "@elsewhere.example": "/",
            "javascript:alert(1)": "/",
            "/ok\r\nLocation: https://elsewhere.example": "/",
        }.items():
            with self.subTest(place=place):
                page = self._open(self.client, f"/release-reviews/{self.review.id}/accept?{urlencode({'to': place})}")
                self.assertEqual((self._ways_back(page), self._is_card(page)), ([TESTING + back], True))
                self.assertEqual(self._answer(place, HTTPStatus.OK).headers["Location"], TESTING + back)

    def test_a_refused_answer_stays_on_the_card_with_its_way_back(self) -> None:
        refused = self._answer("/odoo/parts", HTTPStatus.CONFLICT)
        self.assertNotIn("Location", refused.headers)
        self.assertEqual(set(self._ways_back(refused)), {f"{TESTING}/odoo/parts"})

    def test_a_window_an_older_bar_opened_closes_itself_after_the_answer(self) -> None:
        window = self._open(self.client, f"/release-reviews/{self.review.id}/accept?to=")
        self.assertFalse(self._is_card(window))
        self.assertTrue(document_fromstring(self._answer("", HTTPStatus.OK).content).findall(".//*[@data-answered]"))

    def test_a_release_with_nothing_to_wait_for_has_no_release_now(self) -> None:
        for path in ("release_now", "accept", "accept?answer=other"):
            with self.subTest(path=path):
                window = document_fromstring(self._open(self.client, f"/release-reviews/{self.review.id}/{path}").content)
                self.assertEqual([button.get("value") for button in window.findall(".//form//button")], ["accept"])
        self.assertEqual(self._open(self.client, f"/release-reviews/{self.review.id}?answer=other").status_code, 200)

    def test_the_accept_window_says_when_releases_are_paused_and_reject_still_works(self) -> None:
        self.product.releases_held = True
        accept = document_fromstring(self._open(self.client, f"/release-reviews/{self.review.id}/accept").content)
        self.assertIn("paused", accept.text_content())
        self.assertFalse(accept.findall(".//form"))
        reject = document_fromstring(self._open(self.client, f"/release-reviews/{self.review.id}/reject").content)
        self.assertTrue(reject.findall(".//form//button[@value='reject']"))

    def test_a_browser_may_send_the_pass_from_another_site(self) -> None:
        asked = {"Origin": TESTING, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
        answer = self.opener.options(f"{self.base_url()}/client-bar", headers=asked)
        self.assertEqual((answer.status_code, answer.text), (204, ""))
        self.assertEqual(answer.headers["Access-Control-Allow-Headers"], "Authorization")

    def test_a_forged_expired_or_borrowed_pass_reads_as_ended(self) -> None:
        good = client_bar.sign_pass(self.review)
        env = self.env(su=True)
        expired = hash_sign(env, client_bar.BAR_SCOPE, self.review.id, expiration=timedelta(seconds=-1))
        borrowed = hash_sign(env, "another-purpose", self.review.id, expiration_hours=1)
        for signed in ("", "x", "not a pass", good[:-4] + "AAAA", expired, borrowed):
            with self.subTest(signed=signed[:12]):
                answer = self._ask(signed)
                self.assertEqual((answer.status_code, answer.json()), (200, {"version": 1, "stage": "ended"}))

    def test_a_pass_cannot_decide_or_open_the_window(self) -> None:
        signed = {"Authorization": f"Bearer {client_bar.sign_pass(self.review)}"}
        review = f"/release-reviews/{self.review.id}"
        for path, data in ((review, None), (f"{review}/accept", None), (f"{review}/decision", {"decision": "accept"})):
            answer = self.url_open(path, data=data, headers=signed, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            self.assertNotEqual(answer.status_code, 200)
        self.env.invalidate_all()
        self.assertFalse(self.review.decision)

    def test_live_is_said_only_while_the_released_site_is_seen_answering(self) -> None:
        row = self._accept(Stands.WAITING)
        self.assertEqual(self._shown()["stage"], "going", "A release the worker is about to take looked stuck.")
        row.write({"stands": "working", "release_switch_sent": True})
        self.assertEqual(self._shown()["stage"], "going")
        row.write({"stands": "done", "release_verdict": "committed", "ended_at": self._ago(minutes=1)})
        self._see(Outcome.HEALTHY, self._ago(minutes=2))
        self.assertEqual(self._shown()["stage"], "going")
        self._see(Outcome.HEALTHY, self._ago(seconds=5))
        shown = self._shown()
        self.assertEqual((shown["stage"], datetime.fromisoformat(shown["at"]).replace(tzinfo=None)), ("live", row.ended_at))
        row.ended_at = self._ago(minutes=30)
        for outcome, checked in ((Outcome.DOWN, self._ago(seconds=5)), (Outcome.HEALTHY, self._ago(minutes=5))):
            self._see(outcome, checked)
            self.assertEqual(self._shown()["stage"], "waiting")
        self._see(Outcome.HEALTHY, self._ago(seconds=5))
        address = str(self.product.public_address)
        self.product.sudo().public_address = "https://new.bikes.example"
        self.assertEqual(self._shown()["stage"], "waiting")
        self.product.sudo().public_address = address
        self.assertEqual(self._shown()["stage"], "live")
        later = self._request("production", BASELINE, stands="working")
        self.assertEqual(self._shown()["stage"], "ended")
        later.stands = "failed"
        self.assertEqual(self._shown()["stage"], "live", "Something that never switched ended the bar.")
        later.release_switch_sent = True
        self.assertEqual(self._shown()["stage"], "ended", "A later switch nobody could confirm still read as live.")
        later.write({"stands": "done", "release_verdict": "committed"})
        self.assertEqual(self._shown()["stage"], "ended")

    def test_the_old_version_is_claimed_only_while_it_is_seen_answering(self) -> None:
        row = self._accept(Stands.FAILED, release_verdict="none", ended_at=self._ago(minutes=1))
        self.assertEqual(self._shown()["stage"], "waiting")
        self._see(Outcome.HEALTHY, self._ago(seconds=5))
        self.assertEqual(self._shown()["stage"], "failed")
        row.write({"release_verdict": "committed", "release_switch_sent": True})
        self.assertEqual(self._shown()["stage"], "waiting")

    def test_a_release_parked_partway_is_not_going_live(self) -> None:
        later = self._ago(hours=-3)
        row = self._accept(Stands.WORKING, waiting_for="Release window", retry_at=later, saved_error="Waiting for release hours.")
        shown = self._shown()
        self.assertEqual((shown["stage"], datetime.fromisoformat(shown["at"]).replace(tzinfo=None)), ("scheduled", later))
        self.product.releases_held = True
        self.assertEqual(self._shown()["stage"], "waiting")
        self.product.releases_held = False
        row.retry_at = self._ago(minutes=1)
        self.assertEqual(self._shown()["stage"], "waiting")
        row.write({"waiting_for": "Director", "retry_at": False, "saved_error": "Releases are on hold."})
        self.assertEqual(self._shown()["stage"], "waiting")

    def test_the_bar_never_describes_a_build_testing_no_longer_runs(self) -> None:
        self.assertTrue(self._shown()["changes"])
        self._request("testing", BASELINE, release_verdict="committed", ended_at=self._ago(minutes=1))
        self.assertEqual(self._shown()["stage"], "ended")
        self._accept(Stands.WAITING)
        shown = self._shown()
        self.assertEqual((shown["changes"], shown["accept"], shown["reject"]), ([], None, None))
        sent = self._open(self.client, f"/release-reviews/{self.review.id}/testing")
        self.assertEqual(urlsplit(sent.headers["Location"]).path, f"/release-reviews/{self.review.id}")
        self.assertNotIn(TESTING, sent.headers["Location"])

    def test_a_website_is_shown_below_the_bar_and_can_only_be_its_own_testing_site(self) -> None:
        self.product.sudo().description = {"database": {"image": "postgres:18"}}
        self.review.changes = "The parts list shows [prices](/parts)\nFaster pages."
        answer = self._open(self.client, f"/release-reviews/{self.review.id}/testing")
        page = document_fromstring(answer.content)
        self.assertEqual([frame.get("src") for frame in page.iter("iframe")], [f"{TESTING}/parts"])
        self.assertIn(f"frame-src {TESTING};", answer.headers["Content-Security-Policy"])
        self.assertEqual([link.get("href") for link in page.iter("a") if link.get("target") == "site"], [f"{TESTING}/parts"])
        buttons = [link.get("href") for link in page.iter("a") if link.get("data-answer")]
        shown = self._shown()
        self.assertEqual(buttons, [shown["accept"], shown["reject"]])
        (signed,) = (signed for element in page.iter("div") if (signed := element.get("data-pass")))
        self.assertEqual(self._ask(signed).json(), shown)
        (sandbox,) = (str(frame.get("sandbox")).split() for frame in page.iter("iframe"))
        self.assertIn("allow-scripts", sandbox)
        self.assertFalse([allowed for allowed in sandbox if "top-navigation" in allowed], "The site could move the page.")
        self.assertEqual(self._open(self.other, f"/release-reviews/{self.review.id}/testing").status_code, 404)

    def test_a_website_page_follows_the_release_and_then_ends(self) -> None:
        self.product.sudo().description = {"database": {"image": "postgres:18"}}
        self._accept(Stands.WAITING)
        page = document_fromstring(self._open(self.client, f"/release-reviews/{self.review.id}/testing").content)
        self.assertFalse([link for link in page.iter("a") if link.get("data-answer")])
        self.assertTrue(list(page.iter("iframe")))
        self.review.decision = "reject"
        ended = self._open(self.client, f"/release-reviews/{self.review.id}/testing")
        self.assertEqual(urlsplit(ended.headers["Location"]).path, f"/release-reviews/{self.review.id}")

    def test_a_testing_address_with_a_path_still_matches_the_browser(self) -> None:
        self.product.sudo().testing_address = "https://Testing.Bikes.example:443/shop/"
        self.assertEqual(self._ask(client_bar.sign_pass(self.review)).headers["Access-Control-Allow-Origin"], TESTING)
        sent = self._open(self.client, f"/release-reviews/{self.review.id}/testing")
        self.assertTrue(sent.headers["Location"].startswith(f"{TESTING}/environment_banner/review#"))

    def _offered(self) -> list[str]:
        page = document_fromstring(self._open(self.client, f"/release-reviews/{self.review.id}").content)
        return [str(link.get("href")).rpartition("/")[2] for link in page.findall(".//section//a[@class]")]

    def test_the_release_page_leads_to_testing_only_while_the_version_is_there(self) -> None:
        self.assertEqual(self._offered(), ["odoo", "accept", "reject"])
        self.review.invited_at = self._ago(hours=25)
        self.assertEqual(self._offered(), ["reject"], "An expired question led nowhere.")
        self.review.invited_at = self._ago(hours=1)
        self.product.sudo().testing_address = False
        self.assertEqual(self._offered(), ["accept", "reject"])

    def test_a_testing_site_without_the_bar_leaves_the_answer_on_the_releases_own_page(self) -> None:
        page = f"/release-reviews/{self.review.id}"
        self.review.changes = "[Each part shows which bikes it fits.](/odoo/parts)"
        missing: tuple[dict[str, Any], ...] = (
            {"return_value": self._answers(HTTPStatus.NOT_FOUND)},
            {"return_value": self._answers(HTTPStatus.SEE_OTHER)},
            {"return_value": self._answers(HTTPStatus.OK, "Sign in")},
            {"side_effect": RequestException("No answer")},
        )
        for answer in missing:
            with self.subTest(answer=answer), patch.object(client_bar, "get", **answer) as asked:
                self.assertEqual(self._open(self.client, f"{page}/testing").headers["Location"], page)
                asked.assert_called_once()
                self.assertEqual(self._offered(), ["odoo", "accept", "reject"])
                asked.assert_called_once()
        self.product.sudo().description = {"database": {"image": "postgres:18"}}
        self.bar.reset_mock()
        self.assertEqual(self._open(self.client, f"{page}/testing").status_code, HTTPStatus.OK)
        self.bar.assert_not_called()

    def test_a_waiting_client_gets_one_email_that_leads_to_testing(self) -> None:
        contact = self.client["partner_id"]
        contact.email = "client@bikes.example"
        self.env.company["email"] = "shop@launchplane.example"
        self.review.changes = "[Each part shows which bikes it fits.](/odoo/parts)"
        self.review["notice_id"] = self.env["mail.message"].create({"body": "Release"})
        registry, stopped = self.env.registry, Event()
        with patch.object(type(self.env["ir.mail_server"]), "send_email") as send:
            client_email.send_waiting_emails(registry, stopped)
            send.assert_not_called()
            with patch.object(client_email, "read_mail_key", return_value="fixture-key"):
                contact.email = "client@bikes.example, someone@else.example"
                client_email.send_waiting_emails(registry, stopped)
                contact.email = "client@bikes.example"
                self.client["group_ids"] = [fields.Command.unlink(self.env.ref("launchplane.group_client").ids[0])]
                client_email.send_waiting_emails(registry, stopped)
                send.assert_not_called()
                self.client["group_ids"] = [fields.Command.link(self.env.ref("launchplane.group_client").ids[0])]
                send.side_effect = ConnectionError("fixture")
                client_email.send_waiting_emails(registry, stopped)
                self.env.invalidate_all()
                self.assertFalse(self.review["emailed_at"])
                send.side_effect = None
                send.reset_mock()
                client_email.send_waiting_emails(registry, stopped)
                self.env.invalidate_all()
                refreshed = self.review.copy()
                client_email.send_waiting_emails(registry, stopped)
        send.assert_called_once()
        message = send.call_args.args[0]
        self.assertEqual(message["To"], "client@bikes.example")
        self.assertIn(self.product.display_name, message["Subject"])
        html = next(part for part in message.walk() if part.get_content_type() == "text/html").get_content()
        body = document_fromstring(html)
        self.assertIn("Each part shows which bikes it fits.", body.text_content())
        self.assertNotIn("/odoo/parts", html)
        address = f"{self.base_url()}/release-reviews/{self.review.id}/testing"
        self.assertEqual([link.get("href") for link in body.iter("a")], [address])
        followed = self._open(self.client, urlsplit(address).path).headers["Location"]
        self.assertEqual(urlsplit(followed).path, f"/release-reviews/{refreshed.id}/testing")
        refreshed.build = BASELINE
        self.assertNotIn(str(refreshed.id), urlsplit(self._open(self.client, urlsplit(address).path).headers["Location"]).path)

    def test_a_rejection_is_confirmed_without_buttons_until_testing_moves_on(self) -> None:
        self.review.write({"decision": "reject", "reason": "Wrong bike"})
        shown = self._shown()
        self.assertEqual((shown["stage"], shown["accept"], shown["reject"], shown["changes"]), ("rejected", None, None, []))
        self._request("testing", BASELINE, release_verdict="committed", ended_at=self._ago(minutes=1))
        self.assertEqual(self._shown(), {"version": 1, "stage": "ended"})

    def test_the_bar_ends_with_the_review(self) -> None:
        changes: tuple[dict[str, Any], ...] = (
            {"decision": "reject", "reason": "Wrong bike", "temporary_hotfix": True},
            {"invited_at": self._ago(hours=25)},
            {"client_id": self.other["partner_id"].id},
            {"temporary_hotfix": True},
        )
        for change in changes:
            before = {name: self.review[name] for name in change}
            with self.subTest(change=change):
                self.review.write(change)
                self.assertEqual(self._shown(), {"version": 1, "stage": "ended"})
            self.review.write({name: getattr(value, "id", value) for name, value in before.items()})
