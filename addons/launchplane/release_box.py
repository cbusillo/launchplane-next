import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.judge import Work
from launchplane.record import Stands

from .description import product_description, site_or_bot
from .home import REASON_UNKNOWN, recovery_failure_reason
from .merges import without_form_words
from .moves import cancel_request
from .people import who_acts
from .recovery import (
    ACTIVE,
    SiteActions,
    eastern,
    is_recovery_request,
    next_release_request,
    open_form,
    opened_release,
    planned,
    release_step,
    version,
    work_line,
)
from .release_actions import RecordedRelease
from .release_reviews import CHECKING_ON_FRESH_DATA, bullets
from .release_schedule import can_change_time, has_open_time, late_line, open_schedule, waits_until
from .release_start import can_still_answer
from .release_state import UNDER_WAY, ReleaseState, Stage, closed_since, recorded_time, release_state, tell_release, waits_for_resume
from .reports import Product
from .requests import MoveRequest, is_unopened_release, records, waits_for_other_backup
from .reviews import ReleaseReview
from .rollback import signed_in_director
from .store import is_planned

RESULT_KEPT = timedelta(days=1)
UNSOLVED = (Stage.FAILED, Stage.JOBS_OFF)
STEPS = [("backup", "Backup"), ("update", "Update"), ("checks", "Final checks")]


@dataclass(frozen=True)
class ReleaseBox:
    stage: Stage
    line: str
    kept_old: bool
    can_cancel: bool
    can_change_time: bool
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
    return row.stands == Stands.WAITING and (is_planned(row.sudo()) or is_unopened_release(row))


# The time counts from the press, before the acceptance is recorded.
def followed_state(review: ReleaseReview, row: MoveRequest) -> ReleaseState:
    state = release_state(review, row.sudo())
    if state.stage == Stage.GOING and (at := waits_until(row)):
        return ReleaseState(Stage.SCHEDULED, at)
    return state


def is_going(row: MoveRequest) -> bool:
    release = row.stands in ACTIVE and row.lane == "production" and row.work == Work.MOVE
    return release and followed_state(row["release_review_id"].sudo(), row).stage == Stage.GOING


def what_waits(row: MoveRequest, state: ReleaseState) -> str:
    if state.stage == Stage.FAILED:
        return why_it_failed(row)
    if state.stage == Stage.LATE:
        return late_line(row)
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
    question = row.lane == "testing" and (row.stands == Stands.DONE or (row.work == Work.CHECK and row.stands in ACTIVE))
    state = question_state(row) if question else followed_state(review, row)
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
    kept_old = state.stage == Stage.LATE or (state.stage in (Stage.FAILED, Stage.CANCELLED) and (state.kept_old or not review))
    line = tell_release(state, site_or_bot(product), what_waits(row, state))
    if not line:
        return None
    changes = str(review.changes if review and not review.temporary_hotfix else row.sudo()["saved_release_changes"] or "")
    details = row.browse() if question else row
    can_cancel = can_cancel_release(row) and has_open_time(row.sudo())
    return ReleaseBox(state.stage, line, kept_old, can_cancel, can_change_time(row), bullets(without_form_words(changes)), details)


# A release that is going keeps the next one back. One that only has a time can give way.
def keeps_next_back(box: ReleaseBox | None) -> bool:
    return bool(box and box.stage in UNDER_WAY - {Stage.SCHEDULED, Stage.LATE})


def failed_build(product: Product) -> str:
    box = follow_release(product)
    return str(box.request.build or "") if box and box.stage == Stage.FAILED else ""


# The site closes only once its backup has passed, so a closed site is what confirms the backup.
def release_steps(job: MoveRequest) -> tuple[str, str, str]:
    reading = RecordedRelease(job)
    paused = recorded_time(job.release_pause_observed_at)
    closed = reading.closed or paused
    opened = None if paused else reading.opened
    step = "checks" if opened else "update" if closed or job.release_switch_sent else "backup"
    finished = (("Backup", closed), ("Update", opened))
    times = " · ".join(f"{name} finished {eastern(at, show_seconds=True)}" for name, at in finished if at)
    return step, work_line(job) if waits_for_other_backup(job) else reading.now or work_line(job), times


