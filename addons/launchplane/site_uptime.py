from collections import defaultdict
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any, cast

from odoo import api, fields, models
from odoo.http import request

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import Outcome
from launchplane.outside_watch import read_watch

from .controllers import current
from .home import CHECK_FRESHNESS, JOBS_OFF, PublicCheck, copied_at
from .recovery import eastern
from .reports import LIVE, Product
from .requests import records

WEEK = timedelta(days=7)
HALF_DAYS = 14
OUTAGE = timedelta(minutes=5)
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


type Spans = list[tuple[bool, datetime, datetime]]


# When each site was seen up or down this week. Time nobody checked is left out.
def week_spans(env: api.Environment, products: list[int], since: datetime) -> dict[int, Spans]:
    checks = records(env, PublicCheck).sudo()
    earlier = [("product_id", "in", products), ("observed", "<", since), ("latest", "=", False)]
    # noinspection PyProtectedMember
    last = cast(list[tuple[Product, int]], cast(Any, checks)._read_group(earlier, ["product_id"], ["id:max"]))
    before = [number for _, number in last]
    timeline = checks.search(
        [("product_id", "in", products), "|", ("id", "in", before), ("observed", ">=", since)],
        order="product_id, observed, latest, id",
    )
    spans: dict[int, Spans] = defaultdict(list)
    for row, following in pairwise(timeline):
        end = last_seen_before(following)
        if row["product_id"] == following["product_id"] and row["state"] != "unchecked" and end and end > since:
            spans[row["product_id"].id].append((row["state"] == "up", max(row["observed"], since), end))
    return spans


def time_up(spans: Spans, start: datetime, end: datetime) -> tuple[timedelta, timedelta]:
    seen = [(up, min(stop, end) - max(begin, start)) for up, begin, stop in spans if begin < end and stop > start]
    return sum((span for up, span in seen if up), timedelta()), sum((span for _, span in seen), timedelta())


# Rounded down, so a week with a short outage never reads 100%.
def percent(spans: Spans, now: datetime) -> str:
    up, checked = time_up(spans, now - WEEK, now)
    return f"{up * 10000 // checked / 100:g}%" if checked else ""


# Half a day at a time, with a break where nobody checked. Only an outage of five minutes, or one going on now, makes it drop.
# An ordinary update or one missed check takes less. The percentage counts those too. The second line runs through the breaks.
def week_lines(spans: Spans, since: datetime) -> tuple[str, str]:
    step = WEEK / HALF_DAYS
    outages = [
        (up, start, end) for up, start, end in spans if not up and (end - start >= OUTAGE or since + WEEK - end < CHECK_FRESHNESS)
    ]
    heights: list[float | None] = []
    for part in range(HALF_DAYS):
        _, checked = time_up(spans, since + step * part, since + step * (part + 1))
        _, down = time_up(outages, since + step * part, since + step * (part + 1))
        heights.append((13 + (max(6, 11 * (down / checked)) if down else 0)) if checked else None)
    points = [f"{part * 72 / (HALF_DAYS - 1):.1f},{height or 13:.1f}" for part, height in enumerate(heights)]
    line = "".join(f"{'L' if part and heights[part - 1] else 'M'}{points[part]}h0" for part, height in enumerate(heights) if height)
    breaks = "".join(
        f"{'L' if None in heights[max(part - 1, 0) : part + 1] and part else 'M'}{at}" for part, at in enumerate(points)
    )
    return line, breaks


# A site whose server could not be read for a while was still watched before that.
def watched_since(env: api.Environment, products: list[int], since: datetime) -> dict[int, str]:
    checks = records(env, PublicCheck).sudo()
    # noinspection PyProtectedMember
    grouped = cast(Any, checks)._read_group([("product_id", "in", products)], ["product_id"], ["observed:min"])
    first = cast(list[tuple[Product, datetime]], grouped)
    return {product.ids[0]: since_day(at) for product, at in first if at > since}


def since_day(at: datetime) -> str:
    return f"Watched since {eastern(at, show_date=True).partition(' at ')[0]}"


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

    @api.model
    @api.readonly
    def home_dashboard(self) -> dict[str, Any]:
        shown: dict[str, Any] = cast(Any, super()).home_dashboard()
        if request and current.session.uid != self.env.uid:
            return shown
        now = (copied_at(self.env) or datetime.now(UTC)).replace(tzinfo=None)
        live = records(self.env, Product).search([("production_use", "=", LIVE)])
        # Launchplane can't see itself being down, so its own line only ever comes from the check outside.
        own = live.filtered(lambda product: product.name == CONTROL_PRODUCT).ids
        others = [number for number in live.ids if number not in own]
        spans = week_spans(self.env, others, now - WEEK)
        notes = watched_since(self.env, others, now - WEEK)
        watch = read_watch(now) if own else None
        if watch:
            spans[own[0]] = watch.spans(now - WEEK)
            first = since_day(watch.first_look) if watch.first_look > now - WEEK else ""
            notes[own[0]] = ". ".join(
                filter(None, [first, f"Last checked {eastern(watch.last_look)}" if watch.is_late(now) else ""])
            )
        for row in shown["rows"]:
            if row["id"] in live.ids:
                line, breaks = week_lines(seen := spans.get(row["id"], []), now - WEEK)
                share = percent(seen, now)
                said = f"{share} up in the last 7 days" if share else "Not checked in the last 7 days"
                row["week"] = {
                    "line": line,
                    "breaks": breaks,
                    "label": ". ".join(filter(None, [said, notes.get(row["id"])])),
                    "unsure": row["id"] in own and not (watch and watch.says_up(now)),
                }
        return shown | {"week": percent([span for site in spans.values() for span in site], now)}
