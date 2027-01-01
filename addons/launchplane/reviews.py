from odoo import api, fields, models
from odoo.exceptions import AccessError

from launchplane.record import RELEASE_HELD, Refused, Stands, Verdict
from launchplane.steps import Outcome

from .people import has_group, is_director_client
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
    source_link = fields.Char(readonly=True, copy=False)
    notice_id = fields.Many2one("mail.message", readonly=True, ondelete="set null")
    emailed_at = fields.Datetime(readonly=True, copy=False)
    testing_id = fields.Many2one("launchplane.request", required=True, ondelete="restrict")
    testing_settings = fields.Char(readonly=True)
    baseline_id = fields.Many2one("launchplane.request", string="Production request", ondelete="restrict")
    backup_id = fields.Many2one("launchplane.backup", ondelete="restrict")
    production_use = fields.Selection(PRODUCTION_USES, default=LIVE, required=True, readonly=True)  # pyright: ignore[reportArgumentType]
    build = fields.Char(required=True)
    source = fields.Char()
    baseline = fields.Char()
    addresses = fields.Json(readonly=True, copy=False)
    adoption = fields.Json(readonly=True, copy=False, groups="base.group_system")
    changes = fields.Text(required=True)
    invited_at = fields.Datetime(required=True)
    decision = fields.Selection([("accept", "Accepted"), ("reject", "Rejected")])  # pyright: ignore[reportArgumentType]
    reason = fields.Text()
    temporary_hotfix = fields.Boolean(readonly=True, copy=False)
    decided_by_id = fields.Many2one("res.users", ondelete="restrict")
    decided_at = fields.Datetime()
    rejection_host_failed_at = fields.Datetime(readonly=True, copy=False)
    # The Client's own yes that a second try of the same build stands on.
    first_review_id = fields.Many2one("launchplane.release.review", readonly=True, copy=False, ondelete="restrict")
    # They want this version after all, and it is being checked again. Their no stands until they are asked.
    asks_again = fields.Boolean(readonly=True, copy=False)
    reopened_review_id = fields.Many2one("launchplane.release.review", readonly=True, copy=False, ondelete="restrict")

    def _is_current(self) -> bool:
        if self.temporary_hotfix:
            return self._eligible()
        return self.ids == current_review(self, self["product_id"], self["client_id"]).ids

    def _was_rejected(self) -> bool:
        return bool(self._rejection())

    def _rejection(self) -> ReleaseReview:
        if self.production_use == PRELAUNCH:
            return records(self.env, ReleaseReview)
        return records(self.env, ReleaseReview).search(
            [
                ("product_id", "=", self["product_id"].id),
                ("client_id", "=", self["client_id"].id),
                ("build", "=", self.build),
                ("decision", "=", "reject"),
                ("reopened_review_id", "=", False),
            ],
            order="id desc",
            limit=1,
        )

    # An undone rejection counts too: it ends the older answers, and the Client is asked anew.
    def _rejected_since(self) -> bool:
        same = [("product_id", "=", self["product_id"].id), ("client_id", "=", self["client_id"].id), ("build", "=", self.build)]
        return bool(self.search_count(fields.Domain([*same, ("decision", "=", "reject"), ("id", ">", self.id)]), limit=1))

    def _superseded(self) -> bool:
        switched = records(self.env, MoveRequest).search(
            [("product_id", "=", self["product_id"].id), ("rollback_of_id", "!=", False), ("release_verdict", "=", "committed")]
        )
        undone: MoveRequest = switched.filtered(serves_the_earlier_build)["rollback_of_id"]
        while undone:
            if self in undone["release_review_id"]:
                return True
            # A settings change keeps the build it started from, so undoing it undoes that build's acceptance.
            undone = undone["settings_source_id"]
        return False

    def _eligible(self) -> bool:
        if not self.temporary_hotfix:
            return self._matches_production_use()
        switches = [("product_id", "=", self["product_id"].id), ("lane", "=", "production"), ("release_verdict", "=", "committed")]
        latest = records(self.env, MoveRequest).search(fields.Domain(switches), order="id desc", limit=1)
        return self._matches_production_use() and latest.stands == Stands.DONE and latest["release_review_id"] == self

    def _matches_production_use(self) -> bool:
        current = self["product_id"]["production_use"]
        return self.production_use == current or (
            self.production_use == FIRST_LIVE_RELEASE and current == LIVE and self.decision == "accept"
        )

    def _has_switched(self) -> bool:
        return bool(
            records(self.env, MoveRequest).search_count(
                [
                    ("product_id", "=", self["product_id"].id),
                    ("id", ">", self["baseline_id"].id or 0),
                    ("build", "=", self.build),
                    "|",
                    ("release_review_id.production_use", "in", [FIRST_LIVE_RELEASE, LIVE]),
                    ("rollback_to_id", "!=", False),
                    ("release_verdict", "not in", [Verdict.ABANDONED, Verdict.NONE]),
                    ("release_rollback_verified", "=", False),
                    "|",
                    ("release_switch_sent", "=", True),
                    ("release_verdict", "=", "committed"),
                ],
                limit=1,
            )
        )

    def _refusal(self, *, accepting: bool) -> str | None:
        if not self._matches_production_use():
            return RELEASE_USE_CHANGED
        if not self._is_current():
            return REVIEW_REPLACED
        if self.temporary_hotfix:
            return None
        if not accepting and self._has_switched():
            return RELEASE_SWITCHING
        if accepting and self._superseded():
            return RELEASE_ROLLED_BACK
        if accepting and self._was_rejected():
            return RELEASE_REJECTED
        if accepting and self["product_id"]["releases_held"]:
            return RELEASE_HELD
        return None

    def _request(self) -> MoveRequest:
        return records(self.env, MoveRequest).search([("release_review_id", "=", self.id)], order="id desc", limit=1)

    def _last_release_pause(self) -> int:
        return self["baseline_id"].sudo().release_pause_seconds or 0

    def _save_decision(self, actor: int, decision: str, reason: str) -> None:
        self.write(
            {
                "decision": decision,
                "reason": reason,
                "decided_by_id": actor,
                "decided_at": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
                "rejection_host_failed_at": False,
            }
        )


