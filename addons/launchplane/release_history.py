from datetime import UTC, datetime
from math import ceil
from typing import Any, cast

from odoo import api, fields, models

from launchplane.guest_backup import task_began
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.record import Stands

from .description import site_or_bot
from .merges import without_form_words
from .recovery import ACTIVE, day_and_time, eastern, planned, work_line
from .release_actions import RecordedRelease
from .release_box import followed_state, records_steps, what_waits
from .release_reviews import bullets
from .release_state import Stage, minutes_and_seconds, recorded_time, tell_offline, tell_release
from .requests import EventRecord, MoveRequest


def is_release(row: MoveRequest) -> bool:
    return row.lane == "production" and row.work == Work.MOVE


def name_page(row: MoveRequest) -> str:
    if row.lane == "production" and row.work in (Work.MOVE, Work.RESTART):
        return str(row["site_title"])
    work = dict(cast(Any, row)._fields["work"].selection)[row.work]
    return f"{str(row.lane).replace('-', ' ').capitalize()} · {work}"


def is_hotfix(row: MoveRequest) -> bool:
    return bool(row["release_review_id"].sudo().temporary_hotfix)


def brings_no_new_version(row: MoveRequest) -> bool:
    return bool(row["rollback_to_id"] or row.sudo()["settings_source_id"])


# A hotfix saves why it was urgent. The list's own note says what its version changes.
def tell_changes(row: MoveRequest) -> str:
    listed = brings_no_new_version(row) or is_hotfix(row) or row.work == Work.RESTART
    changes = "" if listed else bullets(without_form_words(str(row.release_changes or "")))
    return changes or str(row["site_note"] or "")


def tell_verb(row: MoveRequest) -> str:
    if row.release_verdict != Verdict.COMMITTED or row["rollback_to_id"]:
        return "Started"
    return "Applied" if row.sudo()["settings_source_id"] else "Released"


# A hotfix, a return and a key change are started by whoever asked. Any other release goes live on an acceptance.
def tell_who(row: MoveRequest) -> str:
    review = row["release_review_id"].sudo()
    is_own_start = brings_no_new_version(row) or is_hotfix(row)
    accepted = review["decided_by_id"] if review.decision == "accept" and not is_own_start else review["decided_by_id"].browse()
    asker = row["release_asked_by_id"].sudo() or (review["asked_by_id"] if accepted else accepted) or row["asked_by_id"].sudo()
    asked = str(asker.name or row.asked_by or "")
    if not row["attempt_ids"] or not (accepted or is_own_start):
        return f"Asked for by {asked}." if asked else ""
    ended = recorded_time(row.ended_at)
    when = f" {eastern(ended, show_date=True)}" if ended and row.release_verdict == Verdict.COMMITTED else ""
    who = str(accepted.name) if accepted else asked
    also = f" {asked} asked for it." if accepted and asker and accepted != asker else ""
    return f"{tell_verb(row)} by {who}{when}.{also}" if who else ""


# Only a fresh check can say what is live now, so a past release tells what it did.
def tell_outcome(row: MoveRequest) -> str:
    if not is_release(row):
        return work_line(row)
    thing = site_or_bot(row["product_id"])
    state = followed_state(row["product_id"], row["release_review_id"].sudo(), row)
    offline = tell_offline(state, thing)
    lines = {
        Stage.LIVE: "",
        Stage.ENDED: "",
        Stage.WENT_BACK: "",
        Stage.JOBS_OFF: "Scheduled jobs didn't start.",
        Stage.REPLACED: str(row.client_progress or ""),
    }
    line = lines.get(state.stage, tell_release(state, thing, what_waits(row, state)))
    parts = [line, "" if offline in line else offline]
    if state.offline_since and row.stands in ACTIVE:
        parts.append(f"Offline since {eastern(state.offline_since)}.")
    if row.stands == Stands.FAILED and row["replaced_by_id"]:
        parts.append("Tried again in the next update.")
    return " ".join(filter(None, parts))


def tell_lines(lines: list[tuple[datetime, str]], *, days: bool) -> str:
    clocks = [eastern(at, show_date=True, show_seconds=True).removesuffix(" ET") for at, _ in lines]
    shown = clocks if days else [clock.rpartition(" at ")[2] for clock in clocks]
    return "\n".join(f"{clock}  {line}" for clock, (_, line) in zip(shown, lines, strict=True))


# A release that went back or opened twice has no single length to tell for its update.
def tell_length(job: MoveRequest, reading: RecordedRelease, step: str) -> str:
    if step == reading.step and job.stands != Stands.DONE:
        return "Stopped here" if job.stands not in ACTIVE else "Under way" if planned(job) else "Waiting"
    ended = recorded_time(job.ended_at)
    backup = [at for at, _ in reading.lines["backup"]]
    spans = {
        "backup": (backup[0], backup[-1]) if len(backup) > 1 else (None, None),
        "update": (reading.closed if reading.switches == 2 else None, reading.opened),
        "checks": (reading.opened, ended.replace(tzinfo=UTC) if ended else None),
    }
    start, end = spans[step]
    return minutes_and_seconds(ceil((end - start).total_seconds())) if start and end and start <= end else ""


def tell_steps(job: MoveRequest) -> dict[str, tuple[str, str]]:
    if not (is_release(job) and records_steps(job)):
        return {}
    reading = RecordedRelease(job)
    began = task_began(str(job.release_backup_task or ""))
    # A second backup replaces the first one's record, so its start says nothing about the first.
    backup = reading.lines["backup"]
    if began and (not backup or began <= backup[0][0]):
        backup.insert(0, (began, "Backup started"))
    if not backup:
        return {}
    names = list(reading.lines)
    days = len({day_and_time(at)[0] for lines in reading.lines.values() for at, _ in lines}) > 1
    return {
        step: (tell_length(job, reading, step), tell_lines(reading.lines[step], days=days))
        for step in names[: names.index(reading.step) + 1]
    }


class PastRelease(models.Model):
    _inherit = "launchplane.request"

    page_name = fields.Char(compute="_compute_page", groups="base.group_system")
    page_changes = fields.Text(compute="_compute_page", groups="base.group_system")
    page_who = fields.Char(compute="_compute_page", groups="base.group_system")
    page_outcome = fields.Char(compute="_compute_page", groups="base.group_system")
    backup_length = fields.Char(compute="_compute_page", groups="base.group_system")
    backup_lines = fields.Text(compute="_compute_page", groups="base.group_system")
    update_length = fields.Char(compute="_compute_page", groups="base.group_system")
    update_lines = fields.Text(compute="_compute_page", groups="base.group_system")
    checks_length = fields.Char(compute="_compute_page", groups="base.group_system")
    checks_lines = fields.Text(compute="_compute_page", groups="base.group_system")
    recorded_ids = fields.Many2many("launchplane.event", compute="_compute_page", groups="base.group_system")

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_page(self) -> None:
        for page in self:
            row = cast(MoveRequest, page)
            page.page_name = name_page(row)
            page.page_changes = tell_changes(row) if is_release(row) or row.work == Work.RESTART else False
            page.page_who = tell_who(row) if is_release(row) else False
            page.page_outcome = tell_outcome(row)
            steps = tell_steps(row.sudo())
            page.backup_length, page.backup_lines = steps.get("backup", (False, False))
            page.update_length, page.update_lines = steps.get("update", (False, False))
            page.checks_length, page.checks_lines = steps.get("checks", (False, False))
            events: EventRecord = row["attempt_ids"]["event_ids"]
            page.recorded_ids = events
