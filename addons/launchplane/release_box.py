import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.judge import Work
from launchplane.record import Stands

from .description import site_or_bot
from .home import REASON_UNKNOWN, recovery_failure_reason
from .merges import without_form_words
from .moves import cancel_request
from .people import who_acts
from .recovery import (
    ACTIVE,
    SiteActions,
    is_recovery_request,
    next_release_request,
    open_form,
    opened_release,
    release_step,
    version,
    work_line,
)
from .release_reviews import CHECKING_ON_FRESH_DATA, bullets
from .release_start import can_still_answer
from .release_state import UNDER_WAY, ReleaseState, Stage, recorded_time, release_state, tell_release, waits_for_resume
from .reports import Product
from .requests import MoveRequest, records
from .reviews import ReleaseReview
from .rollback import signed_in_director
from .store import waits_for_release_window

RESULT_KEPT = timedelta(days=1)
UNSOLVED = (Stage.FAILED, Stage.JOBS_OFF)


@dataclass(frozen=True)
class ReleaseBox:
    stage: Stage
    line: str
    kept_old: bool
    changes: str
    request: MoveRequest


# The request on testing that holds a question for a Client leads to the live one after their answer.
def followed_request(product: Product) -> MoveRequest:
    asked_or_live = ["|", ("lane", "=", "production"), "&", ("lane", "=", "testing"), ("saved_release_changes", "!=", False)]
    releases = [("product_id", "=", product.id), ("work", "=", Work.MOVE), ("settings_source_id", "=", False)]
    shown = fields.Domain([*releases, ("stands", "!=", Stands.REPLACED), *asked_or_live])
    model = records(product.env(su=True), MoveRequest)
    active = model.search(shown & fields.Domain("stands", "in", ACTIVE), order="id desc")
    row = (
        active.filtered(lambda each: each.stands == Stands.WORKING)[:1]
        or active[:1]
        or model.search(shown, order="id desc", limit=1)
    )
    row = row.with_env(product.env)
    while following := next_release_request(row) if row else row:
        row = following
    return row


def question_state(row: MoveRequest) -> ReleaseState:
    if row.stands != Stands.DONE:
        return ReleaseState(Stage.WAITING)
    step = opened_release(row)
    review = records(row.env(su=True), ReleaseReview).browse(step.get("review") or [])
    stage = Stage.WAITING if row.retry_at else Stage.UNANSWERED
    if step.get("decision") == "reject":
        stage = Stage.REJECTED
    elif review and not step.get("waiting") and can_still_answer(review):
        stage = Stage.ASKING
    return ReleaseState(stage, recorded_time(row.ended_at))


# Only the short reasons, never the recorded error. Details has that.
def why_it_failed(row: MoveRequest) -> str:
    reason = recovery_failure_reason(row.sudo(), version(row), "")
    if reason == REASON_UNKNOWN:
        return ""
    return reason if reason.startswith("It failed") else f"It failed. {reason}"


def can_cancel_release(row: MoveRequest) -> bool:
    return row.stands == Stands.WAITING and waits_for_release_window(row)


def what_waits(row: MoveRequest, state: ReleaseState) -> str:
    if state.stage == Stage.FAILED:
        return why_it_failed(row)
    if row.lane == "testing" and row.stands != Stands.DONE:
        return work_line(row) if who_acts(row.next_actor) else CHECKING_ON_FRESH_DATA
    if row.lane == "testing":
        if state.stage == Stage.WAITING:
            return "Couldn't read the servers. Trying again."
        unanswered = state.stage == Stage.UNANSWERED and not opened_release(row).get("waiting")
        return "This can't be answered anymore. Release it again." if unanswered else release_step(row)
    if state.stage != Stage.WAITING:
        return ""
    return "Updates are paused." if waits_for_resume(row) else work_line(row)


