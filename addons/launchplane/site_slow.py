from contextlib import suppress
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from pydantic import ValidationError

from launchplane.judge import Work
from launchplane.record import Stands
from launchplane.restart import Restart
from launchplane.slowness import DAY, HOUR, PERIOD, Slowness, Traffic

from .operations import OperationsUnavailable, call_operation
from .recovery import SiteActions, eastern
from .requests import MoveRequest, records
from .site_power import UNREAD

DATABASE_SHARE = 0.5


def slow_part(traffic: Traffic) -> str:
    slow = f"{traffic.slow:,} of {traffic.requests:,} page loads and clicks took over 2 seconds."
    return f"{slow} {traffic.server_errors:,} ended in an error page." if traffic.server_errors else slow


def period(reading: Slowness, *, whole_day: bool) -> str:
    if reading.covers(DAY if whole_day else HOUR):
        return "In the last day" if whole_day else "In the last hour"
    return f"Since {eastern(reading.since, show_date=True)}" if reading.since else "So far"


def cause(reading: Slowness, worst: Traffic) -> str:
    at = f"At its worst, from {eastern(reading.worst_at, show_date=True)}," if reading.worst_at else "At its worst,"
    if reading.was_full:
        return f"{at} the site was busy almost the whole time, so anyone else had to wait. More power can help."
    if worst.slow_sql >= DATABASE_SHARE * worst.slow_elapsed:
        why = "a few pages were slow because they look up a lot of records."
    else:
        why = "a few pages were slow on their own."
    return f"{at} the site wasn't busy: {why} More power may not help. Show the exact numbers to whoever builds the site."


def answer(reading: Slowness) -> str:
    hour, worst, when = reading.hour, reading.worst, period(reading, whole_day=False)
    if not hour.requests:
        if hour.unreadable:
            return "Launchplane can't read this site's visits, so it can't say whether it is slow."
        return f"{when}, no page finished loading. If people are trying to use the site, it may be frozen. Try Restart."
    if hour.slow and worst:
        return f"Yes, it has been slow. {cause(reading, worst)}"
    if hour.server_errors:
        return "It isn't slow, but some pages end in an error. Show the exact numbers to whoever builds the site."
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
        name = "Worst five minutes" if reading.worst_seconds >= PERIOD else "Worst few minutes"
        shown["worst"] = f"{name}, from {at}: {slow_part(reading.worst)}"
        details.append(exact(name, reading.worst))
    if reading.peak_mib is not None:
        details.append(f"Web memory with cache: {reading.memory_mib} MiB now · {reading.peak_mib} MiB peak since it started")
    details.append(f"Web pages loaded at once: up to {reading.workers}")
    if reading.since:
        details.append(f"Log read back to {eastern(reading.since, show_date=True)}")
    if reading.since and not reading.covers(DAY):
        shown["seen"] = f"Launchplane can only see back to {eastern(reading.since, show_date=True)}."
    return shown | {"details": "\n".join(details)}


class SlowSite(models.Model):
    _inherit = "launchplane.product"

    def _before_restart(self) -> str:
        domain = fields.Domain([("product_id", "=", self.id), ("work", "=", Work.RESTART), ("stands", "=", Stands.DONE)])
        row = records(self.env, MoveRequest).search(domain, order="id desc", limit=1)
        before = Restart.model_validate(row["applied_settings"]).before if row else None
        if not before or before.since < datetime.now(UTC) - DAY - HOUR:
            return ""
        return f"Before the last restart, from {eastern(before.since, show_date=True)}: {slow_part(before.traffic)}"

    def action_slow(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        shown: dict[str, object] = {"answer": UNREAD}
        with suppress(OperationsUnavailable, ValidationError):
            reply = call_operation(self.env, "site_slow", {"product": self.ids[0]}, seconds=25)
            if reply.status == HTTPStatus.OK:
                shown = describe_slowness(Slowness.model_validate(reply.body))
        shown["before"] = self._before_restart()
        return {
            "type": "ir.actions.act_window",
            "name": f"Why is it slow? · {self.display_name}",
            "res_model": "launchplane.site.slow",
            "views": [(False, "form")],
            "target": "new",
            "context": {f"default_{name}": text for name, text in shown.items()},
        }


class SiteSlowness(models.TransientModel):
    _name = "launchplane.site.slow"
    _description = "Why a site is slow"

    answer = fields.Char(readonly=True)
    hour = fields.Char(readonly=True)
    day = fields.Char(readonly=True)
    worst = fields.Char(readonly=True)
    before = fields.Char(readonly=True)
    seen = fields.Char(readonly=True)
    details = fields.Text(readonly=True)
