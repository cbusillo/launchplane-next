from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request
from pydantic import BaseModel, TypeAdapter, ValidationError

from launchplane.docker_answers import ContainerHostError
from launchplane.instance import Verdict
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
from .requests import MoveRequest, records, release_bound
from .rollback import signed_in_director

UNREAD = "Launchplane couldn't read this site's backups. Reload this page to try again."
RELEASE_FIRST = "Testing is being prepared for a release. Open a backup once that is done."
CHECKS = {"ok": "Passed", "failed": "Failed"}
SHOWS_FAILURE = timedelta(days=1)


class KeptBackup(BaseModel):
    volume: str
    at: int
    check: str
    # The data folder a release named. Empty when the site had none yet, absent on the host's own backups.
    data_set: str | None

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


# A release keeps the site's data folder. The folder cannot be older than the first release in a row that used it,
# and a release may wait for hours after it was accepted, so count from when its work began.
def data_kept_since(site: Product, data_set: str) -> datetime | None:
    domain = fields.Domain([("product_id", "=", site.id), ("lane", "=", "production"), ("work", "=", Work.MOVE)])
    since = None
    for row in records(site.env, MoveRequest).search(
        domain & fields.Domain("release_verdict", "=", Verdict.COMMITTED), order="id desc"
    ):
        answer: dict[str, Any] = row.sudo()["saved_answer"] or {}
        if (answer.get("data_set") or data_set) != data_set:
            break
        began = row["attempt_ids"][:1]["create_date"] or row["create_date"]
        since = cast(datetime, began).replace(tzinfo=UTC)
    return since


def is_active(job: MoveRequest) -> bool:
    return job.stands in recovery.ACTIVE


def failed_lately(job: MoveRequest) -> bool:
    ended = job.ended_at
    return (
        job.stands == Stands.FAILED and isinstance(ended, datetime) and datetime.now(UTC) - ended.replace(tzinfo=UTC) < SHOWS_FAILURE
    )


def row_state(job: MoveRequest) -> str:
    states = {Stands.WORKING: "Opening", Stands.WAITING: "Waiting"}
    return states.get(Stands(str(job.stands)), "Didn't open" if failed_lately(job) else "")


def opening_line(job: MoveRequest, names: dict[str, str]) -> str:
    backup = f"The backup from {names[str(job.backup)]}" if str(job.backup) in names else "The backup"
    lines = {
        "Opening": f"{backup} is opening in Testing.",
        "Waiting": f"{backup} is waiting to open. {job.wait_reason or ''}",
        "Didn't open": f"{backup} didn't open. {job.error or ''}",
    }
    return lines.get(row_state(job), "").strip()


def testing_line(jobs: MoveRequest, names: dict[str, str]) -> str:
    if opened := jobs.filtered("backup"):
        return " ".join(filter(None, (opening_line(job, names) for job in opened)))
    active = jobs.filtered(is_active)
    if active.filtered(release_bound):
        return RELEASE_FIRST
    return "Testing is being updated." if active else ""


class SiteBackups(models.Model):
    _inherit = "launchplane.product"

    site_opens_backups = fields.Boolean(compute="_compute_opens_backups", groups="base.group_system")

    def _compute_opens_backups(self) -> None:
        for site in self:
            director = bool(request and signed_in_director())
            site.site_opens_backups = director and bool(site.id) and opens_backups(cast(Product, site))

    def _testing_jobs(self) -> MoveRequest:
        jobs = records(self.env, MoveRequest)
        domain = fields.Domain([("product_id", "=", self.id), ("lane", "=", "testing")])
        active = jobs.search(domain & fields.Domain("stands", "in", recovery.ACTIVE), order="id desc")
        return active or jobs.search(domain & fields.Domain("work", "=", Work.REFRESH), order="id desc", limit=1)

    def read_backups(self) -> dict[str, JsonValue]:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        site = records(self.env, Product).browse(self.ids)
        found = read_backups(site)
        kept = found or []
        snapshot = None
        with suppress(inventory.InventoryUnavailable):
            snapshot = inventory.read_snapshot(self.env)
        data_set = (snapshot.production_subjects.get(site.ids[0], "") if snapshot else "").rpartition("/")[2]
        since = data_kept_since(site, data_set) if data_set else None
        shown = data_health(site, snapshot)[site.ids[0]].backup_at if snapshot else None
        names = {backup.volume: recovery.day_taken(backup.taken) for backup in kept}
        jobs = self._testing_jobs()
        states = {str(job.backup): row_state(job) for job in jobs if job.backup}
        rows: list[JsonValue] = [
            {
                "volume": backup.volume,
                "taken": names[backup.volume],
                "check": CHECKS.get(backup.check, "Not yet"),
                "shown": shown == backup.taken,
                "state": states.get(backup.volume, ""),
                "too_old": bool(since and (backup.taken < since or backup.data_set not in (None, data_set))),
            }
            for backup in kept
        ]
        return {
            "problem": UNREAD if found is None else "",
            "rows": rows,
            "status": testing_line(jobs, names),
            "busy": any(is_active(job) for job in jobs),
            "request": jobs.ids[0] if jobs else 0,
            "testing": str(self["testing_address"] or ""),
        }

    def open_backup(self, volume: str) -> None:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        if self._testing_jobs().filtered(lambda job: is_active(job) and release_bound(job)):
            raise UserError(RELEASE_FIRST)
        asked = Asked(product=str(self["name"]), lane="testing", work=Work.REFRESH, backup=str(volume))
        # noinspection PyProtectedMember
        response = Moves._admit(asked)  # pyright: ignore[reportPrivateUsage]
        if response.status_code != HTTPStatus.ACCEPTED:
            raise UserError(response.get_json()["error"])
