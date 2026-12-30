from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from launchplane.instance import Verdict
from launchplane.record import Stands
from launchplane.steps import Outcome
from launchplane.telling import PREVIOUS_KEEPS_FAILING

from .backup_work import failed_to_reopen, never_switched
from .people import who_acts
from .recovery import eastern
from .requests import MoveRequest, is_unopened_release, waits_for_other_backup, was_set_aside
from .reviews import ReleaseReview
from .store import waits_for_release_window


class Stage(StrEnum):
    ASKING = "asking"
    SCHEDULED = "scheduled"
    QUEUED = "queued"
    LATE = "late"
    WAITING = "waiting"
    GOING = "going"
    LIVE = "live"
    WENT_BACK = "went_back"
    JOBS_OFF = "jobs_off"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    UNANSWERED = "unanswered"
    UNDONE = "undone"
    REPLACED = "replaced"
    ENDED = "ended"


UNDER_WAY = frozenset({Stage.ASKING, Stage.SCHEDULED, Stage.QUEUED, Stage.LATE, Stage.WAITING, Stage.GOING})


@dataclass(frozen=True)
class ReleaseState:
    stage: Stage
    at: datetime | None = None
    offline_since: datetime | None = None
    kept_old: bool = False
    going_back: bool = False
    offline_seconds: int = 0


def recorded_time(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None


def replaces_a_version(review: ReleaseReview) -> bool:
    return bool(review["baseline_id"] or review.sudo()["adoption"])


# The old site of a move to this system reopens without clearing the recorded pause.
def closed_since(review: ReleaseReview, move: MoveRequest) -> datetime | None:
    ended = move.stands not in (Stands.WAITING, Stands.WORKING)
    return None if ended and review.sudo()["adoption"] else recorded_time(move.release_pause_observed_at)


def kept_the_old_version(review: ReleaseReview, move: MoveRequest) -> bool:
    returned = never_switched(move) or move.release_rollback_verified
    replaces = move["rollback_of_id"] or replaces_a_version(review)
    return bool(returned and replaces and not move.release_pause_observed_at and not failed_to_reopen(move))


def is_serving_release(move: MoveRequest) -> bool:
    later = [("product_id", "=", move["product_id"].id), ("lane", "=", "production"), ("id", ">", move.ids[0])]
    changed = ["|", ("release_verdict", "=", Verdict.COMMITTED), ("stands", "=", Stands.WORKING)]
    return not move.search_count([*later, *changed], limit=1)


def is_scheduled(move: MoveRequest) -> bool:
    at = recorded_time(move.retry_at)
    return bool(at and waits_for_release_window(move) and at > datetime.now(UTC).replace(tzinfo=None))


def waits_for_resume(move: MoveRequest) -> bool:
    held = move["product_id"].sudo()["releases_held"] and not move.sudo()["hotfix_hold_revision"]
    return bool(held and move.stands == Stands.WAITING)


def is_held_up(move: MoveRequest) -> bool:
    held = waits_for_resume(move)
    stopping = move.cancel_asked_at and not move.cancel_refused
    off = move.error == PREVIOUS_KEEPS_FAILING
    return bool(held or stopping or off or move.needs_operator or move.overdue or who_acts(move.next_actor))


def under_way_stage(move: MoveRequest) -> Stage:
    if was_set_aside(move):
        return Stage.LATE
    if is_held_up(move) or waits_for_other_backup(move):
        return Stage.WAITING
    if is_scheduled(move):
        return Stage.SCHEDULED
    if move["blocked_by_id"] or waits_for_release_window(move):
        return Stage.QUEUED
    if is_unopened_release(move) and move.waiting_for:
        return Stage.WAITING
    return Stage.GOING if move.lane == "production" else Stage.QUEUED


def ended_stage(review: ReleaseReview, move: MoveRequest) -> Stage:
    answer: dict[str, Any] = move.sudo()["saved_answer"] or {}
    if move.stands == Stands.REPLACED:
        return Stage.REPLACED
    if move.stands != Stands.DONE:
        jobs_off = answer.get("outcome") == Outcome.BACKGROUND_SERVICE_FAILED
        return Stage.JOBS_OFF if jobs_off else Stage.CANCELLED if move.stands == Stands.CANCELLED else Stage.FAILED
    if not move["rollback_to_id"] and review and review._superseded():  # pyright: ignore[reportPrivateUsage]
        return Stage.UNDONE
    if move["rollback_to_id"]:
        return Stage.WENT_BACK
    return Stage.LIVE if is_serving_release(move) else Stage.ENDED


def release_state(review: ReleaseReview, move: MoveRequest) -> ReleaseState:
    under_way = move.stands in (Stands.WAITING, Stands.WORKING)
    stage = under_way_stage(move) if under_way else ended_stage(review, move)
    return ReleaseState(
        stage,
        recorded_time(move.retry_at if stage == Stage.SCHEDULED else move.ended_at),
        closed_since(review, move),
        kept_the_old_version(review, move),
        bool(move["rollback_to_id"]),
        move.release_pause_seconds,
    )


def minutes_and_seconds(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def tell_offline(state: ReleaseState, thing: str) -> str:
    reopened = state.offline_seconds and not state.offline_since
    return f"The {thing} was offline for {minutes_and_seconds(state.offline_seconds)}." if reopened else ""


def tell_release(state: ReleaseState, thing: str, waiting: str) -> str:
    since = eastern(state.at) if state.at else ""
    offline = tell_offline(state, thing)
    line = {
        Stage.ASKING: waiting,
        Stage.REJECTED: waiting,
        Stage.UNANSWERED: waiting,
        Stage.SCHEDULED: f"Goes live {eastern(state.at, show_date=True)}." if state.at else "",
        Stage.QUEUED: "Waiting its turn.",
        Stage.LATE: waiting,
        Stage.WAITING: waiting,
        Stage.GOING: "Going back now." if state.going_back else "Going live now.",
        Stage.LIVE: f"Live since {since}. {offline}",
        Stage.WENT_BACK: f"Went back {since}. {offline}",
        Stage.JOBS_OFF: f"{'Went back' if state.going_back else 'Live'}, but scheduled jobs are off. {offline}",
        Stage.FAILED: f"{waiting or 'It failed.'} {offline}",
        Stage.CANCELLED: f"Cancelled. {offline}",
        Stage.UNDONE: "We went back to an earlier version.",
    }.get(state.stage, "")
    return " ".join(line.split())
