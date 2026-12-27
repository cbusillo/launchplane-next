from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from launchplane.instance import Verdict
from launchplane.record import Stands
from launchplane.steps import Outcome

from .backup_work import failed_to_reopen, never_switched
from .people import who_acts
from .requests import MoveRequest, is_unopened_release
from .reviews import ReleaseReview
from .store import waits_for_release_window


class Stage(StrEnum):
    ASKING = "asking"
    SCHEDULED = "scheduled"
    QUEUED = "queued"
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


UNDER_WAY = frozenset({Stage.ASKING, Stage.SCHEDULED, Stage.QUEUED, Stage.WAITING, Stage.GOING})


@dataclass(frozen=True)
class ReleaseState:
    stage: Stage
    at: datetime | None = None
    offline_since: datetime | None = None
    kept_old: bool = False
    going_back: bool = False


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
    return bool(held or stopping or move.needs_operator or move.overdue or who_acts(move.next_actor))


def under_way_stage(move: MoveRequest) -> Stage:
    if is_held_up(move):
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
    )


@dataclass(frozen=True)
class Telling:
    clock: Callable[[datetime], str]
    calendar: Callable[[datetime], str]
    thing: str
    waiting: str
    old: str
    scheduled: str = ""


def tell_release(state: ReleaseState, telling: Telling) -> str:
    back, waiting = state.going_back, telling.waiting
    since = telling.clock(state.at) if state.at else ""
    offline = f"The {telling.thing} has been offline since {telling.clock(state.offline_since)}." if state.offline_since else ""
    kept = f"{telling.old} is still running." if state.kept_old else ""
    line = {
        Stage.ASKING: waiting,
        Stage.SCHEDULED: f"{telling.scheduled} Goes live {telling.calendar(state.at)}." if state.at else "",
        Stage.QUEUED: "Waiting its turn.",
        Stage.WAITING: f"{waiting} {offline}",
        Stage.GOING: f"{'Going back now' if back else 'Going live now'}. {offline}",
        Stage.LIVE: f"Live since {since}.",
        Stage.WENT_BACK: f"Went back {since}.",
        Stage.JOBS_OFF: f"{'Went back' if back else 'Live'}, but scheduled jobs are off. {waiting}",
        Stage.FAILED: f"It failed. {kept or f'{waiting} {offline}'}",
        Stage.CANCELLED: f"Cancelled. {kept or offline}",
        Stage.REJECTED: waiting,
        Stage.UNANSWERED: waiting,
        Stage.UNDONE: "We went back to an earlier version.",
        Stage.REPLACED: "Replaced by a newer one.",
    }.get(state.stage, "")
    return " ".join(line.split())
