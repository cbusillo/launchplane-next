import re
from datetime import date, timedelta
from itertools import count
from typing import Any

from odoo import fields, models
from odoo.fields import Command
from odoo.tools import format_date

REPEATS = ("monthly", "quarterly", "yearly")
WEEK = re.compile(r"\bweek of [A-Z][a-z]+ [0-9]{1,2}\b")


# A week belongs to the month its Monday is in.
def weeks_of(month: date) -> list[str]:
    days = (month.replace(day=1) + timedelta(days=after) for after in range(31))
    return [f"week of {day:%B} {day.day}" for day in days if day.month == month.month and day.weekday() == 0]


def in_order(invoice: models.BaseModel) -> models.BaseModel:
    lines: models.BaseModel = invoice["invoice_line_ids"]
    return lines.sorted(lambda line: (line["sequence"], line.ids[0]))


class MonthlyInvoice(models.Model):
    _inherit = "account.move"

    auto_post = fields.Selection(string="Repeat", help="Confirming this invoice makes the next draft.")
    auto_post_until = fields.Date(string="Repeat until", help="No draft is made for a later date.")

    # A Client can read an invoice once it's confirmed, so only a person confirms one. Odoo's nightly job calls this.
    def _autopost_draft_entries(self, batch_size: int = 100) -> None:
        return

    def _get_alerts(self) -> dict[str, Any]:
        odoo: Any = super()
        alerts: dict[str, Any] = odoo._get_alerts()
        for name in ("account_auto_post_at_date", "account_auto_post_on_period"):
            if name in alerts:
                day = format_date(self.env, self["date"])
                alerts[name]["message"] = f"You can confirm this from {day}. Nothing confirms it by itself."
        return alerts

    # Odoo looks for the next draft by its exact date, and would make a second one after someone changed that date.
    def _copy_recurring_entries(self) -> None:
        last = self.filtered(
            lambda move: (
                not move["auto_post_origin_id"]
                or not self.search_count(
                    [("auto_post_origin_id", "=", move["auto_post_origin_id"].id), ("date", ">", move["date"])], limit=1
                )
            )
        )
        odoo: Any = super(MonthlyInvoice, last)
        odoo._copy_recurring_entries()

    # Odoo ends the series when a month is cancelled. Here only that month is skipped.
    def button_cancel(self) -> None:
        repeating = self.filtered(lambda move: move["auto_post"] in REPEATS)
        confirmed: Any = repeating.filtered(lambda move: move["state"] == "posted")
        confirmed.button_draft()
        repeating._copy_recurring_entries()
        odoo: Any = super()
        odoo.button_cancel()

    def copy(self, default: dict[str, Any] | None = None) -> models.BaseModel:
        copies = super().copy(default)
        if default and default.get("auto_post_origin_id"):
            for invoice in copies:
                invoice._write_weeks()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        return copies

    # The last week's price is the newest one, so it's the one that carries on.
    def _write_weeks(self) -> None:
        lines = in_order(self)
        weekly = {WEEK.sub("", line["name"]): line for line in lines if WEEK.search(line["name"] or "")}
        changes: list[Any] = [Command.delete(line.ids[0]) for line in lines if WEEK.search(line["name"] or "")]
        sequence = count(1)
        for line in lines:
            if not WEEK.search(line["name"] or ""):
                changes.append(Command.update(line.ids[0], {"sequence": next(sequence)}))
            elif newest := weekly.pop(WEEK.sub("", line["name"]), None):
                for week in weeks_of(self["invoice_date"] or self["date"]):
                    written = {"name": WEEK.sub(week, newest["name"]), "sequence": next(sequence)}
                    changes.append(Command.create(newest.copy_data()[0] | written))
        self.write({"invoice_line_ids": changes})
