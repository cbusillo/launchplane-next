from ast import literal_eval
from datetime import date
from smtplib import SMTPDataError
from threading import Event
from typing import Any, cast
from unittest.mock import patch

from freezegun import freeze_time  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.fields import Command
from odoo.tests import new_test_user  # pyright: ignore[reportUnknownVariableType]

from .. import emails
from ..billing import WEEKS
from .cases import BillingCase


@freeze_time("2027-04-30")  # pyright: ignore[reportUntypedClassDecorator]
class TestMonthlyInvoices(BillingCase):
    def _invoice(self, *others: dict[str, Any], **values: Any) -> Any:  # noqa: ANN401 Odoo's own record
        care = {"name": "Website care", "product_uom_id": self.env.ref(WEEKS).id, "quantity": 4, "price_unit": 120}
        lines = [Command.create(care | line | {"tax_ids": [Command.clear()]}) for line in ({}, *others)]
        january = {"invoice_date": date(2027, 1, 31), "date": date(2027, 1, 31), "invoice_date_due": date(2027, 2, 15)}
        kind = {"move_type": "out_invoice", "auto_post": "monthly", "partner_id": self.clients["first"]["partner_id"].id}
        return self.env["account.move"].create([kind | january | values | {"invoice_line_ids": lines}])

    def _drafts(self, invoice: Any) -> Any:  # noqa: ANN401 Odoo's own records
        series: list[Any] = [("auto_post_origin_id", "=", invoice.auto_post_origin_id.id), ("state", "=", "draft")]
        return self.env["account.move"].search(series)

    def _next(self, invoice: Any) -> Any:  # noqa: ANN401 Odoo's own records
        draft = self._drafts(invoice)
        self.assertEqual(len(draft), 1)
        return draft

    def test_each_month_counts_its_own_mondays(self) -> None:
        january = invoice = self._invoice()
        self.assertEqual(january.invoice_line_ids.launchplane_weeks, "Weeks of January 4, 11, 18 and 25")
        for ends, weeks, words in (
            (date(2027, 2, 28), 4, "Weeks of February 1, 8, 15 and 22"),
            (date(2027, 3, 31), 5, "Weeks of March 1, 8, 15, 22 and 29"),
            (date(2027, 4, 30), 4, "Weeks of April 5, 12, 19 and 26"),
        ):
            invoice.action_post()
            invoice = self._next(january)
            line = invoice.invoice_line_ids
            self.assertEqual((line.name, line.quantity, line.launchplane_weeks), ("Website care", weeks, words))
            self.assertEqual((invoice.invoice_date, invoice.invoice_date_due.day), (ends, 15))
            self.assertEqual(invoice.amount_total, weeks * 120)

    def test_each_site_keeps_its_price_and_one_time_work_stays_behind(self) -> None:
        one_time = {"name": "New page", "product_uom_id": self.env.ref("uom.product_uom_unit").id, "quantity": 1, "price_unit": 300}
        january = self._invoice({"price_unit": 50}, one_time)
        january.action_post()
        february = self._next(january)
        self.assertEqual(sorted(february.invoice_line_ids.mapped("price_unit")), [50, 120])
        notes = february.message_ids.filtered_domain([("body", "ilike", "Not carried over: New page")])
        self.assertTrue(notes.is_internal or notes.subtype_id.internal)
        february.invoice_line_ids.filtered_domain([("price_unit", "=", 120)])["price_unit"] = 130
        february.action_post()
        self.assertEqual(self._next(january).amount_total, 5 * 130 + 5 * 50)

    def test_a_skipped_week_is_not_named_and_the_next_month_counts_again(self) -> None:
        january = self._invoice()
        every = "Weeks of January 4, 11, 18 and 25"
        for weeks, words in ((3, "3 weeks in January"), (1, "1 week in January"), (4, every), (3, "3 weeks in January")):
            january.invoice_line_ids.quantity = weeks
            self.assertEqual(january.invoice_line_ids.launchplane_weeks, words)
        january.action_post()
        line = self._next(january).invoice_line_ids
        self.assertEqual((line.quantity, line.launchplane_weeks), (4, "Weeks of February 1, 8, 15 and 22"))

    def test_a_product_fills_in_its_words_and_keeps_a_clients_own_price(self) -> None:
        weeks = self.env.ref(WEEKS)
        care = {"name": "Weekly care", "type": "service", "uom_id": weeks.id, "list_price": 120}
        products = self.env["product.product"].create([care, {"name": "New page", "type": "service", "list_price": 300}])
        january = self._invoice()
        lines = [Command.create({"product_id": product.id, "quantity": 4}) for product in products]
        january.write({"invoice_line_ids": [Command.clear(), *lines]})
        line = january.invoice_line_ids.filtered_domain([("product_id", "=", products[0].id)])
        self.assertEqual((line.price_unit, line.product_uom_id), (120, weeks))
        line.price_unit = 110
        january.action_post()
        february = self._next(january)
        self.assertEqual((february.invoice_line_ids.product_id, february.invoice_line_ids.price_unit), (products[0], 110))
        self.assertTrue(february.message_ids.filtered_domain([("body", "ilike", "Not carried over: New page")]))

    def test_the_report_adds_up_weeks_and_what_was_given_away(self) -> None:
        care = self.env["product.product"].create([{"name": "Weekly care", "type": "service", "uom_id": self.env.ref(WEEKS).id}])
        line = {"product_id": care.id, "price_unit": 1000}
        action: Any = self.env.ref("launchplane_billing.weeks_billed")
        report: Any = self.env["account.invoice.report"]

        def added_up() -> tuple[float, float, float]:
            self.env.flush_all()
            domain = [*literal_eval(action.domain), ("product_id", "=", care.id)]
            return report._read_group(domain, [], ["quantity:sum", "price_subtotal:sum", "launchplane_given_away:sum"])[0]

        for discount, given in ((0, 0), (25, 1000), (100, 5000)):
            invoice = self._invoice()
            invoice.write({"invoice_line_ids": [Command.clear(), Command.create(line | {"quantity": 4, "discount": discount})]})
            invoice.auto_post = "no"
            invoice.action_post()
            self.assertEqual(added_up()[2], given)
        self.assertEqual(added_up(), (12, 7000, 5000))
        invoice._reverse_moves([{"invoice_date": date(2027, 2, 1)}]).action_post()
        self.assertEqual(added_up(), (8, 7000, 1000))

    def test_the_client_reads_each_week_on_the_paper(self) -> None:
        january = self._invoice()
        january.action_post()
        self._sign_in("first")
        self.assertTrue(self._shows(f"/my/invoices/{january.id}?report_type=html", "Weeks of January 4, 11, 18 and 25"))

    def test_only_a_customers_monthly_invoice_changes(self) -> None:
        for kind, repeat in (("in_invoice", "monthly"), ("out_refund", "monthly"), ("out_invoice", "quarterly")):
            with self.subTest(kind=kind, repeat=repeat):
                move = self._invoice(move_type=kind, auto_post=repeat)
                move.invoice_line_ids["quantity"] = 1
                move.action_post()
                following = self._next(move)
                self.assertEqual(following.invoice_line_ids.quantity, 1)
                following.button_cancel()
                self.assertFalse(self._drafts(move))

    def test_a_cancelled_month_does_not_stop_the_next_one(self) -> None:
        january = self._invoice()
        january.action_post()
        february = self._next(january)
        february.button_cancel()
        march = self._next(january)
        self.assertEqual((february.state, march.invoice_date, march.invoice_line_ids.quantity), ("cancel", date(2027, 3, 31), 5))
        march.action_post()
        march.button_cancel()
        self.assertEqual((march.state, self._next(january).invoice_date), ("cancel", date(2027, 4, 30)))

    def test_confirming_a_month_twice_makes_no_second_draft(self) -> None:
        january = self._invoice()
        for _press in range(2):
            january.action_post()
            february = self._next(january)
            january.button_draft()
        january.action_post()
        february = self._next(january)
        february.write({"invoice_date": date(2027, 2, 26), "date": date(2027, 2, 26)})
        february.action_post()
        march = self._next(january)
        january.button_draft()
        january.action_post()
        self.assertEqual(self._next(january), march)

    def _clock(self, director: Any) -> int:  # noqa: ANN401 Odoo's own record
        self.env.invalidate_all()
        return sum(group["total_count"] for group in director.with_user(director)._get_activity_groups())

    def _with_a_director(self) -> Any:  # noqa: ANN401 Odoo's own record
        director = cast(Any, new_test_user(self.env, login="billing-reminded", groups="launchplane.group_director"))
        parameters: Any = self.env["ir.config_parameter"]
        parameters.set_int("launchplane.production_admin", director.id)
        self.clients["first"]["partner_id"]["email"] = "billing-first@example.test"
        self.env.company["email"] = "office@launchplane.example"
        return director

    def test_the_clock_reminds_the_director_from_the_invoices_date_until_it_is_sent(self) -> None:
        director = self._with_a_director()
        before = self.env["mail.mail"].search_count([])
        with freeze_time("2027-02-27"):
            january = self._invoice()
            january.action_post()
            february = self._next(january)
            self.assertEqual(self._clock(director), 0)
        with freeze_time("2027-02-28"):
            self.assertEqual(self._clock(director), 1)
            self.assertEqual(february.activity_ids.summary, "Send February's invoice and statement")
            february.action_post()
            wizard: Any = self.env["account.move.send.wizard"].create([{"move_id": february.id, "sending_methods": ["email"]}])
            wizard.action_send_and_print()
            self.assertEqual(self._clock(director), 1, "Resend hasn't taken it yet.")
            server = type(self.env["ir.mail_server"])
            for problem, left in ((SMTPDataError(550, b"No"), 1), (None, 0)):
                self.env.flush_all()
                with (
                    patch.object(emails, "read_mail_key", return_value="fixture"),
                    patch.object(server, "send_email", side_effect=problem),
                ):
                    emails.send_billing_emails(self.env.registry, Event())
                self.assertEqual(self._clock(director), left)
                if left:
                    february.action_try_email_again()
        self.assertEqual(self.env["mail.mail"].search_count([]), before, "A reminder is never an email.")

    def test_a_cancelled_or_replaced_month_leaves_one_reminder(self) -> None:
        director = self._with_a_director()
        january = self._invoice()
        january.action_post()
        january.button_draft()
        january.action_post()
        self.assertEqual(self._clock(director), 1)
        self._next(january).button_cancel()
        march = self._next(january)
        self.assertEqual((self._clock(director), march.activity_ids.date_deadline), (1, date(2027, 3, 31)))

    def test_odoos_nightly_job_confirms_other_entries_and_never_an_invoice(self) -> None:
        january, credit = self._invoice(), self._invoice(move_type="out_refund", auto_post="at_date")
        accounts = self.env["account.account"].search([("account_type", "=", "asset_current")], limit=1)
        both = [Command.create({"account_id": accounts.id, "debit": debit, "credit": 5 - debit}) for debit in (5, 0)]
        entry = self.env["account.move"].create(
            [{"move_type": "entry", "date": date(2027, 1, 31), "auto_post": "at_date", "line_ids": both}]
        )
        self.env.ref("account.ir_cron_auto_post_draft_entry").method_direct_trigger()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertEqual((january.state, credit.state, entry["state"]), ("draft", "draft", "posted"))
        (alert,) = january._get_alerts().values()
        self.assertIn("Nothing confirms it by itself", alert["message"])

    def test_sending_ends_only_our_own_reminder(self) -> None:
        director = self._with_a_director()
        january = self._invoice()
        january.action_post()
        february = self._next(january)
        february.activity_schedule("mail.mail_activity_data_todo", date(2027, 2, 28), "Ask about the shop", user_id=director.id)
        february.button_cancel()
        self.assertEqual(february.activity_ids.mapped("summary"), ["Ask about the shop"])

    def test_a_credit_note_names_no_weeks(self) -> None:
        january = self._invoice()
        january.action_post()
        credit = january._reverse_moves([{"invoice_date": date(2027, 2, 1)}])
        self.assertEqual((credit.invoice_line_ids.quantity, credit.invoice_line_ids.launchplane_weeks), (4, False))

    def test_a_repeat_stops_when_it_is_turned_off(self) -> None:
        january = self._invoice()
        january.action_post()
        february = self._next(january)
        february.auto_post = "no"
        february.action_post()
        self.assertFalse(self._drafts(january))