# Only a site with a database closes its running version's address first. Without that, the records can't say which step it is.
def records_steps(job: MoveRequest) -> bool:
    description = product_description(job["accepted_description"] or job["product_id"].sudo()["description"])
    return bool(job.release_original and description.database and not description.single_instance)


def newest_started(product: Product) -> MoveRequest:
    moves = [("product_id", "=", product.id), ("lane", "=", "production"), ("work", "=", Work.MOVE), ("attempt_ids", "!=", False)]
    model = records(product.env, MoveRequest)
    working = model.search([*moves, ("stands", "=", Stands.WORKING)], limit=1)
    return working or model.search(fields.Domain(moves), order="id desc", limit=1)


class ReleasedProduct(models.Model):
    _inherit = "launchplane.product"

    site_release = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_line = fields.Char(compute="_compute_release")
    site_release_kept = fields.Boolean(compute="_compute_release", groups="base.group_system")
    site_release_changes = fields.Text(compute="_compute_release", groups="base.group_system")
    site_release_request = fields.Integer(compute="_compute_release")
    site_release_cancel = fields.Boolean(compute="_compute_release", groups="base.group_system")
    site_release_time = fields.Boolean(compute="_compute_release", groups="base.group_system")
    site_release_state = fields.Char(compute="_compute_release", groups="base.group_system")
    site_release_busy = fields.Boolean(compute="_compute_release")
    site_release_first = fields.Boolean(compute="_compute_release")
    site_step = fields.Selection(STEPS, compute="_compute_release", groups="base.group_system")  # pyright: ignore[reportArgumentType]
    site_step_times = fields.Char(compute="_compute_release", groups="base.group_system")
    site_step_now = fields.Char(compute="_compute_release", groups="base.group_system")
    site_step_request = fields.Integer(compute="_compute_release", groups="base.group_system")
    site_offline_since = fields.Datetime(compute="_compute_release", groups="base.group_system")

    def _compute_release(self) -> None:
        director = bool(request and signed_in_director())
        for site in self:
            box = follow_release(records(self.env, Product).browse(site.ids)) if director and site.ids else None
            site.site_release = box.stage if box else False
            site.site_release_line = box.line if box else False
            site.site_release_kept = bool(box and box.kept_old)
            site.site_release_changes = box.changes if box else False
            site.site_release_request = box.request.id if box else False
            site.site_release_cancel = bool(box and box.can_cancel)
            site.site_release_time = bool(box and box.can_change_time)
            site.site_release_state = box.request["site_state"] if box else False
            site.site_release_busy = bool(box and box.stage in UNDER_WAY)
            site.site_release_first = keeps_next_back(box)
            job = (
                newest_started(records(self.env, Product).browse(site.ids))
                if director and site.ids
                else records(self.env, MoveRequest)
            )
            steps = release_steps(job.sudo()) if planned(job) and records_steps(job) else (False, False, False)
            site.site_step, site.site_step_now, site.site_step_times = steps
            # Only administrators may read these fields back, and everyone's page computes them.
            offline = closed_since(job["release_review_id"], job.sudo()) if job else None
            site.site_offline_since = offline or False
            site.site_step_request = job.id if steps[0] or offline else False

    def action_release_details(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return open_form("launchplane.request", self._shown_release().ids[0], "Update")

    # The page names the release it shows. By the press, another one may have taken its place.
    def _shown_release(self) -> MoveRequest:
        row = records(self.env, MoveRequest).browse(self.env.context.get("release") or []).exists()  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportAttributeAccessIssue]
        if not row or row["product_id"] != self:
            raise UserError(self.env._("This changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        return row

    def action_change_time(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return open_schedule(self._shown_release())

    def action_cancel_release(self) -> None:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        row = self._shown_release()
        if not can_cancel_release(row):
            raise UserError(self.env._("This changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        reply = cancel_request(self.env, row.ids[0], forward=True, unless_started=True)
        answer = json.loads(reply.get_data())  # pyright: ignore[reportUnknownMemberType]
        if answer.get("stands") != Stands.CANCELLED:
            raise UserError(answer["error"])


class DecidedReview(models.Model):
    _inherit = "launchplane.release.review"

    def _save_decision(self, actor: int, decision: str, reason: str) -> None:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        super()._save_decision(actor, decision, reason)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        readers = cast(Any, self.env.ref("base.group_system"))
        readers._bus_send("launchplane.progress", self["testing_id"].ids)
