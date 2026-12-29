from datetime import UTC, datetime
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.record import Stands

from .recovery import open_form
from .release_time import ReleaseTime, time_choice
from .requests import MoveRequest, records
from .reviews import ReleaseReview, has_standing_acceptance, review_lock
from .rollback import signed_in_director
from .store import CLEAR_RELEASE_WINDOW, RequestStore, lock_requests, waits_for_release_window


def waits_until(row: MoveRequest) -> datetime | None:
    at = row.release_at
    waits = row.stands == Stands.WAITING and row.lane == "production" and not row["attempt_ids"]
    return at if waits and isinstance(at, datetime) and at > datetime.now(UTC).replace(tzinfo=None) else None


def accepted_by_reader(row: MoveRequest) -> bool:
    review: ReleaseReview = row["release_review_id"]
    if has_standing_acceptance(row["product_id"]):
        return bool(request and signed_in_director())
    return bool(review and review["decided_by_id"].id == row.env.uid)


def can_change_time(row: MoveRequest) -> bool:
    asked = row.sudo()
    return bool(asked and waits_until(asked)) and accepted_by_reader(asked)


def open_schedule(row: MoveRequest) -> dict[str, Any]:
    if not can_change_time(row):
        raise UserError(row.env._("This changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
    asked = row.sudo()
    choice = time_choice(asked["product_id"]) | {"request_id": row.id, "start": "pick", "pick_at": asked.release_at}
    window = row.env["launchplane.release.schedule"].create([choice])
    return open_form("launchplane.release.schedule", window.ids[0], "When should it go live?") | {"target": "new"}


class ReleaseSchedule(models.TransientModel):
    _name = "launchplane.release.schedule"
    _inherit = "launchplane.release.time"
    _description = "Change when a release goes live"

    request_id = fields.Many2one("launchplane.request", required=True, readonly=True, ondelete="cascade")

    def action_save(self) -> dict[str, Any]:
        self.ensure_one()
        at = cast(ReleaseTime, self)._release_at()  # pyright: ignore[reportPrivateUsage]
        row = records(self.env, MoveRequest).browse(self["request_id"].id)
        row.check_access("read")
        review_lock(row.sudo()["product_id"])
        lock_requests(row.sudo())
        if not can_change_time(row):
            raise UserError(self.env._("Too late to change it. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        asked = row.sudo()
        asked.release_at = at
        if waits_for_release_window(asked):
            asked.write(CLEAR_RELEASE_WINDOW | {"retry_at": False})
            RequestStore.wait_for_release_time(asked, datetime.now(UTC).replace(tzinfo=None))
        return {"type": "ir.actions.act_window_close"}
