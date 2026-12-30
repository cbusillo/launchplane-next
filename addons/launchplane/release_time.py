from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from odoo import api, fields, models
from odoo.exceptions import UserError

from launchplane.record import Stands

from .reports import PRELAUNCH
from .requests import MoveRequest, client_time, client_zone, records

NIGHT = time(2)
CLEARANCE = timedelta(hours=1)
CHOICES = [("now", "Now"), ("night", "2:00 AM"), ("pick", "Pick a time")]
HOURS = [("during", "During business hours"), ("near", "Within an hour of business hours"), ("outside", "Outside business hours")]


def next_night(client: models.BaseModel, now: datetime) -> datetime:
    zone = ZoneInfo(client_zone(client))
    today = now.astimezone(zone).date()
    nights = (datetime.combine(today + timedelta(days=days), NIGHT, zone).astimezone(UTC) for days in range(2))
    return next(night for night in nights if night > now)


def business_hours(client: models.BaseModel, at: datetime) -> str:
    calendar = client.sudo()["launchplane_release_calendar_id"]
    if not calendar:
        return ""
    local = at.astimezone(ZoneInfo(client_zone(client)))
    around = 2 * CLEARANCE
    # noinspection PyProtectedMember
    shifts = calendar._work_intervals_batch(local - around, local + around)[False]  # pyright: ignore[reportPrivateUsage]
    spans = [(start.astimezone(UTC), end.astimezone(UTC)) for start, end, _attendance in shifts]
    if any(start <= at < end for start, end in spans):
        return "during"
    return "near" if any(start - CLEARANCE <= at < end + CLEARANCE for start, end in spans) else "outside"


# What a release starts at when nobody picked: at night if the site is busy now, otherwise right away.
def suggested_time(product: models.BaseModel, now: datetime) -> datetime | None:
    client = product["client_id"]
    if product["production_use"] == PRELAUNCH or business_hours(client, now) not in ("during", "near"):
        return None
    return next_night(client, now).replace(tzinfo=None)


def time_ahead(row: MoveRequest) -> datetime | None:
    at = row.release_at
    return at if at and at > datetime.now(UTC).replace(tzinfo=None) else None


def time_choice(product: models.BaseModel) -> dict[str, Any]:
    now = datetime.now(UTC)
    night = next_night(product["client_id"], now).replace(tzinfo=None)
    choice = {"product_id": product.id, "night_at": night, "start": "night" if suggested_time(product, now) else "now"}
    planned = planned_release(product)
    if at := time_ahead(planned):
        choice |= {"start": "pick", "pick_at": at}
    return choice | {"replaces": planned.id, "seen_at": planned.release_at}


def planned_release(product: models.BaseModel) -> MoveRequest:
    from .store import is_planned

    waiting = [("product_id", "=", product.id), ("lane", "=", "production"), ("stands", "=", Stands.WAITING)]
    return records(product.env(su=True), MoveRequest).search(waiting, order="id").filtered(is_planned)[:1]


def replacing_line(product: models.BaseModel) -> str:
    planned = planned_release(product)
    if not planned:
        return ""
    at = time_ahead(planned)
    return f"It replaces the version waiting{f' for {client_time(product["client_id"], at)}' if at else ''}."


class ReleaseTime(models.AbstractModel):
    _name = "launchplane.release.time"
    _description = "When a release goes live"

    product_id = fields.Many2one("launchplane.product", readonly=True, ondelete="cascade")
    start = fields.Selection(CHOICES, string="When", default="now", required=True)  # pyright: ignore[reportArgumentType]
    # Kept from when the window opened, so 2:00 AM never turns into the next day's.
    night_at = fields.Datetime(readonly=True)
    pick_at = fields.Datetime(string="Time")
    starts = fields.Char(compute="_compute_starts")
    # The waiting release, and its time, as the person saw them.
    replaces = fields.Integer(readonly=True)
    seen_at = fields.Datetime(readonly=True)
    hours = fields.Selection(HOURS, compute="_compute_starts")  # pyright: ignore[reportArgumentType]

    def _picked(self) -> datetime | None:
        picked = {"night": self.night_at, "pick": self.pick_at}.get(str(self.start))
        return None if isinstance(picked, bool) else picked

    @api.depends("start", "night_at", "pick_at", "product_id")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_starts(self) -> None:
        for window in self:
            client, picked = window["product_id"]["client_id"], window._picked()
            at = datetime.now(UTC) if window.start == "now" else picked.replace(tzinfo=UTC) if picked else None
            window.hours = window.starts = False
            if not client or at is None:
                continue
            window.hours = business_hours(client, at) or False
            window.starts = f"Goes live {'right away' if window.start == 'now' else client_time(client, at)}."

    # Nothing is replaced that the window didn't name.
    def _replaces(self) -> int | None:
        planned = planned_release(self["product_id"])
        if (planned.id or 0, planned.release_at) != (self.replaces, self.seen_at):
            raise UserError(self.env._("This changed while the window was open. Try again."))  # pyright: ignore[reportUnknownMemberType]
        return self.replaces or None

    def _release_at(self) -> datetime | None:
        self.ensure_one()
        if self.start == "now":
            return None
        picked = self._picked()
        if picked is None:
            raise UserError(self.env._("Pick a time."))  # pyright: ignore[reportUnknownMemberType]
        if picked <= datetime.now(UTC).replace(tzinfo=None):
            raise UserError(self.env._("That time has passed. Pick a later one."))  # pyright: ignore[reportUnknownMemberType]
        return picked
