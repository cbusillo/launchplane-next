from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from pydantic import ValidationError

from launchplane.restart import Restart
from launchplane.slowness import DAY, HOUR, Slowness, Traffic

from .operations import OperationsUnavailable, call_operation
from .recovery import SiteActions, eastern, open_form
from .site_power import UNREAD
from .sites import Site

DATABASE_SHARE = 0.5


def slow_part(traffic: Traffic) -> str:
    slow = f"{traffic.slow:,} of {traffic.requests:,} page loads and clicks took over 2 seconds."
    return f"{slow} {traffic.server_errors:,} ended in an error page." if traffic.server_errors else slow


def period(reading: Slowness, *, whole_day: bool) -> str:
    if reading.covers(DAY if whole_day else HOUR):
        return "In the last day" if whole_day else "In the last hour"
    return f"Since {eastern(reading.since, show_date=True)}" if reading.since else "So far"


def cause(reading: Slowness, worst: Traffic) -> str:
    if reading.crowded:
        return "It was crowded: people opened more pages at once than it can load, so they waited in line. More power should help."
    if worst.slow_sql >= DATABASE_SHARE * worst.slow_elapsed:
        why = "A few pages were slow because they look up a lot of records."
    else:
        why = "A few pages were slow on their own."
    return f"It wasn't crowded. {why} More power may not help. Show the exact numbers to whoever builds the site."


def answer(reading: Slowness) -> str:
    hour, worst, when = reading.hour, reading.worst, period(reading, whole_day=False)
    if not hour.requests:
        return f"{when}, no page finished loading. If people are trying to use the site, it may be frozen. Try Restart."
    if hour.slow and worst:
        return f"Yes, it has been slow. {cause(reading, worst)}"
    calm = f"It looks fine now. {when}, nothing took over 2 seconds."
    return f"{calm} It was slow earlier. {cause(reading, worst)}" if worst and worst.slow else calm


def exact(name: str, traffic: Traffic) -> str:
    average = (
        f" · {traffic.elapsed / traffic.requests:.0f} ms average ({traffic.sql / traffic.requests:.0f} ms SQL)"
        if traffic.requests
        else ""
    )
    unread = f" · {traffic.unreadable} unreadable lines" if traffic.unreadable else ""
    return (
        f"{name}: {traffic.requests} requests · {traffic.slow} over 2 s{average} · {traffic.client_errors} HTTP 4xx"
        f" · {traffic.server_errors} HTTP 5xx · {traffic.log_errors} logged errors{unread}"
    )


def describe_slowness(reading: Slowness) -> dict[str, object]:
    short, long = period(reading, whole_day=False), period(reading, whole_day=True)
    details = [exact(short, reading.hour)]
    shown: dict[str, object] = {"answer": answer(reading), "hour": f"{short}: {slow_part(reading.hour)}"}
    if long != short:
        shown["day"] = f"{long}: {slow_part(reading.day)}"
        details.append(exact(long, reading.day))
    if reading.worst and reading.worst_at:
        at = eastern(reading.worst_at, show_date=True)
        shown["worst"] = f"Worst five minutes, from {at}: {slow_part(reading.worst)}"
        details.append(exact("Worst five minutes", reading.worst))
    if reading.peak_mib is not None:
        details.append(f"Web memory with cache: {reading.memory_mib} MiB now · {reading.peak_mib} MiB peak since it started")
    details.append(f"Web pages loaded at once: up to {reading.workers}")
    if reading.since and not reading.covers(DAY):
        shown["seen"] = f"Launchplane can only see back to {eastern(reading.since, show_date=True)}."
    return shown | {"details": "\n".join(details)}


class SlowSite(models.Model):
    _inherit = "launchplane.product"

    def _before_restart(self) -> str:
        row = cast(Site, self)._last_restart()  # pyright: ignore[reportPrivateUsage]
        before = Restart.model_validate(row["applied_settings"] or {}).before if row else None
        if not before or before.since < datetime.now(UTC) - DAY - HOUR:
            return ""
        return f"Before the last restart, from {eastern(before.since, show_date=True)}: {slow_part(before.traffic)}"

    def action_slow(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        values: dict[str, object] = {"product_id": self.id, "before": self._before_restart()}
        try:
            reply = call_operation(self.env, "site_slow", {"product": self.ids[0]}, seconds=25)
            shown = describe_slowness(Slowness.model_validate(reply.body)) if reply.status == HTTPStatus.OK else {"answer": UNREAD}
        except OperationsUnavailable, ValidationError:
            shown = {"answer": UNREAD}
        dialog = self.env["launchplane.site.slow"].create([values | shown])
        return open_form("launchplane.site.slow", dialog.ids[0], f"Why is it slow? · {self.display_name}") | {"target": "new"}


class SiteSlowness(models.TransientModel):
    _name = "launchplane.site.slow"
    _description = "Why a site is slow"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    answer = fields.Char(readonly=True)
    hour = fields.Char(readonly=True)
    day = fields.Char(readonly=True)
    worst = fields.Char(readonly=True)
    before = fields.Char(readonly=True)
    seen = fields.Char(readonly=True)
    details = fields.Text(readonly=True)
