from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from odoo import fields, models
from odoo.http import request

from launchplane.judge import Work
from launchplane.record import Stands

from .description import site_or_bot
from .merges import without_form_words
from .recovery import (
    ACTIVE,
    SiteActions,
    eastern,
    is_recovery_request,
    next_release_request,
    open_form,
    opened_release,
    release_step,
    version,
    waiting_line,
)
from .release_reviews import CHECKING_ON_FRESH_DATA, bullets
from .release_state import UNDER_WAY, ReleaseState, Stage, Telling, recorded_time, release_state, tell_release
from .reports import Product
from .requests import MoveRequest, records
from .reviews import ReleaseReview
from .rollback import signed_in_director

RESULT_KEPT = timedelta(days=1)
UNSOLVED = (Stage.FAILED, Stage.JOBS_OFF)


@dataclass(frozen=True)
class ReleaseBox:
    stage: Stage
    line: str
    changes: str
    request: MoveRequest


# The request on testing that holds a question for a Client leads to the live one after their answer.
def newest_release(product: Product) -> MoveRequest:
    asked_or_live = ["|", ("lane", "=", "production"), "&", ("lane", "=", "testing"), ("saved_release_changes", "!=", False)]
    current = [("product_id", "=", product.id), ("stands", "!=", Stands.REPLACED), ("work", "=", Work.MOVE)]
    found = records(product.env(su=True), MoveRequest).search(fields.Domain([*current, *asked_or_live]), order="id desc", limit=1)
    row = found.with_env(product.env)
    while following := next_release_request(row) if row else row:
        row = following
    return row


def last_version(product: Product, before: MoveRequest) -> MoveRequest:
    done = [("product_id", "=", product.id), ("lane", "=", "production"), ("work", "=", Work.MOVE), ("stands", "=", Stands.DONE)]
    return records(product.env, MoveRequest).search([*done, ("id", "<", before.ids[0])], order="id desc", limit=1)


def question_state(row: MoveRequest) -> ReleaseState:
    if row.stands != Stands.DONE:
        return ReleaseState(Stage.WAITING)
    step = opened_release(row)
    asking = step.get("review") and not step.get("waiting")
    stage = Stage.REJECTED if step.get("decision") == "reject" else Stage.ASKING if asking else Stage.WAITING
    return ReleaseState(stage, recorded_time(row.ended_at))


def what_waits(row: MoveRequest, state: ReleaseState) -> str:
    if row.lane == "production":
        return waiting_line(row) if state.stage == Stage.WAITING else ""
    return release_step(row) if row.stands == Stands.DONE else CHECKING_ON_FRESH_DATA


def follow_release(product: Product) -> ReleaseBox | None:
    row = newest_release(product)
    if not row:
        return None
    review: ReleaseReview = row["release_review_id"].sudo()
    question = row.lane == "testing" and (row.stands == Stands.DONE or (row.work == Work.REFRESH and row.stands in ACTIVE))
    state = question_state(row) if question else release_state(review, row)
    recent = state.at and datetime.now(UTC).replace(tzinfo=None) - state.at < RESULT_KEPT
    if state.stage == Stage.ENDED or not (state.stage in UNDER_WAY or state.stage in UNSOLVED or recent):
        return None
    before = row["rollback_of_id"] or review["baseline_id"] or last_version(product, row)
    # A failed hotfix or return says why on the page's own line, which also knows what the server answers.
    if state.stage == Stage.FAILED:
        state = replace(state, kept_old=not is_recovery_request(row) and (state.kept_old or bool(not review and before)))
    telling = Telling(
        clock=eastern,
        calendar=partial(eastern, show_date=True),
        thing=site_or_bot(product),
        waiting=what_waits(row, state),
        old=f"The {version(before)}" if before else "The old version",
    )
    changes = str(review.changes if review and not review.temporary_hotfix else row.sudo()["saved_release_changes"] or "")
    return ReleaseBox(state.stage, tell_release(state, telling), bullets(without_form_words(changes)), row)


class ReleasedProduct(models.Model):
    _inherit = "launchplane.product"

    site_release = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_line = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_changes = fields.Text(compute="_compute_release", groups="base.group_system")
    site_release_request = fields.Integer(compute="_compute_release", groups="base.group_system")
    site_release_busy = fields.Boolean(compute="_compute_release", groups="base.group_system")

    def _compute_release(self) -> None:
        director = bool(request and signed_in_director())
        for site in self:
            box = follow_release(records(self.env, Product).browse(site.ids)) if director and site.ids else None
            site.site_release = box.stage if box else False
            site.site_release_line = box.line if box else False
            site.site_release_changes = box.changes if box else False
            site.site_release_request = box.request.id if box else False
            site.site_release_busy = bool(box and box.stage in UNDER_WAY)

    def action_release_details(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return open_form("launchplane.request", self.site_release_request, "Update")
