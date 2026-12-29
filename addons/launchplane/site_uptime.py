from datetime import datetime, timedelta
from itertools import pairwise

from odoo import api, fields, models

from launchplane.down_alert import Outcome

from .home import CHECK_FRESHNESS, JOBS_OFF, PublicCheck
from .requests import records

STATES = [("up", "Up"), ("down", "Down"), ("unchecked", "Not checked")]


def how_long(span: timedelta) -> str:
    hours, minutes = divmod(int(span.total_seconds()) // 60, 60)
    days, hours = divmod(hours, 24)
    parts = [
        f"{days} {'day' if days == 1 else 'days'}" if days else "",
        f"{hours} hr" if hours else "",
        f"{minutes} min" if minutes else "",
    ]
    return " ".join([part for part in parts if part][:2]) or "Under a minute"


def last_seen_before(following: PublicCheck) -> datetime | None:
    at, previous = following.observed, following.previous_observed
    if not at or following.latest or not previous:
        return at or None
    return previous if at - previous > CHECK_FRESHNESS else at


class UptimeRow(models.Model):
    _inherit = "launchplane.public.check"
    _order = "observed desc, id desc"

    state = fields.Selection(STATES, string="Status", compute="_compute_state", store=True)  # pyright: ignore[reportArgumentType]
    lasted = fields.Char(compute="_compute_lasted")

    @api.depends("outcome", "reason")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_state(self) -> None:
        for row in self:
            answers = row["outcome"] == Outcome.HEALTHY or row["reason"] == JOBS_OFF
            row.state = "up" if answers else "down" if row["outcome"] == Outcome.DOWN else "unchecked"

    def _compute_lasted(self) -> None:
        since = min(self.mapped("observed"), default=False)
        timeline = records(self.env, PublicCheck).search(
            [("product_id", "in", self["product_id"].ids), ("observed", ">=", since)], order="product_id, observed, latest, id"
        )
        ends = {
            row.ids[0]: last_seen_before(following)
            for row, following in pairwise(timeline)
            if row["product_id"] == following["product_id"]
        }
        for row in self:
            end = ends.get(row.ids[0])
            row.lasted = how_long(end - row["observed"]) if end else False


class SiteUptime(models.Model):
    _inherit = "launchplane.product"

    site_uptime = fields.One2many(
        "launchplane.public.check", "product_id", domain=[("latest", "=", False)], groups="base.group_system"
    )
