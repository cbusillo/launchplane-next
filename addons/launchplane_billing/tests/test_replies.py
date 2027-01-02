import os
from typing import Any, cast
from unittest.mock import patch

from odoo import fields
from odoo.addons.mail_resend_inbound import resend_api  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.addons.mail_resend_inbound.tests.fixtures.resend import FakeResend  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.tests import new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import file_open, mute_logger

from ..billing import SENT
from ..replies import ANSWER
from .cases import BillingCase

CLIENT, STRANGER = "billing-first@example.test", "stranger@elsewhere.test"
ONLY_THE_KEY = {"PLATFORM_INSTANCE": "prod", "RESEND_INBOUND_API_KEY": "fixture-key"}
# A mail service may have put its own ID on the email that is answered.
REPLACED = "<replaced@service.test>"
PASSED = {"spf": "pass", "dkim": "pass", "dmarc": "pass"}


class TestReplies(BillingCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.env.company["email"] = "office@launchplane.example"
        cls.clients["first"]["partner_id"]["email"] = CLIENT
        cls.clients["second"]["partner_id"]["email"] = "billing-second@example.test"
        roles = "launchplane.group_director,base.group_system"
        cls.director = cast(Any, new_test_user(cls.env, login="replies-director", groups=roles))
        parameters: Any = cls.env["ir.config_parameter"]
        parameters.set_int("launchplane.production_admin", cls.director.id)
        cls.agreement, cls.invoice = (cls.papers["first"][name] for name in ("agreement", "invoice"))

    def setUp(self) -> None:
        super().setUp()
        self.resend = cast(Any, FakeResend())
        requests: Any = cast(Any, resend_api).requests
        case = cast(Any, self)
        case.startPatcher(patch.dict(os.environ, ONLY_THE_KEY))
        case.startPatcher(patch.object(requests, "get", side_effect=self.resend.get))

    def _sent(self, paper: Any) -> str:  # noqa: ANN401 Odoo's own record
        return paper.message_post(body="Here it is", message_type="comment", subtype_xmlid="mail.mt_comment").message_id

    def _arrives(
        self, name: str, answers: str, *, sender: str = CLIENT, authentication: dict[str, str] | None = PASSED, extra: str = ""
    ) -> None:
        lines = [f"From: {sender}", "To: billing@in.launchplane.example", "Subject: Re: a paper", f"Message-ID: <{name}@mail.test>"]
        lines += [f"In-Reply-To: {REPLACED}", f"References: {answers} {REPLACED}"] if answers else []
        original = "\r\n".join([*lines, *([extra] if extra else []), "Content-Type: text/plain", "", "I accept, please start.", ""])
        more = {"authentication": authentication} if authentication else {}
        self.resend.receive(name, original.encode(), **more)

    def _fetch(self) -> dict[str, str]:
        with mute_logger("odoo.addons.mail_resend_inbound.models.mail_resend_inbound"):
            for job in ("ir_cron_catch_up", "ir_cron_process_received"):
                scheduled: Any = self.env.ref(f"mail_resend_inbound.{job}")
                scheduled.method_direct_trigger()
        self.env.invalidate_all()
        return {row["resend_id"]: row["state"] for row in self.env["mail.resend.inbound"].search([])}

    def _replies(self, paper: Any) -> Any:  # noqa: ANN401 Odoo's own records
        return paper.message_ids.filtered_domain([("message_type", "=", "email")])

    def _reminders(self, paper: Any) -> Any:  # noqa: ANN401 Odoo's own records
        return paper.activity_search([ANSWER])

    def test_a_clients_reply_lands_on_its_paper_and_on_the_directors_clock(self) -> None:
        for paper in (self.agreement, self.invoice):
            self._arrives(paper._name, self._sent(paper))
        self.assertEqual(set(self._fetch().values()), {"done"})
        for paper in (self.agreement, self.invoice):
            with self.subTest(paper=paper._name):
                reply = self._replies(paper)
                self.assertEqual(reply.author_id, self.clients["first"]["partner_id"])
                self.assertTrue(reply.filtered_domain(SENT))
                self.assertEqual(self._reminders(paper).user_id, self.director)
        self.assertEqual((self.agreement.state, bool(self.agreement.signature)), ("sent", False), "Nobody signs by email.")
        self.assertFalse(self.env["launchplane.billing.email"].search_count([]))

    def test_nobody_else_reaches_a_paper(self) -> None:
        answers = self._sent(self.invoice)
        other = self._sent(self.papers["second"]["invoice"])
        elsewhere = self.env["res.partner"].create({"name": "Not a paper"})
        cases: dict[str, tuple[str, dict[str, Any]]] = {
            "stranger": (answers, {"sender": STRANGER}),
            "other-client": (answers, {"sender": "billing-second@example.test"}),
            "other-paper": (other, {}),
            "not-proven": (answers, {"authentication": PASSED | {"dmarc": "fail"}}),
            "nothing-checked": (answers, {"authentication": None}),
            "two-senders": (answers, {"sender": f"{CLIENT}, {STRANGER}"}),
            "two-lines": (answers, {"extra": f"From: {STRANGER}"}),
            "empty-second-line": (answers, {"extra": "From:"}),
            "dressed-up": (answers, {"sender": f'"{CLIENT}" <{STRANGER}>'}),
            "not-a-paper": (self._sent(elsewhere), {}),
            "new-mail": ("", {}),
        }
        for name, (message, more) in cases.items():
            self._arrives(name, message, **more)
        states = self._fetch()

        self.assertEqual(set(states), set(cases))
        self.assertEqual({name: state for name, state in states.items() if state not in ("rejected", "no_address")}, {})
        for paper in (self.invoice, self.papers["second"]["invoice"], elsewhere):
            self.assertFalse(self._replies(paper))
        self.assertFalse(self._reminders(self.invoice))
        self._sign_in("first")
        asked: dict[str, Any] = {"model": "mail.resend.inbound", "method": "search_read", "args": [], "kwargs": {}}
        self.assertIn("error", self._call("/web/dataset/call_kw", asked))

    def test_a_caller_can_not_claim_to_be_the_client(self) -> None:
        raw = f"From: {CLIENT}\r\nTo: x@x.test\r\nMessage-ID: <forged@x.test>\r\nReferences: {self._sent(self.invoice)}\r\n\r\nPaid"
        for claimed in ({}, {"received_from": CLIENT}):
            self.env["mail.thread"].with_context(**claimed).message_process(None, raw.encode())  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertFalse(self._replies(self.invoice))

    def test_a_reply_to_a_paper_that_is_gone_makes_no_new_one(self) -> None:
        draft = self.agreement.copy()
        self._arrives("late", self._sent(draft))
        draft.unlink()
        before = self.env["sale.order"].search_count([])
        self.assertNotEqual(self._fetch()["late"], "done")
        self.assertEqual(self.env["sale.order"].search_count([]), before)

    def test_an_email_that_is_fetched_twice_lands_once(self) -> None:
        self._arrives("once", self._sent(self.invoice))
        self._fetch()
        self._fetch()
        # As after a stop between handing it over and saying so.
        self.env["mail.resend.inbound"].search([]).write({"state": "waiting", "next_try": False})
        self._fetch()
        self.assertEqual(len(self._replies(self.invoice)), 1)

    def test_a_cleaned_copy_keeps_no_received_email(self) -> None:
        self._arrives("private", "", sender=STRANGER)
        self._fetch()
        files = self.env["ir.attachment"].sudo()
        kept: list[Any] = [("res_model", "=", "mail.resend.inbound"), ("res_field", "!=", False)]
        self.assertTrue(files.search_count(kept))
        database: Any = self.env.cr
        with file_open("launchplane_billing/data/neutralize.sql") as cleaning:
            database.execute(cleaning.read())
        self.env.invalidate_all()
        self.assertFalse(files.search_count(kept) or self.env["mail.resend.inbound"].search_count([]))

    def test_what_a_client_writes_on_the_page_reminds_once(self) -> None:
        self._sign_in("first")
        said = {"thread_model": "account.move", "thread_id": self.invoice.id}
        for words in ("A question", "And another"):
            data = {"body": words, "message_type": "comment", "subtype_xmlid": "mail.mt_comment"}
            self.assertNotIn("error", self._call("/mail/message/post", said | {"post_data": data}))
        self.env.invalidate_all()
        reminder = self._reminders(self.invoice)
        self.assertEqual((len(reminder), reminder.date_deadline), (1, fields.Date.context_today(self.invoice)))
        self._sent(self.papers["second"]["invoice"])
        self.assertFalse(self._reminders(self.papers["second"]["invoice"]), "The Director's own words need no reminder.")
