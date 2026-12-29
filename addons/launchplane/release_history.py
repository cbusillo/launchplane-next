from datetime import UTC, datetime
from math import ceil
from typing import Any, cast

from odoo import fields, models

from launchplane.guest_backup import task_began
from launchplane.judge import Work
from launchplane.record import Stands

from .description import site_or_bot
from .merges import without_form_words
from .recovery import ACTIVE, eastern, work_line
from .release_actions import RecordedRelease
from .release_box import followed_state, records_steps, what_waits
from .release_reviews import bullets
from .release_state import minutes_and_seconds, recorded_time, tell_offline, tell_release
from .requests import EventRecord, MoveRequest


def is_release(row: MoveRequest) -> bool:
    return row.lane == "production" and row.work == Work.MOVE


def name_page(row: MoveRequest) -> str:
    if row.lane == "production" and row.work in (Work.MOVE, Work.RESTART):
        return str(row["site_title"])
    work = dict(cast(Any, row)._fields["work"].selection)[row.work]
    return f"{str(row.lane).replace('-', ' ').capitalize()} · {work}"


def brings_no_new_version(row: MoveRequest) -> bool:
    return bool(row["rollback_to_id"] or row.sudo()["settings_source_id"])


def tell_changes(row: MoveRequest) -> str:
    changes = without_form_words(str(row.sudo()["saved_release_changes"] or row["release_review_id"].sudo().changes or ""))
    return str(row["site_note"] or "") if brings_no_new_version(row) or not changes else bullets(changes)


# An urgent fix, a return and a key change are started by whoever asked. Any other release goes live on an acceptance.
def tell_who(row: MoveRequest) -> str:
    review = row["release_review_id"].sudo()
    asked = str(row["release_asked_by_id"].sudo().name or row.asked_by or "")
    accepted = review.decision == "accept" and not (review.temporary_hotfix or brings_no_new_version(row))
    decided = str(review["decided_by_id"].name or "") if accepted else ""
    verb = "Released" if row.stands == Stands.DONE else "Started"
    if not decided or decided == asked:
        return f"{verb} by {asked}." if asked else ""
    return f"{verb} by {decided}, asked for by {asked}." if asked else f"{verb} by {decided}."


def tell_outcome(row: MoveRequest) -> str:
    if not is_release(row):
        return work_line(row)
    thing = site_or_bot(row["product_id"])
    state = followed_state(row["product_id"], row["release_review_id"].sudo(), row)
    line, offline = tell_release(state, thing, what_waits(row, state)), tell_offline(state, thing)
    return line if offline in line else f"{line} {offline}".strip()


def tell_line(at: datetime, line: str) -> str:
    clock = eastern(at, show_seconds=True).rpartition(" at ")[2].removesuffix(" ET")
    return f"{clock}  {line}"


# A release that went back or opened twice has no single length to tell.
def tell_length(job: MoveRequest, reading: RecordedRelease, step: str, began: datetime | None) -> str:
    if step == reading.step and job.stands != Stands.DONE:
        return "Under way" if job.stands in ACTIVE else "Stopped here"
    closed = reading.closed if reading.switches == (2 if reading.opened else 1) else None
    ended = recorded_time(job.ended_at)
    spans = {
        "backup": (began, closed),
        "update": (closed, reading.opened),
        "checks": (reading.opened, ended.replace(tzinfo=UTC) if ended else None),
    }
    start, end = spans[step]
    return minutes_and_seconds(ceil((end - start).total_seconds())) if start and end and start <= end else ""


def tell_steps(job: MoveRequest) -> dict[str, tuple[str, str]]:
    if not (is_release(job) and job["attempt_ids"] and records_steps(job)):
        return {}
    reading = RecordedRelease(job)
    began = task_began(str(job.release_backup_task or ""))
    # A second backup replaces the first one's record, so its start says nothing about the first.
    backup = reading.lines["backup"]
    if began and (not backup or began <= backup[0][0]):
        backup.insert(0, (began, "Backup started"))
    names = list(reading.lines)
    return {
        step: (tell_length(job, reading, step, began), "\n".join(tell_line(at, line) for at, line in reading.lines[step]))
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

    def _compute_page(self) -> None:
        for page in self:
            row = cast(MoveRequest, page)
            page.page_name = name_page(row)
            page.page_changes = tell_changes(row) if is_release(row) else False
            page.page_who = tell_who(row) if is_release(row) else False
            page.page_outcome = tell_outcome(row)
            steps = tell_steps(row.sudo())
            page.backup_length, page.backup_lines = steps.get("backup", (False, False))
            page.update_length, page.update_lines = steps.get("update", (False, False))
            page.checks_length, page.checks_lines = steps.get("checks", (False, False))
            events: EventRecord = row["attempt_ids"]["event_ids"]
            page.recorded_ids = events