def follow_release(product: Product) -> ReleaseBox | None:
    row = followed_request(product)
    if not row:
        return None
    review: ReleaseReview = row["release_review_id"].sudo()
    question = row.lane == "testing" and (row.stands == Stands.DONE or (row.work == Work.REFRESH and row.stands in ACTIVE))
    state = question_state(row) if question else release_state(review, row.sudo())
    recent = state.at and datetime.now(UTC).replace(tzinfo=None) - state.at < RESULT_KEPT
    if state.stage == Stage.ENDED or not (state.stage in UNDER_WAY or state.stage in UNSOLVED or recent):
        return None
    # The page's own line says why a hotfix or a return failed, and what the server answers.
    if state.stage == Stage.FAILED and is_recovery_request(row):
        return None
    # Nothing had started, so the version is simply ready again.
    if state.stage == Stage.CANCELLED and not row["attempt_ids"]:
        return None
    # The page names the version it finds running. A record can't say that.
    kept_old = state.stage in (Stage.FAILED, Stage.CANCELLED) and (state.kept_old or not review)
    line = tell_release(state, site_or_bot(product), what_waits(row, state))
    if not line:
        return None
    changes = str(review.changes if review and not review.temporary_hotfix else row.sudo()["saved_release_changes"] or "")
    details = row.browse() if question else row
    return ReleaseBox(state.stage, line, kept_old, bullets(without_form_words(changes)), details)


def failed_build(product: Product) -> str:
    box = follow_release(product)
    return str(box.request.build or "") if box and box.stage == Stage.FAILED else ""


class ReleasedProduct(models.Model):
    _inherit = "launchplane.product"

    site_release = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_line = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_kept = fields.Boolean(compute="_compute_release", groups="base.group_system")
    site_release_changes = fields.Text(compute="_compute_release", groups="base.group_system")
    site_release_request = fields.Integer(compute="_compute_release", groups="base.group_system")
    site_release_cancel = fields.Boolean(compute="_compute_release", groups="base.group_system")
    site_release_busy = fields.Boolean(compute="_compute_release", groups="base.group_system")

    def _compute_release(self) -> None:
        director = bool(request and signed_in_director())
        for site in self:
            box = follow_release(records(self.env, Product).browse(site.ids)) if director and site.ids else None
            site.site_release = box.stage if box else False
            site.site_release_line = box.line if box else False
            site.site_release_kept = bool(box and box.kept_old)
            site.site_release_changes = box.changes if box else False
            site.site_release_request = box.request.id if box else False
            site.site_release_cancel = bool(box and can_cancel_release(box.request))
            site.site_release_busy = bool(box and box.stage in UNDER_WAY)

    def action_release_details(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return open_form("launchplane.request", self.site_release_request, "Update")

    def action_cancel_release(self) -> None:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        row = records(self.env, MoveRequest).browse(self.site_release_request)
        if not can_cancel_release(row):
            raise UserError(self.env._("It has already started, so it wasn't cancelled."))  # pyright: ignore[reportUnknownMemberType]
        reply = cancel_request(self.env, row.ids[0], forward=True)
        answer = json.loads(reply.get_data())  # pyright: ignore[reportUnknownMemberType]
        if answer.get("stands") == Stands.CANCELLED:
            return
        # It started between the page and the server. The same cancel then stops it only if it still can.
        started = reply.status_code == HTTPStatus.ACCEPTED  # pyright: ignore[reportUnknownMemberType]
        problem = "It has already started. Launchplane will stop it if it still can." if started else str(answer["error"])
        raise UserError(problem)


class DecidedReview(models.Model):
    _inherit = "launchplane.release.review"

    def _save_decision(self, actor: int, decision: str, reason: str, *, release_now: bool = False) -> None:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        super()._save_decision(actor, decision, reason, release_now=release_now)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        readers = cast(Any, self.env.ref("base.group_system"))
        readers._bus_send("launchplane.progress", self["testing_id"].ids)
