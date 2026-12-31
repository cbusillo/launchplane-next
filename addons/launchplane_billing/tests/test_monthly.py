from datetime import date
from typing import Any

from freezegun import freeze_time  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.fields import Command

from ..monthly import WEEK, in_order, weeks_of
from .cases import BillingCase


@freeze_time("2027-04-30")  # pyright: ignore[reportUntypedClassDecorator]
class TestMonthlyInvoices(BillingCase):
    def _january(self, *more: dict[str, Any]) -> Any:  # noqa: ANN401 Odoo's own record
        lines = [{"name": f"Website care, week of January {day}", "price_unit": 120} for day in (4, 11, 18, 25)]
        invoice = {
            "move_type": "out_invoice",
            "partner_id": self.clients["first"]["partner_id"].id,
            "invoice_date": date(2027, 1, 31),
            "invoice_date_due": date(2027, 2, 15),
            "auto_post": "monthly",
            "invoice_line_ids": [Command.create(line | {"tax_ids": [Command.clear()]}) for line in (*lines, *more)],
        }
        return self.env["account.move"].create([invoice])

    def _drafts(self, invoice: Any) -> Any:  # noqa: ANN401 Odoo's own records
        return self.env["account.move"].search(
            [("auto_post_origin_id", "=", invoice.auto_post_origin_id.id), ("state", "=", "draft")]
        )

    def _next(self, invoice: Any) -> Any:  # noqa: ANN401 Odoo's own records
        draft = self._drafts(invoice)
        self.assertEqual(len(draft), 1)
        return draft

    @staticmethod
    def _weeks(invoice: Any) -> list[str]:  # noqa: ANN401 Odoo's own record
        return [line["name"].removeprefix("Website care, week of ") for line in in_order(invoice)]

    def test_each_month_gets_one_line_for_each_of_its_mondays(self) -> None:
        january = self._january()
        january.action_post()
        february = self._next(january)
        self.assertEqual(self._weeks(february), ["February 1", "February 8", "February 15", "February 22"])
        self.assertEqual(
            (february.invoice_date, february.invoice_date_due, february.amount_total), (date(2027, 2, 28), date(2027, 3, 15), 480)
        )
        february.action_post()
        march = self._next(january)
        self.assertEqual(self._weeks(march), ["March 1", "March 8", "March 15", "March 22", "March 29"])
        self.assertEqual(
            (march.invoice_date, march.invoice_date_due, march.amount_total), (date(2027, 3, 31), date(2027, 4, 15), 600)
        )
        march.action_post()
        self.assertEqual((len(self._weeks(self._next(january))), len(weeks_of(date(2027, 5, 31)))), (4, 5))

    def test_a_changed_price_and_other_work_carry_on(self) -> None:
        january = self._january({"name": "Hosting", "price_unit": 15}, {"name": "Shop care, week of January 4", "price_unit": 50})
        in_order(january)[3]["price_unit"] = 130
        january.action_post()
        february = self._next(january)
        names = [WEEK.sub("", line["name"]) for line in in_order(february)]
        self.assertEqual(names, ["Website care, "] * 4 + ["Hosting"] + ["Shop care, "] * 4)
        self.assertEqual(february.amount_total, 4 * 130 + 15 + 4 * 50)

    def test_two_sites_with_the_same_words_keep_their_own_weeks_and_prices(self) -> None:
        heading = {"display_type": "line_section", "name": "Second shop, week of January 4"}
        shop = [{"name": f"Website care, week of January {day}, 2027", "price_unit": 50} for day in (4, 11, 18, 25)]
        january = self._january(heading, *shop)
        january.action_post()
        february = self._next(january)
        self.assertEqual(february.amount_total, 4 * 120 + 4 * 50)
        self.assertEqual([line["price_unit"] for line in in_order(february)], [120] * 4 + [0] + [50] * 4)
        self.assertEqual(in_order(february)[-1]["name"], "Website care, week of February 22")

    def test_the_newest_week_sets_the_price_wherever_it_stands(self) -> None:
        january = self._january()
        lines = in_order(january)
        lines[3]["price_unit"] = 130
        lines[0]["sequence"] = 999
        january.action_post()
        self.assertEqual(self._next(january).amount_total, 4 * 130)

    def test_only_a_customers_monthly_invoice_gets_weeks(self) -> None:
        line = {"name": "Support, week of January 4", "price_unit": 100, "tax_ids": [Command.clear()]}
        for kind, repeat in (("in_invoice", "monthly"), ("out_refund", "monthly"), ("out_invoice", "quarterly")):
            with self.subTest(kind=kind, repeat=repeat):
                paper = {"move_type": kind, "auto_post": repeat, "partner_id": self.clients["first"]["partner_id"].id}
                dates = {"invoice_date": date(2027, 1, 31), "date": date(2027, 1, 31)}
                move: Any = self.env["account.move"].create([paper | dates | {"invoice_line_ids": [Command.create(line)]}])
                move.action_post()
                following = self._next(move)
                self.assertEqual((following.amount_total, following.invoice_line_ids.name), (100, line["name"]))
                following.button_cancel()
                self.assertFalse(self._drafts(move))

    def test_a_cancelled_month_does_not_stop_the_next_one(self) -> None:
        january = self._january()
        january.action_post()
        february = self._next(january)
        february.button_cancel()
        march = self._next(january)
        self.assertEqual((february.state, march.invoice_date, len(self._weeks(march))), ("cancel", date(2027, 3, 31), 5))
        march.action_post()
        march.button_cancel()
        self.assertEqual((march.state, self._next(january).invoice_date), ("cancel", date(2027, 4, 30)))

    def test_confirming_a_month_twice_makes_no_second_draft(self) -> None:
        january = self._january()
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

    def test_nothing_confirms_an_invoice_by_itself(self) -> None:
        january = self._january()
        self.env.ref("account.ir_cron_auto_post_draft_entry").method_direct_trigger()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertEqual(january.state, "draft")
        (alert,) = january._get_alerts().values()
        self.assertIn("Nothing confirms it by itself", alert["message"])

    def test_a_repeat_stops_when_it_is_turned_off(self) -> None:
        january = self._january()
        january.action_post()
        february = self._next(january)
        february.auto_post = "no"
        february.action_post()
        self.assertFalse(self._drafts(january))
