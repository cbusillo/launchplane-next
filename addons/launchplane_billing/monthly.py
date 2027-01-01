from datetime import date, timedelta
from typing import Any, cast

from odoo import api, fields, models
from odoo.addons.launchplane.people import production_id
from odoo.tools import format_date

from .billing import WEEKS
from .emails import context_of

REMINDER = "launchplane_billing.send_invoice"


# A week belongs to the month its Monday is in.
def mondays_in(month: date) -> list[date]:
    days = (month.replace(day=1) + timedelta(days=after) for after in range(31))
    return [day for day in days if day.month == month.month and day.weekday() == 0]


def is_monthly(move: models.BaseModel) -> bool:
    return move["move_type"] == "out_invoice" and move["auto_post"] == "monthly"


class WeeklyLine(models.Model):
    _inherit = "account.move.line"

    launchplane_weeks = fields.Char(string="Weeks", compute="_compute_launchplane_weeks")

    @api.depends("product_uom_id", "quantity", "move_id.invoice_date", "move_id.move_type")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_launchplane_weeks(self) -> None:
        for line in self:
            line["launchplane_weeks"] = False
            month = line["move_id"]["invoice_date"]
            # A credit note's own date says nothing about the weeks it takes back.
            invoiced = line["move_id"]["move_type"] == "out_invoice"
            if month and invoiced and line["product_uom_id"] == self.env.ref(WEEKS):
                *others, last = [str(day.day) for day in mondays_in(month)]
                dates = f"Weeks of {month:%B} {', '.join(others)} and {last}"
                some = f"{line['quantity']:g} week{'' if line['quantity'] == 1 else 's'} in {month:%B}"
                line["launchplane_weeks"] = dates if line["quantity"] == len(others) + 1 else some


class MonthlyInvoice(models.Model):
    _inherit = "account.move"

    auto_post = fields.Selection(string="Repeat", help="Confirming this invoice makes the next draft.")
    auto_post_until = fields.Date(string="Repeat until", help="No draft is made for a later date.")

    # A Client can read an invoice once it's confirmed, so only a person confirms one. Odoo's jobs still post other entries.
    def _post(self, soft: bool = True) -> models.BaseModel:
        by_a_job = "cron_id" in context_of(self)
        ready = self.filtered(lambda move: not (by_a_job and move["move_type"] in ("out_invoice", "out_refund")))
        odoo: Any = super(MonthlyInvoice, ready)
        return cast(models.BaseModel, odoo._post(soft))

    def _get_alerts(self) -> dict[str, Any]:
        odoo: Any = super()
        alerts: dict[str, Any] = odoo._get_alerts()
        for name in ("account_auto_post_at_date", "account_auto_post_on_period"):
            if name in alerts and self["move_type"] in ("out_invoice", "out_refund"):
                day = format_date(self.env, self["date"])
                alerts[name]["message"] = f"You can confirm this from {day}. Nothing confirms it by itself."
        return alerts

    # Odoo looks for the next draft by its exact date, and would make a second one after someone changed that date.
    def _copy_recurring_entries(self) -> None:
        last = self.filtered(
            lambda move: (
                not is_monthly(move)
                or not move["auto_post_origin_id"]
                or not self.search_count(
                    [("auto_post_origin_id", "=", move["auto_post_origin_id"].id), ("date", ">", move["date"])], limit=1
                )
            )
        )
        odoo: Any = super(MonthlyInvoice, last)
        odoo._copy_recurring_entries()

    # Odoo ends the series when a month is cancelled. Here only that month is skipped.
    def button_cancel(self) -> None:
        repeating = self.filtered(is_monthly)
        confirmed: Any = repeating.filtered(lambda move: move["state"] == "posted")
        confirmed.button_draft()
        repeating._copy_recurring_entries()
        odoo: Any = super()
        odoo.button_cancel()
        self.stop_reminding()

    # Odoo's clock shows it from the invoice's date on, the first day it can be confirmed.
    @api.private
    def remind_to_send(self) -> None:
        number = production_id(self.env, "admin")
        director = self.env["res.users"].sudo().search([("id", "=", number)])
        if director:
            month = self["invoice_date"]
            quiet: Any = self.with_context(mail_activity_quick_update=True)  # pyright: ignore[reportUnknownMemberType]
            quiet.activity_schedule(REMINDER, month, f"Send {month:%B}'s invoice and statement", user_id=director.ids[0])

    @api.private
    def stop_reminding(self) -> None:
        reminded: Any = self
        reminded.activity_unlink([REMINDER])

    # Only what is counted in weeks comes back next month.
    def copy(self, default: dict[str, Any] | None = None) -> models.BaseModel:
        copies = super().copy(default)
        if default and default.get("auto_post_origin_id"):
            for invoice in copies.filtered(is_monthly):
                invoice.remind_to_send()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
                lines = invoice["invoice_line_ids"].filtered_domain([("display_type", "=", "product")])
                weekly = lines.filtered_domain([("product_uom_id", "=", self.env.ref(WEEKS).ids[0])])
                if weekly and (left := lines - weekly):
                    names = ", ".join(line["name"] or line["product_id"]["name"] for line in left)
                    draft: Any = invoice
                    draft._message_log(body=f"Not carried over: {names}")
                    left.unlink()
                if weekly:
                    weekly["quantity"] = len(mondays_in(invoice["invoice_date"]))
        return copies
