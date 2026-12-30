from datetime import datetime
from os import environ
from typing import Any

from odoo import api
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.record import Stands

from .requests import LATE, LATE_LIMIT, MoveRequest, records, waits_for_other_backup, was_set_aside
from .store import CLEAR_RELEASE_WINDOW, RequestStore, another_production_request_goes_first, is_late, lock_requests


def why_late(row: MoveRequest) -> str:
    if row["product_id"].releases_held:
        return "Updates were paused."
    if waits_for_other_backup(row):
        return "Another backup was still running."
    return "Other work on the site was still running." if another_production_request_goes_first(row) else ""


# A try leaves a backup and a generation behind. The new time starts from a fresh request.
def without_tries(row: MoveRequest) -> MoveRequest:
    if not row["attempt_ids"]:
        return row
    row.record_end(Stands.REPLACED)
    row.flush_recordset(["stands"])
    fresh = RequestStore.replace_release(row)
    fresh.write({"release_at": row.release_at, "release_retry": row.release_retry})
    return fresh


# The worker won't start a late release either. This says why, and gets the person a message.
def set_aside_late_releases(registry: Registry, now: datetime) -> None:
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1":
        return
    at = now.replace(tzinfo=None)
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        late: list[Any] = [("lane", "=", "production"), ("release_at", "<", at - LATE_LIMIT)]
        for row in records(env, MoveRequest).search([*late, ("stands", "in", [Stands.WAITING, Stands.WORKING])], order="id"):
            lock_requests(row)
            if was_set_aside(row) or not is_late(row, at):
                continue
            waits = {"error": f"{LATE} {why_late(row)}".strip(), "waiting_for": "Release window", "waiting_since": at}
            row.write(CLEAR_RELEASE_WINDOW | {"retry_at": False} | waits)
            without_tries(row).write(waits)