# The Client's yes to this very build, from its first try. A second try stands on it only while it holds.
def standing_yes(row: MoveRequest) -> ReleaseReview:
    review = row["release_review_id"]["first_review_id"] or row["release_review_id"]
    holds = (
        review.decision == "accept"
        and review.build == row.build
        and review["client_id"] == row["product_id"]["client_id"]
        and review._matches_production_use()  # pyright: ignore[reportPrivateUsage]
        and not review._superseded()  # pyright: ignore[reportPrivateUsage]
        and not review._rejected_since()  # pyright: ignore[reportPrivateUsage]
    )
    return review if holds else review.browse()


# After a failed public check the undone build can be serving again. Failed jobs leave the earlier build serving.
def serves_the_earlier_build(rollback: MoveRequest) -> bool:
    answer: dict[str, object] = rollback["saved_answer"] or {}
    return rollback.stands == Stands.DONE or answer.get("outcome") == Outcome.BACKGROUND_SERVICE_FAILED


def has_standing_acceptance(row: models.BaseModel) -> bool:
    return row["production_use"] == PRELAUNCH or is_director_client(row["client_id"])


def uses_standing_acceptance(review: ReleaseReview) -> bool:
    return has_standing_acceptance(review) and (not review.temporary_hotfix or review.production_use == PRELAUNCH)


# A refresh of Testing opens a new review of the same build. The Client already has the email about it.
def was_emailed(review: ReleaseReview) -> bool:
    same = fields.Domain([("product_id", "=", review["product_id"].id), ("client_id", "=", review["client_id"].id)])
    return bool(review.search_count(same & fields.Domain([("build", "=", review.build), ("emailed_at", "!=", False)]), limit=1))


# Someone's first sign-in has no inbox notice waiting, but it opens their release or the page that lists it.
# A review reopened after an undo was reopened by the Client.
def was_told(review: ReleaseReview) -> bool:
    signed_in = any(user["login_date"] and user["login_date"] >= review["create_date"] for user in review["client_id"]["user_ids"])
    reopened = review.search_count([("reopened_review_id", "=", review.id)], limit=1)
    return bool(review["notice_id"] or signed_in or reopened) or was_emailed(review)


def open_rejection_incidents(env: api.Environment, products: list[int] | None = None) -> list[ReleaseReview]:
    leaves: list[tuple[str, str, bool | list[int]]] = [("rejection_host_failed_at", "!=", False), ("decision", "=", False)]
    if products is not None:
        leaves.append(("product_id", "in", products))
    incidents = records(env, ReleaseReview).sudo().search(fields.Domain(leaves))
    return [
        review
        for review in incidents
        if review["client_id"] == review["product_id"]["client_id"] and not review._refusal(accepting=False)  # pyright: ignore[reportPrivateUsage]
    ]


# An acceptance the Client took back is only history. An undone rejection still ends the older answers.
COUNTED = ("|", ("reopened_review_id", "=", False), ("decision", "=", "reject"))


def current_review(reviews: ReleaseReview, product: models.BaseModel, client: models.BaseModel) -> ReleaseReview:
    candidates = reviews.search([("product_id", "=", product.id), ("client_id", "=", client.id), *COUNTED])
    return next((row for row in candidates if row._eligible()), reviews.browse())  # pyright: ignore[reportPrivateUsage]


def client_reviews(env: api.Environment) -> ReleaseReview:
    user = env.user
    if not user["active"] or has_group(env, "launchplane.group_agent"):
        # noinspection PyProtectedMember
        raise AccessError(env._("Only the product's signed-in Client can decide a release."))  # pyright: ignore[reportUnknownMemberType]
    partner = user["partner_id"].id
    scope = fields.Domain(
        [
            *COUNTED,
            ("client_id", "=", partner),
            ("product_id.client_id", "=", partner),
            "|",
            ("temporary_hotfix", "=", True),
            ("product_id.active", "=", True),
            ("production_use", "!=", PRELAUNCH),
            ("product_id.production_use", "!=", PRELAUNCH),
        ]
    )
    if is_director_client(user["partner_id"]):
        scope &= fields.Domain("temporary_hotfix", "=", True)
    return records(env, ReleaseReview).sudo().search(scope)


def existing_decision(review: ReleaseReview, actor: int, decision: str, reason: str) -> bool:
    if review["reopened_review_id"]:
        raise Refused(REVIEW_REPLACED)
    if not review.decision:
        return False
    if review["decided_by_id"].id != actor or review.decision != decision or (review.reason or "") != reason:
        raise Refused(RELEASE_ALREADY_DECIDED)
    return True


def review_lock(product: models.BaseModel) -> None:
    product["team_id"]._lock_release()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    product.env.invalidate_all()


RELEASE_REJECTED = "The Client rejected this build."

RELEASE_USE_CHANGED = "The product's production use changed. Request a new release."
REVIEW_REPLACED = "A newer invitation replaced this release review."
RELEASE_SWITCHING = "This release is already switching."
RELEASE_STARTED = "This release has already started."
RELEASE_ROLLED_BACK = "This acceptance was superseded by a rollback. Request a new release review."
RELEASE_ALREADY_DECIDED = "This release review already has a decision."
