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
    slow = f"{traffic.slow:,} of {traffic.requests:,} slow"
    errors = "error" if traffic.server_errors == 1 else "errors"
    return f"{slow}, {traffic.server_errors:,} {errors}" if traffic.server_errors else slow


def period(reading: Slowness, *, whole_day: bool) -> str:
    if reading.covers(DAY if whole_day else HOUR):
        return "Last day" if whole_day else "Last hour"
    return f"Since {eastern(reading.since)}" if reading.since else "So far"


def cause(reading: Slowness, worst: Traffic) -> str:
    if reading.was_full:
        when = eastern(reading.worst_at) if reading.worst_at else ""
        at = f" {when}" if " at " in when else f" at {when}" if when else ""
        return f"The site was full{at}. Resize can help."
    many = worst.slow_sql >= DATABASE_SHARE * worst.slow_elapsed
    why = "A few pages look up many records." if many else "A few pages are slow."
    return f"The site wasn't full. {why} Resize may not help."


def answer(reading: Slowness) -> str:
    hour, worst, when = reading.hour, reading.worst, period(reading, whole_day=False)
    if not hour.requests:
        if hour.unreadable:
            return "Can't read this site's log."
        return f"{when}: nothing loaded. If people are using it, restart it."
    if hour.slow and worst:
        return f"Slow. {cause(reading, worst)}"
    if hour.server_errors:
        return "Not slow, but some pages fail."
    return f"Fine now, slow earlier. {cause(reading, worst)}" if worst and worst.slow else "Fine now."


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
        at = eastern(reading.worst_at)
        name = "Worst 5 minutes" if reading.worst_seconds >= PERIOD else "Worst minutes"
        shown["worst"] = f"{name}, {at}: {slow_part(reading.worst)}"
        details.append(exact(name, reading.worst))
    if reading.peak_mib is not None:
        details.append(f"Web memory with cache: {reading.memory_mib} MiB now · {reading.peak_mib} MiB peak since it started")
    details.append(f"Web pages loaded at once: up to {reading.workers}")
    if reading.since:
        details.append(f"Log read back to {eastern(reading.since)}")
    if reading.since and not reading.covers(DAY):
        shown["seen"] = f"Log starts {eastern(reading.since)}."
    return shown | {"details": "\n".join(details)}


class SlowSite(models.Model):
    _inherit = "launchplane.product"

    def _before_restart(self) -> str:
        domain = fields.Domain([("product_id", "=", self.id), ("work", "=", Work.RESTART), ("stands", "=", Stands.DONE)])
        row = records(self.env, MoveRequest).search(domain, order="id desc", limit=1)
        before = Restart.model_validate(row["applied_settings"]).before if row else None
        if not before or before.since < datetime.now(UTC) - DAY - HOUR:
            return ""
        return f"Before restart, from {eastern(before.since)}: {slow_part(before.traffic)}"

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
            "name": f"Performance · {self.display_name}",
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
