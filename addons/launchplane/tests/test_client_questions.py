from contextlib import nullcontext
from http import HTTPStatus
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from lxml.html import document_fromstring
from odoo import models

from launchplane.git_host import MergeHost

from .. import merges
from ..client_questions import ClientQuestion
from ..merges import MergeReceipt
from ..preview_idle import PreviewReading
from ..reports import Product
from ..requests import records
from ..signin import STARTS
from .test_client_bar import ClientBarCase
from .test_merges import BASE, BUILD, CHANGE, FIXTURE, HEAD, LANDED

TITLE = "Order totals include shipping."


class TestClientQuestions(ClientBarCase):
    def setUp(self) -> None:
        super().setUp()
        self.change = self._ask(CHANGE.number)

    def _ask(self, number: int, **values: object) -> MergeReceipt:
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
        call = {"model": model, "method": method, "args": args, "kwargs": named}
        sent = {"jsonrpc": "2.0", "method": "call", "params": call}
        return self.url_open("/web/dataset/call_kw", json=sent).json()  # pyright: ignore[reportUnknownMemberType]

    def _site(self, person: models.BaseModel, product: Product | None = None) -> dict[str, list[tuple[str, str]]]:
        self.authenticate(person["login"], person["login"])  # pyright: ignore[reportUnknownMemberType]
        words = {"fields": {"changes": {}, "answer": {}}}
        lists = {"site_waiting": words, "site_answers": words}
        site = (product or self.product).ids
        (shown,) = self._call("launchplane.product", "web_read", site, specification=lists)["result"]
        return {name: [(row["changes"].splitlines()[0], row["answer"]) for row in shown[name]] for name in lists}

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

    def test_one_site_page_shows_every_question_and_nobody_elses(self) -> None:
        theirs = records(self.env, Product).create(
            [{"name": "bar-theirs", "client_id": self.other["partner_id"].id, "responsible_id": self.env.uid}]
        )
        self._ask(7, product_id=theirs.id, client_id=self.other["partner_id"].id, title="Someone else's change")
        release = "• Each part shows which bikes it fits."
        self.assertEqual(self._site(self.client), {"site_waiting": [(release, ""), (TITLE, "")], "site_answers": []})
        mine = self._call("launchplane.client.question", "search_read", [], ["changes"])["result"]
        self.assertNotIn("Someone else's change", [row["changes"] for row in mine])
        self.assertIn("error", self._call("launchplane.merge.receipt", "search_read", [], ["head"]))
        self.assertEqual(self._site(self.other, theirs)["site_waiting"], [("Someone else's change", "")])
        self.assertIn("error", self._call("launchplane.product", "web_read", self.product.ids, specification={"site_waiting": {}}))

    def test_a_question_that_no_longer_counts_does_not_wait(self) -> None:
        self.change.finished = True
        self.review.invited_at = self._ago(hours=25)
        self.assertEqual(self._site(self.client), {"site_waiting": [], "site_answers": []})
        self._ask(CHANGE.number, head=LANDED)
        self.assertEqual(self._site(self.client)["site_waiting"], [(TITLE, "")])

    def _send(self, answer: str, **values: str) -> int:
        path = f"/change-reviews/{self.change.id}/{answer}"
        form = document_fromstring(self._open(self.client, path).content).find(".//form")
        if form is None:
            raise AssertionError("The card asks nothing.")
        sent = {str(field.get("name")): field.get("value") for field in form.findall(".//input")}
        reply = self.url_open(form.get("action"), data=sent | values, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()
        return reply.status_code

    def test_not_right_needs_the_clients_words_and_can_be_taken_back_on_the_site_page(self) -> None:
        self.assertEqual(self._send("decline", reason="  "), HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertFalse(self.change.finished)
        self.assertEqual(self._send("decline", reason="The total is wrong"), HTTPStatus.SEE_OTHER)
        self.assertEqual(self.change.declined_because, "The total is wrong")
        shown = self._site(self.client)
        self.assertNotIn((TITLE, ""), shown["site_waiting"])
        self.assertEqual([title for title, _answer in shown["site_answers"]], [TITLE])
        host = Mock(spec=MergeHost, identity=FIXTURE)
        host.change.return_value = CHANGE
        question = records(self.env, ClientQuestion).search([("change_id", "=", self.change.id)])
        with patch.object(merges, "review_host", return_value=nullcontext(host)):
            self.assertNotIn("error", self._call("launchplane.client.question", "action_undo", question.ids))
        self.env.invalidate_all()
        shown = self._site(self.client)
        self.assertIn((TITLE, ""), shown["site_waiting"])
        self.assertEqual(shown["site_answers"], [])

    def test_looks_right_and_accept_stay_on_the_site_page_as_answers(self) -> None:
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(self._send("approve"), HTTPStatus.SEE_OTHER)
        self.review.write({"decision": "reject", "reason": "Wrong bike", "decided_by_id": self.client.id})
        shown = self._site(self.client)
        self.assertEqual(shown["site_waiting"], [])
        self.assertEqual(len(shown["site_answers"]), 2)
        self.assertTrue(all(answer for _title, answer in shown["site_answers"]))

    def test_no_other_site_can_lay_its_page_over_an_answer(self) -> None:
        for path in (f"/change-reviews/{self.change.id}", f"/change-reviews/{self.change.id}/approve"):
            self.assertEqual(self._open(self.client, path).headers["X-Frame-Options"], "DENY")
            self.assertEqual(self._open(self.other, path).status_code, HTTPStatus.NOT_FOUND)
