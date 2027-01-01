from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Final

from odoo import models

from launchplane.down_alert import eastern_time
from launchplane.record import Stands

from .people import who_acts
from .requests import MoveRequest, as_request, waits_for_other_backup

LONG_AT_WORK: Final = timedelta(minutes=30)
# Tries follow each other within seconds. A longer gap is a planned hour, a person or a restart.
LONGEST_GAP: Final = timedelta(minutes=1)
LONGEST_STEP: Final = 200
STILL_AT_WORK: Final = """\
This is Launchplane, not the Director. {work} has been at work since {since}. Most work takes less than 10 minutes.
Its last finished step: {step}
Read /requests/{number} to see where it stands. Nothing was stopped.
What you write here goes to the Director, so say here only what you found."""


def at_work_since(row: MoveRequest, now: datetime) -> datetime | None:
    if who_acts(row.next_actor) in ("Director", "Client", "Tester") or (waits_for_other_backup(row) and not row.overdue):
        return None
    tries = row["attempt_ids"].sorted("id")
    if not tries:
        return row["create_date"] if row.stands == Stands.WORKING else None
    began = now
    for each in reversed(tries):
        if began - (each["ended_at"] or began) > LONGEST_GAP:
            break
        began = each["create_date"]
    return began if began != now else None


class SlowWork(models.Model):
    _name = "launchplane.request"
    _inherit = "launchplane.request"

    # Asked at each heartbeat of a seat's session. The seat reads only the products it holds.
    def _first_slow(self, told: Collection[str]) -> tuple[str, str] | None:
        now = datetime.now(UTC).replace(tzinfo=None)
        for row in self.search([("stands", "in", [Stands.WORKING, Stands.WAITING])], order="id").sudo():
            command = f"slow-{row.id}"
            since = None if command in told else at_work_since(row, now)
            if since is not None and now - since >= LONG_AT_WORK:
                return command, row._say_still_at_work(since, now)
        return None

    def _say_still_at_work(self, since: datetime, now: datetime) -> str:
        steps = [event["did"] for event in self["attempt_ids"]["event_ids"].sorted("id") if event["did"]]
        return STILL_AT_WORK.format(
            work=as_request(self).attempted(),
            since=eastern_time(since.replace(tzinfo=UTC), now.replace(tzinfo=UTC)),
            step=" ".join(steps[-1].split())[:LONGEST_STEP] if steps else "none yet",
            number=self.id,
        )
