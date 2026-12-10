from odoo import api, fields, models
from odoo.exceptions import AccessError

from launchplane.record import RELEASE_HELD, Refused

from .people import has_group
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, PRODUCTION_USES
from .requests import MoveRequest, records


class ReleaseReview(models.Model):
    _name = "launchplane.release.review"
    _description = "Release review"
    _order = "id desc"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="restrict", index=True)
    client_id = fields.Many2one("res.partner", required=True, ondelete="restrict")
    asked_by_id = fields.Many2one("res.users", readonly=True, ondelete="restrict")
    relayed_by_id = fields.Many2one("res.users", readonly=True, ondelete="restrict")
    notice_id = fields.Many2one("mail.message", readonly=True, ondelete="set null")
    testing_id = fields.Many2one("launchplane.request", required=True, ondelete="restrict")
    baseline_id = fields.Many2one("launchplane.request", string="Production request", required=True, ondelete="restrict")
    backup_id = fields.Many2one("launchplane.backup", required=True, ondelete="restrict")
    production_use = fields.Selection(PRODUCTION_USES, default=LIVE, required=True, readonly=True)  # pyright: ignore[reportArgumentType]
    build = fields.Char(required=True)
    source = fields.Char()
    baseline = fields.Char(required=True)
    changes = fields.Text(required=True)
    invited_at = fields.Datetime(required=True)
    decision = fields.Selection([("accept", "Accepted"), ("reject", "Rejected")])  # pyright: ignore[reportArgumentType]
    reason = fields.Text()
    decided_by_id = fields.Many2one("res.users", ondelete="restrict")
    decided_at = fields.Datetime()

    def _is_current(self) -> bool:
        return self.ids == self.search([("product_id", "=", self["product_id"].id)], limit=1).ids

    def _was_rejected(self) -> bool:
        if self.production_use == PRELAUNCH:
            return False
        return bool(
            self.search_count(
                [
                    ("product_id", "=", self["product_id"].id),
                    ("client_id", "=", self["client_id"].id),
                    ("build", "=", self.build),
                    ("decision", "=", "reject"),
                ],
                limit=1,
            )
        )

    def _superseded(self) -> bool:
        return bool(
            records(self.env, MoveRequest).search_count(
                [("rollback_of_id.release_review_id", "=", self.id), ("stands", "=", "done"), ("release_verdict", "=", "committed")],
                limit=1,
            )
        )

    def _matches_production_use(self) -> bool:
        current = self["product_id"]["production_use"]
        return self.production_use == current or (
            self.production_use == FIRST_LIVE_RELEASE and current == LIVE and self.decision == "accept"
        )

    def _refusal(self, *, accepting: bool) -> str | None:
        if not self._matches_production_use():
            return "The product's production use changed. Request a new release."
        if not self._is_current():
            return "A newer invitation replaced this release review."
        if not accepting and records(self.env, MoveRequest).search_count(
            [
                ("product_id", "=", self["product_id"].id),
                "|",
                ("release_review_id", "!=", False),
                ("rollback_to_id", "!=", False),
                ("build", "=", self.build),
                "|",
                ("release_review_id", "=", False),
                ("release_review_id.production_use", "!=", PRELAUNCH),
                "|",
                ("release_switch_sent", "=", True),
                ("release_verdict", "=", "committed"),
            ],
            limit=1,
        ):
            return "This release is already switching."
        if accepting and self._superseded():
            return "This acceptance was superseded by a rollback. Request a new release review."
        if accepting and self._was_rejected():
            return RELEASE_REJECTED
        if accepting and self["product_id"]["releases_held"]:
            return RELEASE_HELD
        return None

    def _request(self) -> MoveRequest:
        return records(self.env, MoveRequest).search([("release_review_id", "=", self.id)], order="id desc", limit=1)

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
    scope = fields.Domain(
        [
            ("client_id", "=", partner),
            ("product_id.client_id", "=", partner),
            ("product_id.director_standing", "=", False),
            ("production_use", "!=", PRELAUNCH),
            ("product_id.production_use", "!=", PRELAUNCH),
        ]
    )
    return records(env, ReleaseReview).sudo().search(scope)


def existing_decision(review: ReleaseReview, actor: int, decision: str, reason: str) -> bool:
    if not review.decision:
        return False
    if review["decided_by_id"].id != actor or review.decision != decision or (review.reason or "") != reason:
        raise Refused("This release review already has a decision.")
    return True


def review_lock(product: models.BaseModel) -> None:
    product["team_id"]._lock_release()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    product.env.invalidate_all()


RELEASE_REJECTED = "The Client rejected this build."
