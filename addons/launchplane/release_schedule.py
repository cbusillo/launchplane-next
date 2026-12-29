from datetime import UTC, datetime
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.record import Stands

from .controllers import has_browser_session
from .recovery import open_form
from .release_time import ReleaseTime, time_choice
from .requests import MoveRequest, records
from .reviews import has_standing_acceptance, review_lock
from .rollback import signed_in_director
from .store import CLEAR_RELEASE_WINDOW, RequestStore, is_planned, lock_requests


def waits_until(row: MoveRequest) -> datetime | None:
    at = row.release_at
    waits = row.stands == Stands.WAITING and row.lane == "production" and not row["attempt_ids"]
    return at if waits and isinstance(at, datetime) and at > datetime.now(UTC).replace(tzinfo=None) else None


def accepted_by_reader(row: MoveRequest) -> bool:
    if not request:
        return False
    review, product = row["release_review_id"], row["product_id"]
    if has_standing_acceptance(product):
        return signed_in_director()
    client = review["client_id"] == product["client_id"] == row.env.user["partner_id"]
    return has_browser_session() and client and review["decided_by_id"].id == row.env.uid


def can_change_time(row: MoveRequest) -> bool:
    asked = row.sudo()
    return bool(asked and (is_planned(asked) or waits_until(asked))) and accepted_by_reader(asked)


def open_schedule(row: MoveRequest) -> dict[str, Any]:
    if not can_change_time(row):
        raise UserError(row.env._("This changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
    asked = row.sudo()
    choice = time_choice(asked["product_id"]) | {"request_id": row.id, "seen_at": asked.release_at}
    if waits_until(asked):
        choice |= {"start": "pick", "pick_at": asked.release_at}
    window = row.env["launchplane.release.schedule"].create([choice])
    return open_form("launchplane.release.schedule", window.ids[0], "When should it go live?") | {"target": "new"}


class ReleaseSchedule(models.TransientModel):
    _name = "launchplane.release.schedule"
    _inherit = "launchplane.release.time"
    _description = "Change when a release goes live"

    request_id = fields.Many2one("launchplane.request", required=True, readonly=True, ondelete="cascade")
    seen_at = fields.Datetime(readonly=True)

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
        if asked.release_at != self.seen_at:
            raise UserError(self.env._("The time changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        asked.release_at = at
        if is_planned(asked):
            asked.write(CLEAR_RELEASE_WINDOW | {"retry_at": False})
            RequestStore.wait_for_release_time(asked, datetime.now(UTC).replace(tzinfo=None))
        return {"type": "ir.actions.act_window_close"}
