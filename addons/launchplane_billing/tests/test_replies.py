import os
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import fields
from odoo.addons.launchplane.client_email import own_addresses
from odoo.addons.mail_resend_inbound import resend_api  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.addons.mail_resend_inbound.tests.fixtures.resend import FakeResend  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.exceptions import UserError
from odoo.tests import Form, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import file_open, mute_logger

from ..billing import SENT
from ..emails import MAILBOX, paper_tag
from ..replies import ANSWER
from .cases import BillingCase

CLIENT, STRANGER = "billing-first@example.test", "stranger@elsewhere.test"
ONLY_THE_KEY = {"PLATFORM_INSTANCE": "prod", "RESEND_INBOUND_API_KEY": "fixture-key"}
# Resend's own ID for our email. It is all that a reply names.
REPLACED = "<010001a2d6b1bcdd-22ef6c09-c06e-4558-8d48-0f834f8297a8-000000@email.amazonses.com>"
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

    def _message_on(self, record: Any) -> str:  # noqa: ANN401 Odoo's own record
        return record.message_post(body="Here it is", message_type="comment", subtype_xmlid="mail.mt_comment").message_id

    def _address(self, paper: Any) -> str:  # noqa: ANN401 Odoo's own record
        return own_addresses(self.env, MAILBOX, paper_tag(paper))[1]

    def _arrives(
        self,
        name: str,
        to: str,
        *,
        sender: str = CLIENT,
        authentication: dict[str, str] | None = PASSED,
        extra: str = "",
        answers: str = REPLACED,
    ) -> None:
        lines = [f"From: {sender}", f"To: {to}", "Subject: Re: a paper", f"Message-ID: <{name}@mail.test>"]
        lines += [f"In-Reply-To: {answers}", f"References: {answers}"]
        original = "\r\n".join([*lines, *([extra] if extra else []), "Content-Type: text/plain", "", "I accept, please start.", ""])
        more = {"authentication": authentication} if authentication else {}
        self.resend.receive(name, original.encode(), to=[to], **more)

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
            self._arrives(paper._name, self._address(paper))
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
        address, other = (self._address(self.papers[name]["invoice"]) for name in ("first", "second"))
        plain = own_addresses(self.env, MAILBOX)[1]
        elsewhere: Any = self.env["res.partner"].create({"name": "Not a paper"})
        cases: dict[str, tuple[str, dict[str, Any]]] = {
            "stranger": (address, {"sender": STRANGER}),
            "stranger-guesses": (plain.replace("@", "+invoice-999999999@"), {"sender": STRANGER}),
            "other-client": (address, {"sender": "billing-second@example.test"}),
            "other-paper": (other, {}),
            "not-proven": (address, {"authentication": PASSED | {"dmarc": "fail"}}),
            "nothing-checked": (address, {"authentication": None}),
            "two-senders": (address, {"sender": f"{CLIENT}, {STRANGER}"}),
            "two-lines": (address, {"extra": f"From: {STRANGER}"}),
            "empty-second-line": (address, {"extra": "From:"}),
            "dressed-up": (address, {"sender": f'"{CLIENT}" <{STRANGER}>'}),
            "not-a-paper": (plain, {"answers": self._message_on(elsewhere)}),
            "a-strangers-known-answer": (plain, {"sender": STRANGER, "answers": self._message_on(self.invoice)}),
            "no-such-paper": (plain.replace("@", "+order-999999999@"), {}),
            "no-such-kind": (plain.replace("@", "+partner-1@"), {}),
            "two-papers": (f"{address}, {self._address(self.agreement)}", {}),
            "new-mail": (plain, {}),
        }
        for name, (to, more) in cases.items():
            self._arrives(name, to, **more)
        before: Any = self.env["mail.mail"].search([])
        states = self._fetch()

        self.assertEqual(set(states), set(cases))
        self.assertEqual({name: state for name, state in states.items() if state not in ("rejected", "no_address")}, {})
        for paper in (self.invoice, self.papers["second"]["invoice"], elsewhere):
            self.assertFalse(self._replies(paper))
        self.assertFalse(self._reminders(self.invoice))
        self.assertFalse(self._replies(self.agreement))
        # An answer would tell a guesser which numbers are real. An administrator may be reminded.
        answers: Any = self.env["mail.mail"].search([]) - before
        told = " ".join([*(mail.email_to or "" for mail in answers), *answers.recipient_ids.mapped("email")])
        for writer in (STRANGER, CLIENT, "billing-second@example.test"):
            self.assertNotIn(writer, told)
        self._sign_in("first")
        asked: dict[str, Any] = {"model": "mail.resend.inbound", "method": "search_read", "args": [], "kwargs": {}}
        self.assertIn("error", self._call("/web/dataset/call_kw", asked))

    def test_a_caller_can_not_claim_to_be_the_client(self) -> None:
        known = self._message_on(self.invoice)
        raw = f"From: {CLIENT}\r\nTo: x@x.test\r\nMessage-ID: <forged@x.test>\r\nReferences: {known}\r\n\r\nPaid"
        claims: list[dict[str, Any]] = [{}, {"received_from": CLIENT}]
        claims.append(claims[1] | {"answered_paper": ("account.move", self.invoice.id)})
        gateway: Any = self.env["mail.thread"]
        for claimed in claims:
            gateway.with_context(**claimed).message_process(None, raw.encode())
        self.assertFalse(self._replies(self.invoice))

    def test_a_reply_to_a_paper_that_is_gone_makes_no_new_one(self) -> None:
        draft = self.agreement.copy()
        self._arrives("late", self._address(draft))
        draft.unlink()
        before = self.env["sale.order"].search_count([])
        self.assertNotEqual(self._fetch()["late"], "done")
        self.assertEqual(self.env["sale.order"].search_count([]), before)

    def test_an_email_that_is_fetched_twice_lands_once(self) -> None:
        self._arrives("once", self._address(self.invoice))
        self._fetch()
        self._fetch()
        # As after a stop between handing it over and saying so.
        self.env["mail.resend.inbound"].search([]).write({"state": "waiting", "next_try": False})
        self._fetch()
        self.assertEqual(len(self._replies(self.invoice)), 1)

    def _own_paper(self) -> Any:  # noqa: ANN401 Odoo's own record
        self.director.partner_id.email = "director@example.test"
        paper = self.agreement.copy({"partner_id": self.director.partner_id.id})
        paper.action_quotation_sent()
        return paper

    def test_the_next_send_after_a_reply_starts_with_the_client_alone(self) -> None:
        own = self._own_paper()
        for paper in (self.agreement, self.invoice, own):
            self._arrives(f"to-{paper._name}-{paper.id}", self._address(paper), sender=paper.partner_id.email)
        self.assertEqual(set(self._fetch().values()), {"done"})
        # A reply that came before this rule still carries the address.
        for paper in (self.agreement, self.invoice, own):
            self._replies(paper).incoming_email_to = self._address(paper)
        contacts: Any = self.env["res.partner"]
        before = contacts.search_count([])
        for paper in (self.agreement, self.invoice, own):
            with self.subTest(paper=paper.name):
                opened = paper.with_user(self.director)
                if paper == self.invoice:
                    sending: Any = self.env["account.move.send.wizard"].with_user(self.director)
                    self.assertEqual(sending.create([{"move_id": paper.id}]).mail_partner_ids, paper.partner_id)
                window = (opened.action_send_statement if paper == self.invoice else opened.action_quotation_send)()["context"]
                composer: Any = self.env["mail.compose.message"].with_user(self.director)
                with Form(composer.with_context(**window)) as form:
                    self.assertEqual(cast(Any, form).partner_ids.ids, paper.partner_id.ids)
                offered = opened._message_get_suggested_recipients(reply_discussion=True, no_create=False)
                self.assertFalse([each for each in offered if "@in." in str(each["email"])])
        self.assertEqual(contacts.search_count([]), before, "No address of ours may become a contact.")

    def test_a_paper_is_never_sent_to_an_address_of_ours(self) -> None:
        ours = self.env["res.partner"].create([{"name": "Ours", "email": self._address(self.agreement)}])
        composer: Any = self.env["mail.compose.message"]
        window = composer.with_context(**self.agreement.action_quotation_send()["context"]).create([{}])
        window.partner_ids = ours
        with TestCase.assertRaisesRegex(self, UserError, "can only go to"):
            window.action_send_mail()
        self.assertFalse(self.agreement.launchplane_email_id)

    # As for the first real reply, which came before the address named its paper.
    def test_an_administrator_can_give_a_waiting_reply_its_paper(self) -> None:
        self._arrives("early", own_addresses(self.env, MAILBOX)[1])
        self.assertEqual(self._fetch()["early"], "no_address")
        waiting: Any = self.env["mail.resend.inbound"].search([])
        waiting.delivered_to = self._address(self.agreement)
        waiting.action_process()
        self.assertEqual(self._fetch()["early"], "done")
        self.assertEqual(len(self._replies(self.agreement)), 1)

    def test_a_cleaned_copy_keeps_no_received_email(self) -> None:
        self._arrives("private", own_addresses(self.env, MAILBOX)[1], sender=STRANGER)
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
        self._message_on(self.papers["second"]["invoice"])
        self.assertFalse(self._reminders(self.papers["second"]["invoice"]), "The Director's own words need no reminder.")
