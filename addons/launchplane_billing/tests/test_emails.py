import os
from datetime import timedelta
from pathlib import Path
from smtplib import SMTPDataError, SMTPRecipientsRefused
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo.addons.launchplane import client_email
from odoo.addons.launchplane.tests import test_release_reviews
from odoo.addons.launchplane.tests.test_client_bar import ClientBarCase
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tests import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.instance import SITE_LANE_VARIABLE

from .. import emails
from .cases import BillingCase


class TestBillingEmails(BillingCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.env.company["email"] = "office@launchplane.example"
        for user in cls.clients.values():
            user["partner_id"]["email"] = f"{user['login']}@example.test"
        cls.invoice: Any = cls.papers["first"]["invoice"]

    def _work(self, key: str = "fixture-key", problem: Exception | None = None) -> list[Any]:
        self.env.flush_all()
        server = type(self.env["ir.mail_server"])
        with (
            patch.object(emails, "read_mail_key", return_value=key),
            patch.object(server, "send_email", side_effect=problem) as send,
        ):
            emails.send_billing_emails(self.env.registry, Event())
        self.env.invalidate_all()
        return [call.args[0] for call in send.call_args_list]

    def _later(self) -> None:
        self.invoice.launchplane_email_id.sudo().next_try_at = False

    def test_one_press_sends_one_email_and_only_then_says_sent(self) -> None:
        before = self.env["mail.mail"].search_count([])
        link = self._email_button(self.invoice)
        self.assertEqual((self.invoice.launchplane_email_stands, self.invoice.is_move_sent), ("waiting", False))
        (message,) = self._work()
        self.assertEqual((message["To"], message["Reply-To"]), ("billing-first@example.test", "billing@in.launchplane.example"))
        self.assertIn("<billing@launchplane.example>", message["From"])
        self.assertTrue(message["Resend-Idempotency-Key"])
        known = self.invoice.launchplane_email_id.sudo().message_id.message_id
        self.assertEqual((message["Message-ID"], message["References"]), (known, known), "Odoo finds the paper of a reply by this.")
        self.assertIn(f"{self.invoice.name.replace('/', '_')}.pdf", [part.get_filename() for part in message.walk()])
        self.assertTrue(link.endswith(f"/my/invoices/{self.invoice.id}"))
        self.assertEqual((self.invoice.launchplane_email_stands, self.invoice.is_move_sent), ("sent", True))
        self.assertEqual(self._work(), [])
        self.assertEqual(self.env["mail.mail"].search_count([]), before, "Odoo's own mail must stay off.")

    def test_a_refusal_or_a_missing_key_shows_on_the_paper(self) -> None:
        agreement = self.papers["first"]["agreement"].copy()
        unverified = SMTPDataError(550, b"Domain not verified")
        for key, problem, words in (("", None, "no key"), ("fixture-key", unverified, "Domain not verified")):
            for paper in (self.invoice, agreement):
                self._email_button(paper)
            self._work(key, problem)
            for paper in (self.invoice, agreement):
                with self.subTest(words=words, paper=paper.name):
                    self.assertEqual(paper.launchplane_email_stands, "refused")
                    self.assertIn(words, paper.launchplane_email_problem)
            self.assertEqual((self.invoice.is_move_sent, agreement.state), (False, "draft"))
        agreement.action_try_email_again()
        self.assertEqual((agreement.state, len(self._work())), ("sent", 1))

    def test_a_restart_or_a_broken_line_never_sends_a_second_email(self) -> None:
        self._email_button(self.invoice)
        tried = [self._work(problem=ConnectionError("fixture"))]
        self.assertEqual(self._work(), [], "It waits a minute before it tries again.")
        self._later()
        self.invoice.launchplane_email_id.sudo().stands = "sending"
        tried.append(self._work())
        self.assertEqual(len({message["Resend-Idempotency-Key"] for (message,) in tried}), 1)
        self.assertEqual(self.invoice.launchplane_email_stands, "sent")
        self._email_button(self.invoice)
        row = self.invoice.launchplane_email_id.sudo()
        row.write({"stands": "sending", "started_at": emails.right_now() - timedelta(days=2)})
        self.assertEqual((self._work(), self.invoice.launchplane_email_stands), ([], "unsure"))
        with TestCase.assertRaisesRegex(self, UserError, "Ask the Client"):
            self.invoice.action_try_email_again()

    def test_a_try_that_waited_more_than_a_day_never_sends_again(self) -> None:
        self._email_button(self.invoice)
        self._work(problem=ConnectionError("fixture"))
        self.invoice.launchplane_email_id.sudo().write({"next_try_at": False, "started_at": emails.right_now() - timedelta(days=2)})
        self.assertEqual((self._work(), self.invoice.launchplane_email_stands), ([], "unsure"))

    def test_a_refusal_after_an_unanswered_try_never_says_not_sent(self) -> None:
        self._email_button(self.invoice)
        self._work(problem=ConnectionError("fixture"))
        self._later()
        self._work(problem=SMTPRecipientsRefused({"billing-first@example.test": (550, b"No")}))
        self.assertEqual(self.invoice.launchplane_email_stands, "unsure")
        self.assertIn("refused the Client's address", self.invoice.launchplane_email_problem)

    def test_a_paper_the_client_can_no_longer_open_is_not_sent(self) -> None:
        self._email_button(self.invoice)
        self.invoice.button_draft()
        self.assertEqual((self._work(), self.invoice.launchplane_email_stands), ([], "refused"))

    def test_trying_again_on_a_copy_only_shows_the_email(self) -> None:
        self._email_button(self.invoice)
        self._work(key="")
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "preview"}):
            self.invoice.action_try_email_again()
        self.env.invalidate_all()
        self.assertEqual(self.invoice.launchplane_email_stands, "copy")

    def test_it_gives_up_after_a_few_tries(self) -> None:
        self._email_button(self.invoice)
        for _try in range(emails.MOST_TRIES):
            self.assertEqual(len(self._work(problem=ConnectionError("fixture"))), 1)
            self._later()
        self.assertEqual((self.invoice.launchplane_email_stands, self._work()), ("unsure", []), "The last try may have got through.")
        name = self.invoice.launchplane_email_id.sudo().resend_name()
        self.invoice.action_try_email_again()
        self.assertIn(name, self._work()[0]["Resend-Idempotency-Key"])

    def test_only_a_new_try_after_a_refusal_is_a_new_email_to_resend(self) -> None:
        names: list[str] = []
        for paper in (self.invoice, self.invoice, self.papers["first"]["agreement"]):
            self._email_button(paper)
            (refused,) = self._work(problem=SMTPDataError(550, b"No"))
            paper.action_try_email_again()
            (sent,) = self._work()
            names += [refused["Resend-Idempotency-Key"], sent["Resend-Idempotency-Key"]]
        self.assertEqual(len(set(names)), 6)

    def test_a_number_given_out_again_after_a_backup_is_another_email_to_resend(self) -> None:
        self._email_button(self.invoice)
        row = self.invoice.launchplane_email_id.sudo()
        first = row.resend_name()
        self.assertEqual(row.resend_name(), first)
        row.flush_recordset()
        database: Any = self.env.cr
        database.execute(
            "UPDATE launchplane_billing_email SET create_date = create_date - interval '1 hour' WHERE id = %s", [row.id]
        )
        row.invalidate_recordset()
        self.assertNotEqual(row.resend_name(), first)

    def test_a_copy_of_a_month_of_billing_passes_the_cleaning_and_its_check(self) -> None:
        agreement = self.papers["first"]["agreement"]
        self._sign_in("first")
        self.assertNotIn("error", self._sign(agreement)["result"])
        for stands in ("waiting", "sending", "sent", "refused", "unsure", "copy"):
            self._email_button(self.invoice)
            self.invoice.launchplane_email_id.sudo().write({"stands": stands, "tries": 1, "started_at": emails.right_now()})
        payment = {"payment_type": "inbound", "partner_type": "customer", "partner_id": self.invoice.partner_id.id, "amount": 100}
        paid: Any = self.env["account.payment"].create([payment])
        paid.action_post()
        self.env.flush_all()
        test_release_reviews.TestReleaseReviews._apply_testing_update(cast(Any, self))  # pyright: ignore[reportPrivateUsage]

    def test_restarts_never_add_tries(self) -> None:
        self._email_button(self.invoice)
        self.invoice.launchplane_email_id.sudo().write({"stands": "sending", "tries": emails.MOST_TRIES})
        self.assertEqual((self._work(), self.invoice.launchplane_email_stands), ([], "unsure"))

    def test_a_copy_shows_the_email_and_sends_nothing(self) -> None:
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "preview"}):
            self._email_button(self.invoice)
        self.assertEqual(
            (self.invoice.launchplane_email_stands, self.invoice.launchplane_email_address), ("copy", "billing-first@example.test")
        )
        self.assertEqual((self._work(), self.invoice.is_move_sent), ([], False))

    def test_nothing_goes_out_that_was_not_sent_by_hand(self) -> None:
        before = self.env["mail.mail"].search_count([])
        agreement, by_hand = (self.papers[name]["agreement"] for name in ("first", "second"))
        by_hand.with_context(send_email=True).action_confirm()
        self._sign_in("first")
        said = {"thread_model": "account.move", "thread_id": self.invoice.id}
        words = {"body": "A question", "message_type": "comment", "subtype_xmlid": "mail.mt_comment"}
        self.assertNotIn("error", self._call("/mail/message/post", said | {"post_data": words}))
        self.invoice.message_post(
            body="A reminder", message_type="comment", subtype_xmlid="mail.mt_comment", partner_ids=self.invoice.partner_id.ids
        )
        self.assertFalse(self.env[emails.EMAIL].search_count([]))
        self.assertEqual((self._work(), self.env["mail.mail"].search_count([])), ([], before))
        composer: Any = self.env["mail.compose.message"].with_context(**agreement.action_quotation_send()["context"])  # pyright: ignore[reportUnknownMemberType]
        with TestCase.assertRaisesRegex(self, UserError, "planned for later"):
            composer.create([{}]).action_schedule_message()

    def test_a_signature_sends_the_signed_copy_once(self) -> None:
        before = self.env["mail.mail"].search_count([])
        agreement = self.papers["first"]["agreement"]
        self._sign_in("first")
        self.assertNotIn("error", self._sign(agreement)["result"])
        self.assertIn("error", self._sign(agreement)["result"])
        (message,) = self._work()
        self.assertEqual(message["To"], "billing-first@example.test")
        self.assertEqual(len([name for part in message.walk() if (name := part.get_filename())]), 1)
        text = str(agreement.launchplane_email_id.body)
        self.assertIn("The signed copy is attached.", text)
        self.assertNotIn("<img", text, "A picture from here opens only after a sign-in.")
        self.assertEqual((agreement.launchplane_email_stands, self._work()), ("sent", []))
        agreement.action_lock()
        agreement.message_post(body="Thanks", message_type="comment", subtype_xmlid="mail.mt_comment")
        self.assertEqual((self._work(), self.env["mail.mail"].search_count([])), ([], before))

    def test_a_signature_on_a_copy_sends_nothing(self) -> None:
        agreement = self.papers["first"]["agreement"]
        self._sign_in("first")
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "testing"}):
            self.assertNotIn("error", self._sign(agreement)["result"])
        self.assertEqual((agreement.launchplane_email_stands, self._work()), ("copy", []))

    def test_a_signature_stands_when_its_email_can_not_go_out(self) -> None:
        biller = self.env.ref("base.user_admin")
        for name, address, key in (("first", "billing-first@example.test", ""), ("second", "", "fixture-key")):
            agreement = self.papers[name]["agreement"]
            agreement.user_id = biller
            self._sign_in(name)
            self.clients[name]["partner_id"]["email"] = address
            with self.subTest(key=key):
                self.assertNotIn("error", self._sign(agreement)["result"])
                self.assertEqual(self._work(key), [])
                self.assertEqual((agreement.state, bool(agreement.signature)), ("sale", True))
                self.assertEqual(agreement.launchplane_email_stands, "refused")
                self.assertEqual(agreement.launchplane_email_id.create_uid, biller, "Nobody would hear of it.")

    def _pdf(self) -> list[int]:
        file = {"name": "January statement.pdf", "raw": b"%PDF-1.4", "res_model": "account.move", "res_id": self.invoice.id}
        return self.env["ir.attachment"].create([file]).ids

    def test_a_statement_goes_out_from_send_statement(self) -> None:
        composer: Any = self.env["mail.compose.message"].with_context(**self.invoice.action_send_statement()["context"])  # pyright: ignore[reportUnknownMemberType]
        with TestCase.assertRaisesRegex(self, UserError, "Attach the statement"):
            composer.create([{"attachment_ids": [Command.clear()]}]).action_send_mail()
        composer.create([{"body": "Your statement", "attachment_ids": [Command.set(self._pdf())]}]).action_send_mail()
        (message,) = self._work()
        self.assertEqual([name for part in message.walk() if (name := part.get_filename())], ["January statement.pdf"])
        self.assertEqual(self.invoice.launchplane_email_stands, "sent")
        self.assertFalse(self.invoice.is_move_sent, "Only the statement went out.")

    def test_send_statement_opens_with_the_newest_statement_on_that_invoice(self) -> None:
        self._pdf()
        newest = self._pdf()
        other = {"name": "Costs.pdf", "raw": b"%PDF-1.4", "res_model": "account.move", "res_id": self.invoice.id}
        self.env["ir.attachment"].create([other, other | {"name": "statement.pdf", "res_id": self.papers["second"]["invoice"].id}])
        opened = self.env["mail.compose.message"].with_context(**self.invoice.action_send_statement()["context"]).create([{}])  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(opened["attachment_ids"].ids, newest)

    def test_the_first_send_asks_nothing_about_paper(self) -> None:
        agreement = (
            self.papers["first"]["agreement"].with_user(self.env.ref("base.user_admin")).with_context(check_document_layout=True)
        )
        self.assertEqual(agreement.action_quotation_send()["res_model"], "mail.compose.message")

    def test_a_message_with_a_pdf_is_not_emailed(self) -> None:
        new_test_user(self.env, login="billing-sender", groups="launchplane.group_director")
        self.authenticate("billing-sender", "billing-sender")  # pyright: ignore[reportUnknownMemberType]
        words = {"body": "For you", "message_type": "comment", "subtype_xmlid": "mail.mt_comment", "attachment_ids": self._pdf()}
        said = {"thread_model": "account.move", "thread_id": self.invoice.id, "post_data": words}
        self.assertNotIn("error", self._call("/mail/message/post", said))
        reply = {"model": "account.move", "res_ids": str(self.invoice.ids), "composition_mode": "comment", "body": "A reply"}
        reply |= {"attachment_ids": [Command.set(self._pdf())]}
        self.env["mail.compose.message"].create([reply]).action_send_mail()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertFalse(self.env[emails.EMAIL].search_count([]))

    def test_a_note_odoo_writes_during_a_send_is_not_emailed(self) -> None:
        during = self.invoice.with_context(billing_sends="paper")
        during.message_post(body="Attachment not imported")
        during.message_post(body="A note", message_type="comment", subtype_xmlid="mail.mt_note")
        during.message_post(body="Internal", message_type="comment", subtype_xmlid="mail.mt_comment", is_internal=True)
        self.assertFalse(self.env[emails.EMAIL].search_count([]))

    def test_a_client_can_not_start_an_email(self) -> None:
        self._sign_in("first")
        words = {"body": "Mine", "message_type": "comment", "subtype_xmlid": "mail.mt_comment"}
        said = {"thread_model": "account.move", "thread_id": self.invoice.id, "post_data": words}
        self.assertNotIn("error", self._call("/mail/message/post", said | {"context": {"billing_sends": "statement"}}))
        self.assertFalse(self.env[emails.EMAIL].search_count([]))

    def test_the_director_can_receive_a_paper_and_other_staff_can_not(self) -> None:
        for group, goes in (
            ("launchplane.group_director,base.group_system", True),
            ("launchplane.group_staff,account.group_account_invoice", False),
        ):
            person = cast(Any, new_test_user(self.env, login=f"{group}-paper", groups=group, email="person@example.test"))
            if goes:
                parameters: Any = self.env["ir.config_parameter"]
                parameters.set_int("launchplane.production_admin", person.id)
            paper = self.invoice.copy({"partner_id": person.partner_id.id})
            paper.action_post()
            with self.subTest(group=group):
                if goes:
                    self._email_button(paper)
                    self.assertEqual([message["To"] for message in self._work()], ["person@example.test"])
                    self.authenticate(person.login, person.login)  # pyright: ignore[reportUnknownMemberType]
                    self.assertTrue(self._shows(f"/my/invoices/{paper.id}", paper.name))
                else:
                    with TestCase.assertRaisesRegex(self, UserError, "can't sign in here"):
                        paper.action_send_and_print()

    def test_a_paper_goes_only_to_its_own_client(self) -> None:
        agreement = self.papers["first"]["agreement"]
        composer: Any = self.env["mail.compose.message"].with_context(**agreement.action_quotation_send()["context"]).create([{}])  # pyright: ignore[reportUnknownMemberType]
        composer.partner_ids |= self.clients["second"]["partner_id"]
        with TestCase.assertRaisesRegex(self, UserError, "can only go to"):
            composer.action_send_mail()


class TestKeyFiles(ClientBarCase):
    def test_one_key_file_never_starts_the_other_kind_of_email(self) -> None:
        self.client["partner_id"].email = "client@bikes.example"
        self.env.company["email"] = "shop@launchplane.example"
        with TemporaryDirectory() as folder:
            release, billing = Path(folder) / "resend-key", Path(folder) / "billing-key"
            billing.write_text("fixture-key")
            with (
                patch.object(client_email, "MAIL_KEY_FILE", release),
                patch.object(emails, "BILLING_KEY_FILE", billing),
                patch.object(type(self.env["ir.mail_server"]), "send_email") as send,
            ):
                for sender in (client_email.send_waiting_emails, *client_email.OTHER_SENDERS):
                    sender(self.env.registry, Event())
                send.assert_not_called()
                self.assertEqual((client_email.read_mail_key(), client_email.read_mail_key(billing)), ("", "fixture-key"))
                release.write_text("fixture-key")
                client_email.send_waiting_emails(self.env.registry, Event())
                send.assert_called_once()
