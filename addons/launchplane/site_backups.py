from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request
from pydantic import BaseModel, TypeAdapter, ValidationError

from launchplane.docker_answers import ContainerHostError
from launchplane.judge import Work
from launchplane.record import Asked, Stands
from launchplane.secret_boundary import JsonValue

from . import inventory, recovery
from .backup_work import ProductionStorage
from .description import product_description
from .hosts import lane_host
from .models import data_health
from .moves import Moves
from .operations import OperationsUnavailable, call_operation
from .reports import Product
from .requests import MoveRequest, records
from .rollback import signed_in_director

UNREAD = "Launchplane couldn't read this site's backups. Reload this page to try again."
CHECKS = {"ok": "Passed", "failed": "Failed"}
SHOWS_FAILURE = timedelta(days=1)


class KeptBackup(BaseModel):
    volume: str
    at: int
    check: str
    data_set: str

    @property
    def taken(self) -> datetime:
        return datetime.fromtimestamp(self.at, UTC)


KEPT = TypeAdapter(list[KeptBackup])


def opens_backups(site: Product) -> bool:
    description = product_description(site["description"])
    if not description.database or not description.odoo:
        return False
    try:
        source = ProductionStorage.for_registration(site)
        testing = lane_host(site.env, str(site.name), "testing")
    except ContainerHostError:
        return False
    return bool(source and source.attached.guest and testing and testing.address != source.address)


def read_backups(site: Product) -> list[KeptBackup] | None:
    try:
        reply = call_operation(site.env, "site_backups", {"product": site.ids[0]}, seconds=15)
        return KEPT.validate_python(reply.body) if reply.status == HTTPStatus.OK else None
    except OperationsUnavailable, ValidationError:
        return None


# A release keeps the site's data folder, so every backup taken since the first release on it holds that folder.
def data_kept_since(site: Product, snapshot: inventory.Snapshot | None) -> datetime | None:
    data_set = (snapshot.production_subjects.get(site.ids[0], "") if snapshot else "").rpartition("/")[2]
    domain = fields.Domain([("product_id", "=", site.id), ("lane", "=", "production"), ("work", "=", Work.MOVE)])
    for row in records(site.env, MoveRequest).search(domain & fields.Domain("stands", "=", Stands.DONE), order="id"):
        answer: dict[str, Any] = row.sudo()["saved_answer"] or {}
        if data_set and answer.get("data_set") == data_set and isinstance(row.ended_at, datetime):
            return row.ended_at.replace(tzinfo=UTC)
    return None


def capitalized(text: str) -> str:
    return text[:1].upper() + text[1:]


def failed_lately(job: MoveRequest) -> bool:
    ended = job.ended_at
    return (
        job.stands == Stands.FAILED and isinstance(ended, datetime) and datetime.now(UTC) - ended.replace(tzinfo=UTC) < SHOWS_FAILURE
    )


def row_state(job: MoveRequest) -> str:
    if job.stands in recovery.ACTIVE:
        return "Opening"
    return "Didn't open" if failed_lately(job) else ""


def opening_line(job: MoveRequest, names: dict[str, str]) -> str:
    backup = f"the backup from {names[str(job.backup)]}" if str(job.backup) in names else "the backup"
    if job.stands in recovery.ACTIVE:
        reason = str(job.wait_reason or "") if job.next_actor not in (False, "Launchplane", "Lane worker") else ""
        return f"Opening {backup} in Testing. {reason}".strip()
    if failed_lately(job):
        return f"{capitalized(backup)} didn't open. {job.error or ''}".strip()
    return ""


class SiteBackups(models.Model):
    _inherit = "launchplane.product"

    site_opens_backups = fields.Boolean(compute="_compute_opens_backups", groups="base.group_system")

    def _compute_opens_backups(self) -> None:
        for site in self:
            director = bool(request and signed_in_director())
            site.site_opens_backups = director and bool(site.id) and opens_backups(cast(Product, site))

    def _newest_refresh(self) -> MoveRequest:
        domain = fields.Domain([("product_id", "=", self.id), ("lane", "=", "testing"), ("work", "=", Work.REFRESH)])
        return records(self.env, MoveRequest).search(domain, order="id desc", limit=1)

    def read_backups(self) -> dict[str, JsonValue]:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        site = records(self.env, Product).browse(self.ids)
        kept = read_backups(site)
        if kept is None:
            return {"problem": UNREAD, "rows": []}
        snapshot = None
        with suppress(inventory.InventoryUnavailable):
            snapshot = inventory.read_snapshot(self.env)
        since = data_kept_since(site, snapshot)
        shown = data_health(site, snapshot)[site.ids[0]].backup_at if snapshot else None
        names = {backup.volume: recovery.day_taken(backup.taken) for backup in kept}
        job = self._newest_refresh()
        named = job if job.backup else job.browse()
        rows: list[JsonValue] = [
            {
                "volume": backup.volume,
                "taken": names[backup.volume],
                "check": CHECKS.get(backup.check, "Not yet"),
                "shown": shown == backup.taken,
                "state": row_state(named) if named and named.backup == backup.volume else "",
                "too_old": bool(since and not backup.data_set and backup.taken < since),
            }
            for backup in kept
        ]
        return {
            "rows": rows,
            "status": opening_line(named, names) if named else "",
            "opening": bool(named and named.stands in recovery.ACTIVE),
            "request": named.ids[0] if named else 0,
            "testing": str(self["testing_address"] or ""),
        }

    def open_backup(self, volume: str) -> None:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        asked = Asked(product=str(self["name"]), lane="testing", work=Work.REFRESH, backup=volume)
        # noinspection PyProtectedMember
        response = Moves._admit(asked)  # pyright: ignore[reportPrivateUsage]
        if response.status_code != HTTPStatus.ACCEPTED:
            raise UserError(response.get_json()["error"])
