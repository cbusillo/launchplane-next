from datetime import datetime
from typing import cast

from odoo import api, fields, models
from odoo.exceptions import AccessError

from launchplane.backup import FRESHNESS
from launchplane.record import Refused

from .people import has_group
from .requests import MoveRequest, records


class ReleaseReview(models.Model):
    _name = "launchplane.release.review"
    _description = "Release review"
    _order = "id desc"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="restrict", index=True)
    client_id = fields.Many2one("res.partner", required=True, ondelete="restrict")
    testing_id = fields.Many2one("launchplane.request", required=True, ondelete="restrict")
    baseline_id = fields.Many2one("launchplane.request", string="Production request", required=True, ondelete="restrict")
    backup_id = fields.Many2one("launchplane.backup", required=True, ondelete="restrict")
    build = fields.Char(required=True)
    baseline = fields.Char(required=True)
    changes = fields.Text(required=True)
    invited_at = fields.Datetime(required=True)
    decision = fields.Selection([("accept", "Accepted"), ("reject", "Rejected")])  # pyright: ignore[reportArgumentType]
    reason = fields.Text()
    decided_by_id = fields.Many2one("res.users", ondelete="restrict")
    decided_at = fields.Datetime()

    def _is_current(self) -> bool:
        return self.ids == self.search([("product_id", "=", self["product_id"].id)], limit=1).ids

    def _refusal(self, *, accepting: bool) -> str | None:
        if not self._is_current():
            return "A newer release review is available."
        if accepting and self["product_id"]["releases_held"]:
            return "Releases are paused. Waiting for the administrator."
        captured = self["backup_id"].captured_at
        if accepting and (not isinstance(captured, datetime) or captured + FRESHNESS < fields.Datetime.now()):  # pyright: ignore[reportUnknownMemberType]
            return "The tested backup is too old. Refresh testing before a new review."
        return None

    def _request(self) -> MoveRequest:
        return records(self.env, MoveRequest).search([("release_review_id", "=", self.id)], limit=1)

    def _save_decision(self, actor: int, decision: str, reason: str) -> None:
        self.write(
            {"decision": decision, "reason": reason, "decided_by_id": actor, "decided_at": fields.Datetime.now()}  # pyright: ignore[reportUnknownMemberType]
        )


def client_reviews(env: api.Environment) -> ReleaseReview:
    user = env.user
    if not user["active"] or has_group(env, "launchplane.group_agent"):
        # noinspection PyProtectedMember
        raise AccessError(env._("Only the product's signed-in Client can decide a release."))  # pyright: ignore[reportUnknownMemberType]
    partner = user["partner_id"].id
    model = cast(ReleaseReview, env["launchplane.release.review"].sudo())
    return model.search(
        [("client_id", "=", partner), ("product_id.client_id", "=", partner), ("product_id.director_standing", "=", False)]
    )


def existing_decision(review: ReleaseReview, actor: int, decision: str, reason: str) -> bool:
    if not review.decision:
        return False
    if review["decided_by_id"].id != actor or review.decision != decision or (review.reason or "") != reason:
        raise Refused("This release review already has a decision.")
    return True


def review_lock(product: models.BaseModel) -> None:
    product["team_id"]._lock_release()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    product.env.invalidate_all()
