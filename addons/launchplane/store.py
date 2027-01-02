import logging
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any, Literal, cast

from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import connection_info_for  # pyright: ignore[reportUnknownVariableType]
from psycopg2 import OperationalError  # pyright: ignore[reportMissingModuleSource]
from psycopg2.extensions import make_dsn  # pyright: ignore[reportMissingModuleSource]

# noinspection PyUnresolvedReferences
from pydantic import ValidationError as InvalidRequest

import launchplane.git_host as git_host
from launchplane.act import DATA_UPDATE_EXIT, NeedsOperator, Proxy, ReleaseRecoveryWaiting, ReleaseWriteCheck, Stopped
from launchplane.adoption import Adoption
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost, position_at_switch
from launchplane.control_release import CONTROL_ACTOR, is_own_production
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import inventory_time_left
from launchplane.git_host import GitHostError, NotABuild
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    INITIAL_BOT_SETTINGS,
    InstanceState,
    LaneBuild,
    LaneReading,
    OldSite,
    Reading,
    RunningInstance,
    Unread,
    Verdict,
    new_generation,
    web_address_of,
)
from launchplane.judge import Work
from launchplane.product import MissingProductRegistration, Product, ProductError
from launchplane.public_check import lane_public_host, public_preview_host
from launchplane.record import (
    ENDED,
    GIVEN_UP,
    MINUTES_AN_ENDED_REQUEST_IS_SHOWN,
    RELEASE_HELD,
    RELEASE_HOLD_CHANGED,
    Asked,
    Gate,
    Held,
    Interrupted,
    Kept,
    RecordError,
    Refused,
    Reply,
    Request,
    Stands,
    Taken,
    key_digest,
    key_reused,
    lane_turn,
    said,
)
from launchplane.secret_boundary import JsonValue
from launchplane.sizing import SIZE_SETTING, Size
from launchplane.steps import Command, Initialize, Outcome, PutBack, Sent, Stop
from launchplane.telling import PREVIOUS_RESTART_EXHAUSTED, UPDATE_DATA_LINE, named
from launchplane.updating import MODULE_UPDATE_SUFFIX, NOT_FINISHED
from launchplane.worker import SECONDS_BEFORE_TAKING_UP_AGAIN
from launchplane.workflow import Publisher

from .backup_work import committed_release, failed_to_reopen, production_backup_host, release_can_retry
from .backups import (
    AcceptedRelease,
    AdoptionInvitation,
    Backup,
    FirstProductionInvitation,
    InvitationBackup,
    ReleaseAddresses,
    ReleaseInvitation,
    RollbackProof,
    TakeoverInvitation,
    VerifiedBackup,
    WebsiteInvitation,
    receipt,
    recorded_snapshot,
    verified_backups,
)
from .description import product_description
from .hosts import assigned_host
from .people import can_work_on, is_director, is_seat
from .provenance import resolve, testing_description
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, has_client_release, product_named, release_hold_revision
from .reports import Product as ProductRecord
from .requests import (
    LANE_WORK,
    LATE_LIMIT,
    PREVIEW,
    UNOPENED_RELEASE,
    AttemptRecord,
    EventRecord,
    LaneRegistration,
    MoveRequest,
    RequestKey,
    applied_settings_request,
    applied_to_lane,
    as_request,
    crashes_in_a_row,
    is_disposable_copy_operation,
    is_routine_lane,
    is_unopened_release,
    keeps_crashing,
    last_settings_request,
    readable_links,
    records,
    release_bound,
    wait_fingerprint,
    waits_for_other_backup,
    with_history,
)
from .reviews import (
    RELEASE_REJECTED,
    ReleaseReview,
    current_review,
    has_standing_acceptance,
    review_lock,
    uses_standing_acceptance,
)
from .status import lane_owners

NO_EARLIER_ACCEPTANCE = "There is no earlier verified release accepted by the current Client."
KEEPS_HOTFIX = "No earlier release accepted by this Client is left to go back to, so the live site keeps this hotfix."


class NoEarlierAcceptance(Refused):
    pass


def lock_request_key(env: api.Environment, digest: str) -> None:
    env.cr.execute("SELECT pg_advisory_xact_lock(1, hashtext(%s))", [digest])  # pyright: ignore[reportUnknownMemberType]


def lock_requests(rows: models.BaseModel) -> None:
    rows.env.cr.execute("SELECT id FROM launchplane_request WHERE id = ANY(%s) ORDER BY id FOR UPDATE", [rows.ids])  # pyright: ignore[reportUnknownMemberType]
    rows.invalidate_recordset()


def lock_lane(env: api.Environment, product: str, lane: str) -> None:
    env.cr.execute("SELECT pg_advisory_xact_lock(2, hashtext(%s))", [f"{product}/{lane}"])  # pyright: ignore[reportUnknownMemberType]


def writer_hosts(product: ProductRecord, *, replacing: str | None = None) -> set[int | Literal[False]]:
    lanes = records(product.env, LaneRegistration).search([("product_id", "=", product.id)])
    return {lane["host_id"].id or False for lane in lanes if lane.name != replacing} | {product["host_id"].id or False}


def try_lane_turn(env: api.Environment, product: str, lane: str) -> bool:
    env.cr.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"{product}/{lane}"])  # pyright: ignore[reportUnknownMemberType]
    result = env.cr.fetchone()  # pyright: ignore[reportUnknownMemberType]
    return bool(result and result[0])


def actor_label(env: api.Environment, user_id: int) -> str | None:
    user = env["res.users"].browse(user_id)
    if is_seat(env(user=user, su=False)):
        return "Seat"
    return str(user["login"] or "") or None


def set_testing_hold(env: api.Environment, product: ProductRecord, keep: bool) -> datetime | None:
    product.check_access("read")
    lock_lane(env, str(product["name"]), "testing")
    lanes = records(env, LaneRegistration)
    if not keep:
        lanes = lanes.sudo()
        # It may be about this hold. The next look at main saves a new one if something else is in the way.
        product.sudo()["testing_refused"] = False
    # noinspection PyProtectedMember
    return lanes._set_testing_hold(product["id"], keep)  # pyright: ignore[reportPrivateUsage]


def lock_testing_admission(env: api.Environment, product: ProductRecord) -> None:
    review_lock(product)
    lock_lane(env, str(product.name), "testing")


def refuse_routine_move(env: api.Environment, product: ProductRecord) -> None:
    if waiting := routine_move_wait(env, product):
        reason, actor = waiting
        raise Refused(f"{reason} Next actor: {actor}.")


CLEAR_RELEASE_WINDOW = {"error": False, "waiting_for": False, "waiting_since": False, "wait_error_digest": False}


def waits_for_release_window(row: MoveRequest) -> bool:
    return row.lane == "production" and row.waiting_for == "Release window" and not row.release_switch_sent


# At most it took a backup that nothing uses. Every line but a look is something the release made or moved.
def has_changed_nothing(row: MoveRequest) -> bool:
    did = row.sudo()["attempt_ids"]["event_ids"]
    return not row.release_switch_sent and all(str(event["saved_did"]).startswith(("check ", "read ")) for event in did)


# Only a release that has done no work of its own. One that has begun finishes, however late it is.
def is_late(row: MoveRequest, now: datetime) -> bool:
    if row.lane != "production" or not row.release_at or now - row.release_at <= LATE_LIMIT:
        return False
    if row.stands == Stands.WAITING:
        return has_changed_nothing(row)
    if row.stands != Stands.WORKING or row.cancel_asked_at:
        return False
    between_tries = row.sudo()["attempt_ids"][-1:]["saved_ended"] in ("unfinished", "interrupted")
    # Its own backup is its own work, unless someone else's is what it waits for.
    begun = row.release_backup_task and not waits_for_other_backup(row)
    return between_tries and not begun and has_changed_nothing(row)


# Accepted but not started, so nothing on the site has changed for it. A hotfix and going back start right away.
def is_planned(row: MoveRequest) -> bool:
    review = row["release_review_id"]
    if not review or row.lane != "production" or row.stands != Stands.WAITING:
        return False
    if row["attempt_ids"] or row.release_switch_sent:
        return False
    return not (review.temporary_hotfix or row["rollback_of_id"] or row["settings_source_id"])


# What the person agreed to replace has to be there still, or two releases could follow one yes.
def agreed_replacement(pending: MoveRequest, number: int | None) -> MoveRequest:
    planned = (pending & pending.browse(number or ())).filtered(is_planned)
    if number and not planned:
        raise Refused("The waiting release changed. Look at it and try again.")
    return planned


def put_on_testing_since(review: ReleaseReview) -> MoveRequest:
    return records(review.env, MoveRequest).search(
        [
            ("product_id", "=", review["product_id"].id),
            ("lane", "=", "testing"),
            ("id", "!=", review["testing_id"].id),
            ("work", "in", [Work.MOVE, Work.REFRESH]),
            ("stands", "=", Stands.DONE),
            ("release_verdict", "=", Verdict.COMMITTED),
            ("ended_at", ">", review["invited_at"]),
        ],
        order="ended_at desc, id desc",
        limit=1,
    )


# A refresh names the version it kept only in its answer.
def has_testing_left(review: ReleaseReview) -> bool:
    later = put_on_testing_since(review)
    answer: dict[str, object] = later["saved_answer"] or {}
    return bool(later) and (later.build or answer.get("build")) != review.build


# The same version with the same settings is still what the Client was asked about.
def was_review_testing_replaced(review: ReleaseReview) -> bool:
    if not (later := put_on_testing_since(review)):
        return False
    serving = testing_description(RequestStore.description(review["product_id"]), later)
    same_settings = isinstance(serving, Product) and serving.matches_revision(review.testing_settings or None, "testing")
    return has_testing_left(review) or not same_settings


def protects_release(row: MoveRequest) -> bool:
    if (
        row.lane == "testing"
        and row.work == Work.MOVE
        and row.stands == Stands.WAITING
        and row["product_id"].production_use == PRELAUNCH
    ):
        return False
    return release_bound(row)


def routine_move_wait(env: api.Environment, product: ProductRecord, *, current: MoveRequest | None = None) -> tuple[str, str] | None:
    requests = records(env, MoveRequest)
    active = requests.search(
        fields.Domain(
            [("product_id", "=", product.id), ("lane", "in", ["testing", "production"]), ("stands", "in", ["waiting", "working"])]
        )
        & LANE_WORK
    )
    if current is not None:
        active -= current
    lock_requests(active)
    blocker = active.filtered(
        lambda row: row.stands in ("waiting", "working") and protects_release(row) and not waits_for_release_window(row)
    )[:1]
    if blocker:
        actor = "Lane worker" if blocker.stands == Stands.WORKING else "Release requester"
        return "Release work is waiting or working.", str(blocker.waiting_for or actor)
    review = current_review(records(env, ReleaseReview), product, product["client_id"])
    if (
        review
        and not uses_standing_acceptance(review)
        and not review.decision
        and not review.temporary_hotfix
        and not was_review_testing_replaced(review)
    ):
        from .release_reviews import review_wait, telling_wait

        waiting = review_wait(review, env, include_lane_work=False)
        if waiting is None:
            untold = telling_wait(review)
            return (str(untold["error"]), str(untold["next_actor"])) if untold else ("A release review awaits a decision.", "Client")
        if waiting["error"] == RELEASE_HELD:
            return RELEASE_HELD, "Control administrator"
    if is_testing_held(env, product.ids[0]):
        return "Staff testing is held. Clear the hold to continue this move.", "Tester"
    return None


def is_testing_held(env: api.Environment, product: int) -> bool:
    return bool(
        records(env, LaneRegistration).search_count(
            [("product_id", "=", product), ("name", "=", "testing"), ("hold_since", "!=", False)], limit=1
        )
    )


def check_retirement(product: ProductRecord, current: MoveRequest | None = None) -> None:
    env = product.env
    review_lock(product)
    lock_lane(env, str(product.name), "production")
    if product.name == CONTROL_PRODUCT or product.production_use != PRELAUNCH or has_client_release(product):
        raise Refused("Only a Prelaunch production lane can be retired.")
    requests = records(env, MoveRequest)
    production = lane_request_domain(product.ids[0], "production")
    pending = requests.search(fields.Domain([*production, ("stands", "in", [Stands.WAITING, Stands.WORKING])]) & LANE_WORK)
    if pending != (current or requests.browse()):
        raise Refused("Finish production work before retirement.")
    lane = records(env, LaneRegistration).search([("product_id", "=", product.id), ("name", "=", "production")])
    if lane.hold_since:
        raise Refused("Confirm the attached production lane is free of holds.")


def replace_waiting(active: MoveRequest, work: Work, *, agent: bool, actor: int | None = None) -> MoveRequest:
    if (
        agent
        and work == Work.REFRESH
        and active.filtered(lambda row: row.work == Work.REFRESH and row.stands == Stands.WORKING and row["asked_by_id"].id != actor)
    ):
        raise Refused("Another operator has a testing refresh in progress. Nothing was changed.")
    waiting = active.filtered(
        lambda row: row.stands == "waiting" and (row.work == work or not (works_on_a_copy(work) or works_on_a_copy(str(row.work))))
    )
    if agent and waiting.filtered(protects_release):
        raise Refused("Release work is waiting. The release requester acts next. Nothing was changed.")
    if agent and waiting.filtered(
        lambda row: (
            row["asked_by_id"].id != actor
            and (is_disposable_copy_operation(work, str(row.lane)) or is_disposable_copy_operation(str(row.work), str(row.lane)))
        )
    ):
        raise Refused("Another operator has a request waiting on this lane. Nothing was changed.")
    waiting.record_end(Stands.REPLACED)
    waiting.flush_recordset(["stands"])
    return waiting


def another_production_request_goes_first(row: MoveRequest) -> bool:
    if row.lane != "production" or row.stands != Stands.WAITING:
        return False
    active = row.search(active_lane_request_domain(str(row.product), "production"), order="id")
    return bool(active and next_on_lane(active).ids != row.ids)


def next_on_lane(lane: MoveRequest) -> MoveRequest:
    working = next((row for row in lane if row.stands == Stands.WORKING), None)
    if working:
        return working
    recovery = lane.filtered(lambda row: row["hotfix_hold_revision"] or row["rollback_of_id"])[:1]
    if recovery:
        return recovery
    move = next((row for row in lane if not works_on_a_copy(str(row.work))), None)
    awaited = next((row for row in lane if row.work == Work.CHECK and release_bound(row)), None)
    if awaited and (move is None or move.agent_move):
        return awaited
    refresh = next((row for row in lane if row.work == Work.REFRESH), None)
    if move is None:
        return refresh or lane[0]
    if move.agent_move and refresh and not (protects_release(move) and refresh.agent_move):
        return refresh
    return move


_logger = logging.getLogger(__name__)
EVENT_ACTOR = "Git host"
Published = git_host.Publication | git_host.Update
ROOM_WAIT = "Waiting for room on the server."
CRASH_PAUSE = timedelta(minutes=1)
MOST_CRASH_DOUBLINGS = 4


class EventUnchanged(Exception):
    pass


class PreviewPaused(EventUnchanged):
    def __init__(self, newer_build: bool) -> None:
        self.newer_build = newer_build


class PreviewMoveNeedsWake(Refused):
    def __init__(self, product_id: int) -> None:
        self.product_id = product_id
        super().__init__("The preview is waking. Retry this move when it opens.")


def check_preview(env: api.Environment, product: ProductRecord, asked: Asked, description: Product, *, event: bool) -> None:
    from .preview_idle import is_paused_preview

    if description.single_instance and asked.work == Work.MOVE and asked.lane not in ("testing", "production"):
        raise Refused("A bot has a testing lane and a production lane only.")
    if not event and asked.work == Work.MOVE and is_paused_preview(env, product.ids[0], asked.lane):
        raise PreviewMoveNeedsWake(product.ids[0])


@dataclass(frozen=True)
class EventAdmission:
    publication: Published | None
    read_lane: Callable[[], LaneReading]


def event_lane_allowed(asked: Asked) -> bool:
    preview = bool(PREVIEW.fullmatch(asked.lane))
    return (
        is_routine_lane(asked.lane)
        and len(asked.lane) <= 31
        and (asked.work == Work.MOVE or (preview and asked.work == Work.RETIRE))
        and all(
            value is None
            for value in (
                asked.delete_data_set,
                asked.override_reason,
                asked.release_changes,
                asked.release_source,
                asked.release_asked_by_id,
                asked.legacy_import,
            )
        )
        and asked.build is None
        and (asked.run is not None and asked.run > 0 if asked.work == Work.MOVE else asked.run is None)
    )


# A copy restored beside Testing, with its own place in line.
def works_on_a_copy(work: Work | str) -> bool:
    return work in (Work.REFRESH, Work.CHECK)


# Work that gives way to a newer version. A check does too, whoever asked, unless a release waits for it.
def automatic_request(row: MoveRequest) -> bool:
    by_itself = not row["asked_by_id"] and row.asked_by == EVENT_ACTOR
    return (by_itself or row.work == Work.CHECK) and not release_bound(row)


def require_idle_testing(active: MoveRequest, asked: Asked) -> None:
    if not asked.release_changes:
        return
    if busy := active.filtered(lambda row: row.work != Work.CHECK):
        raise Refused(f"Testing is busy. Request the release once request {busy.ids[0]} has finished.")


def lock_admission(env: api.Environment, product: ProductRecord, asked: Asked, *, protect_testing: bool) -> None:
    if asked.lane == "production" and asked.work == Work.RETIRE:
        if asked.delete_data_set is not None:
            raise Refused("Production retirement always keeps the data.")
        check_retirement(product)
        return
    if protect_testing:
        lock_testing_admission(env, product)
    if not protect_testing or asked.lane != "testing":
        lock_lane(env, asked.product, asked.lane)


def check_publisher(asked: Asked, description: Product, source: Publisher | None) -> None:
    if asked.work is Work.MOVE:
        build_request = description.named_build(asked.product, asked.build, asked.run)
        if isinstance(build_request, Stop):
            raise NotABuild(build_request.reason)
        if isinstance(build_request, tuple) and build_request[0] != source:
            raise Refused("The publisher changed during verification. Retry the move.")


def lane_request_domain(product_id: int, lane: str) -> fields.Domain:
    return fields.Domain([("product_id", "=", product_id), ("lane", "=", lane)])


def last_lane_request(env: api.Environment, product: int, lane: str) -> MoveRequest:
    return records(env(su=True), MoveRequest).search(lane_request_domain(product, lane), order="id desc", limit=1)


# Sleeping and waking in between change nothing. A preview that was removed starts afresh.
def last_start(env: api.Environment, product: int, lane: str) -> MoveRequest:
    removed = fields.Domain([("work", "=", Work.RETIRE), ("stands", "=", Stands.DONE)])
    domain = lane_request_domain(product, lane) & (fields.Domain("work", "=", Work.MOVE) | removed)
    last = records(env(su=True), MoveRequest).search(domain, order="id desc", limit=1)
    return last if last.work == Work.MOVE else last.browse()


def starts_build(request: MoveRequest, publication: Published) -> bool:
    return request.work == Work.MOVE and (request.run, request.build) == (str(publication.run), publication.build)


# A source event repeats a start that failed or that someone cancelled only once a person asks again.
def gave_up_on(start: MoveRequest, publication: Published) -> bool:
    return start.stands in (Stands.FAILED, Stands.CANCELLED) and starts_build(start, publication)


def last_testing_move(env: api.Environment, product: int, build: str) -> MoveRequest:
    domain = lane_request_domain(product, "testing") & fields.Domain(
        [("work", "=", Work.MOVE), ("build", "=", build), ("saved_release_changes", "=", False)]
    )
    return records(env, MoveRequest).search(domain, order="id desc", limit=1)


def testing_switch(product: ProductRecord) -> MoveRequest:
    requests = records(product.env, MoveRequest)
    switched = fields.Domain([("work", "=", Work.MOVE), ("release_verdict", "=", Verdict.COMMITTED)])
    switched |= fields.Domain([("work", "=", Work.RETIRE), ("stands", "=", Stands.DONE)])
    last = requests.search(
        lane_request_domain(product.ids[0], "testing") & switched, order="ended_at desc nulls last, id desc", limit=1
    )
    return last if last.work == Work.MOVE else requests


# Only a product that cleans its copies and has an earlier release has live data to check a version on.
def version_to_check(product: ProductRecord, description: Product) -> tuple[str, datetime] | None:
    from .release_reviews import last_switch

    tested = testing_switch(product)
    released = tested.browse(last_switch(product) or ())
    unreleased = tested.build != released.build or product.production_use == FIRST_LIVE_RELEASE
    if not description.cleans_copies or not tested or released.work != Work.MOVE or not unreleased:
        return None
    switches = [row.ended_at for row in (tested, released) if isinstance(row.ended_at, datetime)]
    return (str(tested.build), max(switches)) if switches else None


def readable_request(row: MoveRequest) -> Request | None:
    try:
        return as_request(row)
    except InvalidRequest as error:
        _logger.error(
            "Request %s could not be read, so it was passed over: %s", row.id, error.errors(include_input=False, include_url=False)
        )
        return None


def last_began(row: MoveRequest) -> datetime:
    # noinspection PyUnnecessaryCast
    return cast(datetime, row["attempt_ids"][-1:]["create_date"])


def pause_after_crashes(row: MoveRequest) -> timedelta:
    return CRASH_PAUSE * 2 ** min(crashes_in_a_row(row) - 2, MOST_CRASH_DOUBLINGS)


def began(row: MoveRequest) -> datetime:
    at = row["attempt_ids"][:1]["create_date"] or row["create_date"]
    return at if isinstance(at, datetime) else datetime.now(UTC).replace(tzinfo=None)


# A version is checked once, and again when Testing or production has switched since. Age never makes a check due.
def build_due_for_check(product: ProductRecord, description: Product) -> str | None:
    wanted = version_to_check(product, description)
    active = records(product.env, MoveRequest).search(active_lane_request_domain(str(product.name), "testing"))
    if wanted is None or active.filtered(lambda row: row.work != Work.REFRESH or row.stands != Stands.WAITING):
        return None
    build, since = wanted
    tried = checks_of(product, build).filtered(
        lambda row: row.stands in (Stands.DONE, Stands.FAILED) or (row.stands == Stands.CANCELLED and row["cancel_asked_by_id"])
    )
    return None if any(row.ended_at and row.ended_at >= since and began(row) >= since for row in tried) else build


ENDED_WITHOUT_AN_ANSWER = (Stands.FAILED, Stands.CANCELLED, Stands.REPLACED)


def checks_of(product: ProductRecord, build: str) -> MoveRequest:
    checks = fields.Domain([("work", "=", Work.CHECK), ("build", "=", build)])
    return records(product.env, MoveRequest).search(lane_request_domain(product.ids[0], "testing") & checks, order="id desc")


# A backup from before production last switched holds data another version ran on.
def live_since(product: ProductRecord) -> datetime | None:
    from .release_reviews import last_switch

    switched = records(product.env, MoveRequest).browse(last_switch(product) or ()).ended_at
    return switched.replace(tzinfo=UTC) if isinstance(switched, datetime) else None


# What counts as proof: this version passed, with Testing's present settings, on a backup of production as it runs now.
def passed_check(
    product: ProductRecord, build: str, testing: Product, production: RunningInstance
) -> tuple[MoveRequest, Snapshot] | None:
    since = live_since(product)
    found: list[tuple[MoveRequest, Snapshot]] = []
    passed = checks_of(product, build).filtered(lambda row: row["passed_backup_id"] and row.stands not in ENDED_WITHOUT_AN_ANSWER)
    for row in passed.filtered(lambda row: not row["passed_backup_id"].replica_problem):
        snapshot = recorded_snapshot(row["passed_backup_id"])
        if (
            snapshot
            and snapshot.facts.registration == product.id
            and snapshot.is_from_production(production)
            and (since is None or snapshot.created >= since)
            and testing.matches_revision(row.passed_settings or None, "testing")
        ):
            found.append((row, snapshot))
    return max(found, key=lambda each: each[1].created, default=None)


def preview_update_failed(env: api.Environment, product: int, change: int, build: str) -> bool:
    events = records(env, EventRecord).sudo()
    outcome = fields.Domain("saved_error", "=", False) | fields.Domain("saved_error", "=like", f"{DATA_UPDATE_EXIT}%")
    update = events.search(
        fields.Domain(
            [
                ("attempt_id.request_id.product_id", "=", product),
                ("attempt_id.request_id.lane", "=", f"preview-{change}"),
                ("attempt_id.request_id.work", "=", Work.MOVE),
                ("attempt_id.request_id.build", "=", build),
                ("saved_did", "=like", f"{UPDATE_DATA_LINE}%{MODULE_UPDATE_SUFFIX}"),
            ]
        )
        & outcome,
        order="id desc",
        limit=1,
    )
    return bool(update.saved_error)


def active_lane_request_domain(product: str, lane: str) -> fields.Domain:
    unfinished = [("product", "=", product), ("lane", "=", lane), ("stands", "in", [Stands.WORKING, Stands.WAITING])]
    return fields.Domain(unfinished) & LANE_WORK


def is_host_control_request(row: MoveRequest) -> bool:
    return (row.product, row.lane, row.work, row.asked_by) == (CONTROL_PRODUCT, "production", Work.MOVE, CONTROL_ACTOR)


# This sentence is Launchplane's own, so a viewer may see it without the check for secrets that other errors need.
def waits_for_room(row: MoveRequest) -> bool:
    return row.stands == Stands.WAITING and row.sudo().error == ROOM_WAIT


# Nothing waits for room any longer once its change has closed, whoever asked.
def check_event_requests(active: MoveRequest, work: Work) -> None:
    if any(not automatic_request(row) and not (work == Work.RETIRE and waits_for_room(row)) for row in active):
        raise Refused("Waiting for the existing human or release-bound lane request.")


def check_testing_update(env: api.Environment, product: int, build: str, observed: LaneReading) -> None:
    tried = last_testing_move(env, product, build)
    stopping = tried.stands in (Stands.WAITING, Stands.WORKING) and tried.cancel_asked_at
    if stopping or tried.stands in (Stands.FAILED, Stands.CANCELLED) or not observed.instances:
        raise EventUnchanged()
    if observed.route.in_maintenance:
        raise Refused("Testing is in maintenance.")


def check_event(
    env: api.Environment,
    product: ProductRecord,
    asked: Asked,
    publication: Published | None,
    observed: LaneReading,
    active: MoveRequest,
) -> None:
    check_event_requests(active, asked.work)
    if isinstance(observed.route.file, Unread):
        raise Refused("Waiting for the preview or testing route to be read.")
    requests = records(env, MoveRequest)
    domain = lane_request_domain(product.ids[0], asked.lane)
    if asked.work == Work.RETIRE:
        here = fields.Domain("host_id", "=", assigned_host(product, asked.lane).id)
        last = requests.search(domain & here, order="id desc", limit=1)
        vacant = not active and not observed.route.names and not observed.instances and not observed.background_services
        retired = last.work == Work.RETIRE and last.stands == Stands.DONE
        # What an automatic retirement left on this server, it kept on purpose.
        if vacant and ((retired and automatic_request(last)) or ((retired or not last) and not observed.data_sets)):
            raise EventUnchanged()
        return
    if publication is None or publication.run != asked.run:
        raise Refused("A source event move needs its verified publishing attempt.")
    from .preview_idle import check_paused_preview

    testing = asked.lane == "testing"
    if testing:
        check_testing_update(env, product.ids[0], publication.build, observed)
    check_paused_preview(env, product.ids[0], observed, publication.build)
    serving = observed.active
    if (
        not active.filtered(lambda row: row.work != Work.CHECK)
        and serving
        and serving.state == InstanceState.RUNNING
        and serving.build == publication.build
        and not serving.other_image
    ):
        proof = requests.search(domain & fields.Domain("generation", "=", serving.generation), limit=1)
        if proof and (testing or str(proof.run) == str(publication.run)):
            raise EventUnchanged()
    if number := PREVIEW.fullmatch(asked.lane):
        from .client_asks import was_asked_since

        start = last_start(env, product.ids[0], asked.lane)
        if gave_up_on(start, publication) and not was_asked_since(product, int(number[1]), start):
            raise EventUnchanged()


def reopen_preview(env: api.Environment, product: str, product_id: int, source: Publisher, lane: str) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("Only numbered previews can reopen from source events.")
    registration = RequestStore.registration(env, product, product_id)
    lock_lane(env, product, lane)
    registration.invalidate_recordset()
    if RequestStore.description(registration).publishing_source != source:
        raise Refused("The publisher changed before the preview reopened.")
    queued = records(env, MoveRequest).search(
        [("product_id", "=", product_id), ("lane", "=", lane), ("work", "=", Work.RETIRE), ("stands", "=", Stands.WAITING)]
    )
    lock_requests(queued)
    queued.filtered(lambda row: row.stands == Stands.WAITING and automatic_request(row)).record_end(
        Stands.CANCELLED, {"answer": PutBack().model_dump()}
    )


def reserved_previews(env: api.Environment, product_id: int) -> set[str]:
    registrations = records(env, LaneRegistration).search([("product_id", "=", product_id)])
    previews = {str(row.name) for row in registrations if PREVIEW.fullmatch(str(row.name)) and not row.placement_only}
    requests = records(env, MoveRequest).search([("product_id", "=", product_id), ("lane", "in", list(previews))], order="id desc")
    for name, history in requests.grouped("lane").items():
        if history[0].work == Work.RETIRE and history[0].stands == Stands.DONE:
            previews.discard(name)
    return previews


class RequestStore:
    def __init__(
        self,
        registry: Registry,
        gate: Gate,
        reader: api.Environment | None = None,
        *,
        inventory_deadline: float | None = None,
        host_id: int | None = None,
        default: bool = False,
    ) -> None:
        self.registry = registry
        self.gate = gate
        self.reader = reader
        self.inventory_deadline = inventory_deadline
        self.host_id = host_id
        self.default = default
        # The lane worker names the server its previews need room on.
        self.server: tuple[ContainerHost, Proxy] | None = None

    def on_host(self) -> fields.Domain:
        unassigned = fields.Domain("host_id", "=", False)
        lane_host = fields.Domain("lane_id.host_id", "=", self.host_id or False)
        if self.host_id is None:
            return unassigned & (fields.Domain("lane_id", "=", False) | lane_host)
        if self.default:
            lane_host |= fields.Domain("lane_id", "=", False) | fields.Domain("lane_id.host_id", "=", False)
        return fields.Domain("host_id", "=", self.host_id) | (unassigned & lane_host)

    @contextmanager
    def transaction(self) -> Generator[api.Environment]:
        try:
            with self.registry.cursor() as cr:
                cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")  # pyright: ignore[reportUnknownMemberType]
                if self.inventory_deadline is not None:
                    remaining = inventory_time_left(self.inventory_deadline, "reading requests")
                    cr.execute("SELECT set_config('statement_timeout', %s, true)", (f"{max(1, int(remaining * 1000))}ms",))  # pyright: ignore[reportUnknownMemberType]
                reader = self.reader
                yield reader(cr=cr) if reader is not None else api.Environment(cr, SUPERUSER_ID, {})
        except OperationalError as error:
            raise RecordError("Launchplane's record could not be reached while processing a request.") from error

    @staticmethod
    def registration(
        env: api.Environment,
        name: str,
        verified_id: int | None = None,
        client: int | None = None,
        *,
        actor: int | None = None,
    ) -> ProductRecord:
        row = product_named(env, name)
        if not row:
            raise ProductError("The product has no description in Launchplane.")
        if actor is not None and not can_work_on(env(user=actor, su=False), row.ids[0]):
            raise Refused("No visible product has this name.")
        if verified_id is not None and row.id != verified_id:
            raise Refused("The product registration changed during verification. Retry the move.")
        if client is not None and row["client_id"].id != client:
            raise Refused("The product's Client changed. Ask for the release again.")
        return row

    @staticmethod
    def description(row: ProductRecord) -> Product:
        try:
            return product_description(row["description"])
        except ProductError as error:
            raise ProductError(
                f"Correct the invalid description of {row.name} in its Launchplane product record. {error}"
            ) from error

    def product(self, name: str) -> Product:
        with self.transaction() as env:
            return self.description(self.registration(env, name))

    def is_release_request(self, generation: str) -> bool:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            return bool(row.saved_release_changes)

    def is_closed_preview(self, generation: str) -> bool:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation), ("work", "=", Work.RETIRE)], limit=1)
            return bool(row and PREVIEW.fullmatch(str(row.lane)) and automatic_request(row))

    # A closed preview's data goes even where no record says who made it, but never what another product is known to own.
    def may_delete_lane(self, generation: str, reading: Reading) -> bool:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            owners = resolve(env, reading, None).owners
            here = {owner for (product, lane, _), owner in owners.items() if (product, lane) == (row.product, row.lane)}
            return bool(row["product_id"]) and here <= {row["product_id"].id}

    def passed_on_testing(self, name: str, generation: str) -> bool:
        from .release_reviews import completed

        with self.transaction() as env:
            try:
                return bool(completed(records(env, MoveRequest), self.registration(env, name), "testing", generation))
            except Refused:
                return False

    def configured_public_host(self, name: str, lane: str) -> str | None:
        with self.transaction() as env:
            product = self.registration(env, name)
            if lane == "testing":
                return lane_public_host(product["testing_address"] or None)
            return public_preview_host(product["preview_address"] or None, lane)

    def product_registration(self, name: str) -> int:
        with self.transaction() as env:
            return self.registration(env, name)["id"]

    def released_product(self, instance: RunningInstance, registration: int | None = None) -> Product:
        with self.transaction() as env:
            description = self.released_description(env, instance, registration)
        try:
            return description.model_copy(update={"sizing": Size.from_mark(instance.size_mark)})
        except ValueError as error:
            raise NeedsOperator("The original instance's recorded size could not be read.") from error

    @classmethod
    def released_description(cls, env: api.Environment, instance: RunningInstance, registration: int | None = None) -> Product:
        product = cls.registration(env, instance.product, registration)
        if not isinstance(instance.generation, str):
            raise NeedsOperator("The original instance does not identify a registered release.")
        row = records(env, MoveRequest).search([("generation", "=", instance.generation)])
        if not row or (row["product_id"], row.lane, row.work) != (product, instance.lane, Work.MOVE):
            raise NeedsOperator("The running production release does not belong to this registration. Its data was left alone.")
        saved = row["accepted_description"]
        description = product_description(saved) if saved else cls.description(product)
        if not description.matches_revision(instance.settings_revision, "production", allow_earlier=bool(saved)):
            raise NeedsOperator("The original instance's released description could not be verified.")
        return description

    def accepted_values(
        self,
        env: api.Environment,
        proof: ReleaseInvitation,
        description: Product,
        *,
        serving: MoveRequest | None = None,
    ) -> dict[str, object]:
        if (
            not isinstance(proof, FirstProductionInvitation)
            and isinstance(proof, WebsiteInvitation) != description.guest_backup_only
        ):
            raise Refused("The product's database configuration changed. Request a new release review.")
        backup_id, testing_settings = False, False
        if isinstance(proof, InvitationBackup):
            testing_settings = proof.testing_settings
        if isinstance(proof, InvitationBackup) and proof.snapshot is not None:
            row = self.backup_record(records(env, Backup), proof.registration, proof.snapshot)
            if not row or row.replica_problem or not self.matches_check(row, proof):
                raise Refused("The tested backup could not be confirmed for this acceptance.")
            backup_id = row.id
        description = self.with_production_release_settings(env, proof.registration, description, serving=serving)
        if isinstance(proof, AdoptionInvitation) and (
            not description.database or proof.adoption.settings != description.settings_revision
        ):
            raise Refused("The production settings changed after the adoption rehearsal.")
        return {
            "accepted_backup_id": backup_id,
            "accepted_build": proof.build,
            "accepted_testing_settings": testing_settings,
            "invited_at": proof.invited_at.astimezone(UTC).replace(tzinfo=None),
            "accepted_description": description.model_dump(mode="json"),
        }

    def with_production_release_settings(
        self, env: api.Environment, registration: int, description: Product, *, serving: MoveRequest | None = None
    ) -> Product:
        settings = self.production_lane_settings(env, registration, serving=serving)
        return self.with_production_private_settings(description.with_lane_size(settings), settings)

    @staticmethod
    def production_lane_settings(
        env: api.Environment, registration: int, *, serving: MoveRequest | None = None
    ) -> dict[str, object]:
        lane = records(env, LaneRegistration).search([("product_id", "=", registration), ("name", "=", "production")], limit=1)
        settings: dict[str, object] = dict(lane["settings"] or {})
        if serving and serving["accepted_description"]:
            return RequestStore.serving_private_settings(product_description(serving["accepted_description"]), settings)
        return settings

    @staticmethod
    def serving_private_settings(description: Product, recorded: dict[str, object]) -> dict[str, object]:
        if description.odoo_bundle is not None:
            return recorded | {"odoo_bundle": description.odoo_bundle}
        if description.bot_settings is not None:
            return recorded | {"bot_settings": description.bot_settings}
        return recorded

    @staticmethod
    def with_production_private_settings(description: Product, settings: dict[str, object]) -> Product:
        if description.single_instance:
            return description.model_copy(update={"bot_settings": settings.get("bot_settings")})
        return description.model_copy(update={"odoo_bundle": settings.get("odoo_bundle")})

    @staticmethod
    def matches_check(row: Backup, proof: InvitationBackup) -> bool:
        passed = fields.Domain(
            [
                ("passed_backup_id", "=", row.id),
                ("stands", "not in", ENDED_WITHOUT_AN_ANSWER),
                ("build", "=", proof.build),
                ("passed_settings", "=", proof.testing_settings),
            ]
        )
        return (
            proof.snapshot is not None
            and BackupFacts.model_validate(row["facts"]) == proof.snapshot.facts
            and row.captured_at == proof.snapshot.created.astimezone(UTC).replace(tzinfo=None)
            and bool(records(row.env, MoveRequest).search_count(passed, limit=1))
            and not proof.snapshot.needs_refresh_at(proof.invited_at)
        )

    @staticmethod
    def production_switch(row: MoveRequest, stands: Stands) -> bool:
        return (row.lane, row.work, row.stands, row.release_verdict) == ("production", Work.MOVE, stands, Verdict.COMMITTED)

    @classmethod
    def ended_after_switching(cls, row: MoveRequest) -> bool:
        return cls.production_switch(row, Stands.FAILED) or cls.production_switch(row, Stands.REPLACED)

    # A hotfix that replaced such a release and was replaced in its turn still stands on that acceptance.
    @classmethod
    def replaced_an_accepted_release(cls, row: MoveRequest) -> bool:
        while cls.production_switch(row, Stands.REPLACED):
            review = row["release_review_id"]
            if review.decision == "accept" and review["client_id"] == row["product_id"]["client_id"]:
                return True
            row = review["baseline_id"] if review.temporary_hotfix else row.browse()
        return False

    @classmethod
    def check_source(cls, row: MoveRequest) -> None:
        if not cls.ended_after_switching(row):
            cls.checked_data(row)

    @classmethod
    def checked_data(cls, row: MoveRequest) -> str | None:
        answer: dict[str, Any] = row["answer"] or {}
        data_set = answer.get("data_set")
        if (
            not cls.production_switch(row, Stands.DONE)
            or answer.get("outcome") != Outcome.SWITCHED
            or answer.get("build") != row.build
        ):
            raise Refused("There is no verified production release to roll back to.")
        description = row["accepted_description"]
        if description and product_description(description).guest_backup_only:
            if data_set is not None:
                raise Refused("The completed website release reported an unexpected data set.")
            return None
        if isinstance(data_set, str) and data_set:
            return data_set
        raise Refused("The completed production release has no verified data set.")

    @staticmethod
    def review_binding(row: MoveRequest) -> ReleaseReview:
        review: ReleaseReview = row["release_review_id"]
        if (
            not review
            or (not review.temporary_hotfix and review.decision != "accept")
            or review["product_id"] != row["product_id"]
            or (review["backup_id"] and not row["accepted_backup_id"])
            or (row["accepted_backup_id"] and row["accepted_backup_id"]["product_id"] != row["product_id"])
            or review.build != row.accepted_build
            or row.build != row.accepted_build
            or review.invited_at != row.invited_at
            or (not row.release_retry and review["backup_id"] != row["accepted_backup_id"])
            or (
                not row["asked_by_id"] or review["asked_by_id"] != row["asked_by_id"]
                if review.temporary_hotfix
                else not review.decided_at or review["decided_by_id"] != row["asked_by_id"]
            )
        ):
            raise Refused("The production request does not match its Client decision.")
        return review

    @classmethod
    def checked_acceptance(
        cls, previous: MoveRequest, *, missing_acceptance: str = NO_EARLIER_ACCEPTANCE, leaving: str = ""
    ) -> MoveRequest:
        product = previous["product_id"]
        client = product["client_id"]
        unusable: set[str] = set()
        while previous:
            if leaving and cls.production_switch(previous, Stands.REPLACED):
                unusable.update((str(previous.build), leaving))
            previous = cls.settings_origin(previous)
            target = previous["rollback_to_id"] or previous
            if not target["release_review_id"]:
                break
            cls.check_source(previous)
            if target != previous:
                cls.checked_data(target)
            review = cls.review_binding(target)
            if target["product_id"] != product or target.build != previous.build:
                raise Refused("The earlier release does not match the recorded production build.")
            if review.production_use == PRELAUNCH and product["production_use"] != PRELAUNCH:
                break
            if review["client_id"] != client:
                break
            if target.stands == Stands.DONE and review.decision == "accept" and target.build not in unusable:
                return target
            previous = cls.release_baseline(previous, review, missing_acceptance)
        raise NoEarlierAcceptance(missing_acceptance)

    @staticmethod
    def release_baseline(row: MoveRequest, review: ReleaseReview, missing_acceptance: str = NO_EARLIER_ACCEPTANCE) -> MoveRequest:
        previous: MoveRequest = review["baseline_id"]
        if (
            not previous
            or previous["product_id"] != row["product_id"]
            or (previous.build == row.build and not RequestStore.address_only(review))
            or previous.build != review.baseline
            or previous.ids[0] >= row.ids[0]
        ):
            raise NoEarlierAcceptance(missing_acceptance)
        return previous

    @classmethod
    def rollback_target(cls, original: MoveRequest, *, rejected_hotfix: bool = False) -> MoveRequest:
        cls.check_source(original)
        original = cls.build_origin(original)
        review = cls.review_binding(original)
        try:
            baseline = cls.release_baseline(original, review)
            return cls.checked_acceptance(baseline, leaving=str(original.build))
        except NoEarlierAcceptance:
            if not rejected_hotfix:
                raise
            return original.browse()

    @staticmethod
    def address_only(review: ReleaseReview) -> bool:
        return bool(review["addresses"] and ReleaseAddresses.model_validate(review["addresses"]).changed)

    @classmethod
    def build_origin(cls, row: MoveRequest) -> MoveRequest:
        while True:
            row = cls.settings_origin(row)
            review: ReleaseReview = row["release_review_id"]
            if not review or review.baseline != row.build or not cls.address_only(review):
                return row
            cls.check_source(row)
            row = cls.release_baseline(row, review)

    @classmethod
    def settings_origin(cls, row: MoveRequest) -> MoveRequest:
        while source := row["settings_source_id"]:
            cls.check_source(row)
            if source.ids[0] >= row.ids[0] or source["product_id"] != row["product_id"] or source.build != row.build:
                raise Refused("The settings request does not match its production build.")
            row = source
        return row

    def admit_bot_settings(self, name: str, number: int, settings: str, digest: str, actor: int) -> Request:
        return self.admit_private_settings(name, number, settings, digest, actor, key="bot_settings")

    def admit_private_settings(self, name: str, number: int, settings: str, digest: str, actor: int, *, key: str) -> Request:
        with self.transaction() as env:
            lock_request_key(env, digest)
            product = self.registration(env, name)
            source = records(env, MoveRequest).browse(number).exists()
            prior = records(env, RequestKey).search([("digest", "=", digest)], limit=1)["request_id"]
            if prior:
                if (
                    prior["product_id"] != product
                    or prior["asked_by_id"].id != actor
                    or prior["settings_source_id"] != source
                    or not source
                    or product_description(prior["accepted_description"]).model_dump().get(key) != settings
                ):
                    raise Refused("This key belongs to another request. Use a new key.")
                return as_request(prior)
            if not is_director(env(user=actor, su=False)):
                raise Refused("Only the signed-in Director can request production settings.")
            review_lock(product)
            lock_lane(env, name, "production")
            if not source or source["product_id"] != product:
                raise Refused("Name the currently serving production request for this product.")
            self.check_source(source)
            if self.checked_acceptance(source).build != source.build:
                raise Refused("Resolve the temporary hotfix before changing its private settings.")
            description = product_description(source["accepted_description"])
            previous = self.previous_private_settings(description, self.description(product), key)
            if previous == settings:
                raise Refused("Production already uses these private settings.")
            if not self.matches_host(source["lane_id"]["host_id"].id):
                raise Refused("Production changed. Check the serving request before changing its settings.")
            if source.search_count(
                [*active_lane_request_domain(name, "production"), ("product_id", "=", product.id)],
                limit=1,
            ):
                raise Refused("Production has a request in progress. Ask again after it finishes.")
            request = source.create(
                {
                    "product": name,
                    "product_id": product.id,
                    "lane": "production",
                    "lane_id": source["lane_id"].id,
                    "host_id": source["host_id"].id,
                    "work": Work.MOVE,
                    "build": source.build,
                    "settings_source_id": source.id,
                    "accepted_description": description.model_copy(update={key: settings}).model_dump(mode="json"),
                    "asked_by_id": actor,
                    "asked_by": self.gate.clean(env["res.users"].browse(actor)["name"]),
                }
            )
            records(env, RequestKey).create({"digest": digest, "request_id": request.id})
            return as_request(request)

    @staticmethod
    def previous_private_settings(description: Product, declared: Product, key: str) -> str | None:
        if key == "bot_settings":
            if not description.single_instance or not declared.single_instance:
                raise Refused("These private settings require a single-instance bot.")
            return description.bot_settings or INITIAL_BOT_SETTINGS
        if bool(description.odoo) != bool(declared.odoo) or not (description.private_names or declared.private_names):
            reason = "Declare the product's private fields before selecting a bundle."
            raise Refused(reason)
        return description.odoo_bundle

    @classmethod
    def settings_release(cls, row: MoveRequest) -> AcceptedRelease:
        original: MoveRequest = row["settings_source_id"]
        product = row["product_id"]
        if (
            not product
            or original["product_id"] != product
            or row["lane_id"] != original["lane_id"]
            or row["host_id"] != original["host_id"]
            or row.build != original.build
            or not isinstance(asked := row["create_date"], datetime)
        ):
            raise Refused("The settings request no longer matches its production build.")
        cls.check_source(original)
        description = product_description(row["accepted_description"])
        earlier = product_description(original["accepted_description"])
        selected = (
            {"bot_settings": description.bot_settings} if earlier.single_instance else {"odoo_bundle": description.odoo_bundle}
        )
        if not any(selected.values()) or description != earlier.model_copy(update=selected):
            raise Refused("The settings request must keep the production build and its description.")
        build = str(original.build)
        proof = WebsiteInvitation(product.ids[0], str(row.product), build, asked.replace(tzinfo=UTC))
        return AcceptedRelease(
            proof,
            description,
            build,
            retry=False,
            baseline_generation=str(original.generation),
            prelaunch=product.production_use == PRELAUNCH,
            settings_change=True,
            switch_recorded=row.release_verdict == Verdict.COMMITTED,
        )

    def accepted_release(self, generation: str) -> AcceptedRelease | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search(
                [("generation", "=", generation), ("lane", "=", "production"), ("work", "=", Work.MOVE)], limit=1
            )
            return self.resolve_release(row)

    @staticmethod
    def client_rejected_hotfix(row: MoveRequest) -> bool:
        hotfix: ReleaseReview = row["rollback_of_id"]["release_review_id"]
        if not hotfix.temporary_hotfix or hotfix.decision != "reject":
            return False
        return (hotfix["decided_by_id"], hotfix["client_id"]) == (row["asked_by_id"], row["release_client_id"])

    @classmethod
    def resolve_release(cls, row: MoveRequest) -> AcceptedRelease | None:
        if row and row["settings_source_id"]:
            return cls.settings_release(row)
        if not row or not (row["release_review_id"] or row["rollback_to_id"]):
            return None
        backup: Backup = row["accepted_backup_id"]
        product = row["product_id"]
        original: MoveRequest = row["rollback_of_id"]
        if bool(original) != bool(row["rollback_to_id"]):
            raise Refused("A rollback needs both verified production releases.")
        authority: MoveRequest = row["rollback_to_id"] or row
        review = cls.review_binding(authority)
        if not product or (backup and backup["product_id"] != product):
            raise Refused("The accepted backup belongs to a different product.")
        if original and (
            not row["asked_by_id"]
            or original["product_id"] != product
            or authority["product_id"] != product
            or authority.build != row.build
            or row["release_review_id"]
            or row["release_client_id"] != review["client_id"]
        ):
            raise Refused("The rollback does not match its earlier Client-accepted release.")
        invited = row.invited_at
        if (
            not isinstance(invited, datetime)
            or not row.product
            or not row.accepted_build
            or row.build != row.accepted_build
            or not row["accepted_description"]
        ):
            raise Refused("The accepted release is missing its tested build binding.")
        description = product_description(row["accepted_description"])
        invited = invited.replace(tzinfo=UTC)
        proof = cls.release_proof(row, review, description, invited)
        addresses = ReleaseAddresses.model_validate(review["addresses"]) if not original and review["addresses"] else None
        return AcceptedRelease(
            proof,
            description,
            str(original.build if original else review.baseline or ""),
            row.release_retry,
            review.ids[0],
            str((original or review["baseline_id"]).generation)
            if original or review.temporary_hotfix or (isinstance(proof, InvitationBackup) and proof.snapshot is None)
            else None,
            prelaunch=review.production_use == PRELAUNCH,
            first_live_release=review.production_use == FIRST_LIVE_RELEASE and not original,
            public_address=addresses.url if addresses else product["public_address"] or None,
            addresses=addresses,
            temporary_hotfix=not original and bool(review.temporary_hotfix),
            switch_recorded=row.release_verdict == Verdict.COMMITTED,
            owns_closed_site=cls.owns_closed_site(row),
        )

    @classmethod
    def release_proof(cls, row: MoveRequest, review: ReleaseReview, description: Product, invited: datetime) -> ReleaseInvitation:
        registration = row["product_id"].id
        product, build = str(row.product), str(row.accepted_build)
        backup: Backup = row["accepted_backup_id"]
        if row["rollback_of_id"]:
            return RollbackProof(registration, product, build, invited)
        raw_adoption = review.sudo()["adoption"]
        if raw_adoption and description.guest_backup_only:
            if review["baseline_id"] or review.temporary_hotfix or review.production_use != LIVE:
                reason = "The accepted takeover does not match this live website release."
                raise Refused(reason)
            return TakeoverInvitation(registration, product, build, invited, OldSite.model_validate(raw_adoption))
        if raw_adoption:
            proof = Adoption.model_validate(raw_adoption)
            if (
                review["baseline_id"]
                or review.baseline
                or backup
                or row.accepted_testing_settings
                or review.temporary_hotfix
                or review.production_use != LIVE
                or description.database is None
                or (proof.registration, proof.product, proof.build, proof.settings)
                != (registration, product, build, description.settings_revision)
            ):
                raise Refused("The accepted adoption does not match this live release.")
            return AdoptionInvitation(registration, product, build, invited, proof)
        if not review["baseline_id"]:
            if (
                review.baseline
                or review.production_use != PRELAUNCH
                or backup
                or row.accepted_testing_settings
                or review.temporary_hotfix
            ):
                raise Refused("An empty production lane needs a first Prelaunch release.")
            return FirstProductionInvitation(registration, product, build, invited)
        if description.guest_backup_only:
            if backup or row.accepted_testing_settings:
                raise Refused("The website release has unexpected testing data.")
            return WebsiteInvitation(registration, product, build, invited)
        return cls.accepted_testing_backup(row, backup, registration, invited)

    @staticmethod
    def accepted_testing_backup(row: MoveRequest, backup: Backup, registration: int, invited: datetime) -> InvitationBackup:
        if not backup and row.accepted_testing_settings and not row["release_review_id"]["backup_id"]:
            return InvitationBackup(
                registration, str(row.product), str(row.accepted_build), row.accepted_testing_settings, None, invited
            )
        snapshot = recorded_snapshot(backup)
        if snapshot is None or not row.accepted_testing_settings:
            raise Refused("The accepted release is missing its tested backup binding.")
        return InvitationBackup(
            registration, str(row.product), str(row.accepted_build), row.accepted_testing_settings, snapshot, invited
        )

    @staticmethod
    def release_refusal(product: ProductRecord, review: ReleaseReview) -> str | None:
        return RequestStore.review_refusal(product, review) or RequestStore.hold_refusal(product)

    @staticmethod
    def review_refusal(product: ProductRecord, review: ReleaseReview) -> str | None:
        if product["client_id"] != review["client_id"]:
            return "The recorded Client no longer authorizes this release."
        if not review._matches_production_use():  # pyright: ignore[reportPrivateUsage]
            return "The product's production use changed. Request a new release."
        if uses_standing_acceptance(review) and not is_director(review.env(user=review["decided_by_id"].id, su=False)):
            return "This release needs the Director's standing acceptance."
        if review._superseded():  # pyright: ignore[reportPrivateUsage]
            return "This acceptance was superseded by a rollback."
        if review._was_rejected():  # pyright: ignore[reportPrivateUsage]
            return RELEASE_REJECTED
        return None

    @staticmethod
    def hold_refusal(product: ProductRecord, hold_revision: str = "") -> str | None:
        if not product["releases_held"]:
            return None
        if not hold_revision:
            return RELEASE_HELD
        return None if hold_revision == release_hold_revision(product) else RELEASE_HOLD_CHANGED

    # A hotfix or a rollback mends a site people may still use, so only an ordinary release stops.
    @staticmethod
    def is_archived_release(row: MoveRequest) -> bool:
        review = row["release_review_id"]
        return bool(review and not review.temporary_hotfix and not row["rollback_of_id"] and not row["product_id"].active)

    # A hotfix owns the closed site from the moment the switched release it replaces names it. A hold cannot stop it then.
    @classmethod
    def owns_closed_site(cls, row: MoveRequest) -> bool:
        review = row["release_review_id"]
        closed = review["baseline_id"]
        replaces = review.temporary_hotfix and not row["rollback_of_id"] and cls.production_switch(closed, Stands.REPLACED)
        return bool(replaces and closed["replaced_by_id"] == row)

    def release_permission(self, generation: str, *, starting: bool = True) -> str | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            if is_host_control_request(row):
                review_lock(row["product_id"])
                refusal = (
                    "This control release already ended."
                    if row.stands in ENDED
                    else self.control_standing_refusal(row["product_id"])
                )
            else:
                refusal = self.check_release(row)
            if refusal or not starting or self.owns_closed_site(row):
                return refusal
            if self.is_archived_release(row):
                return RELEASE_HELD
            hotfix = not row["rollback_of_id"] and row["release_review_id"].temporary_hotfix
            return self.hold_refusal(row["product_id"], row["hotfix_hold_revision"] if hotfix else "")

    def check_release(self, row: MoveRequest) -> str | None:
        env = row.env
        product = row["product_id"]
        if not product:
            return "Production needs a recorded Client decision."
        review_lock(product)
        original = row["rollback_of_id"]
        try:
            release = self.resolve_release(row)
            if original and row["rollback_to_id"] != self.rollback_target(original):
                return NO_EARLIER_ACCEPTANCE
        except Refused as error:
            return str(error)
        if release is None:
            return "Production needs a recorded Client decision."
        if release.settings_change:
            return self.check_private_settings_request(row, product)
        review = records(env, ReleaseReview).browse(release.review_id)
        if original:
            if not self.client_rejected_hotfix(row) and not is_director(env(user=row["asked_by_id"].ids[0], su=False)):
                return "The rollback needs a recorded start from the Director or the Client's hotfix rejection."
        elif review.temporary_hotfix and (
            review.decision == "reject" or not is_director(env(user=row["asked_by_id"].ids[0], su=False))
        ):
            return "The temporary hotfix needs a recorded start from the Director."
        if row.stands == Stands.REPLACED:
            return "A newer accepted release replaced this request."
        return self.address_refusal(release, product) or self.review_refusal(product, review)

    @staticmethod
    def control_standing_refusal(product: ProductRecord) -> str | None:
        if not has_standing_acceptance(product):
            return "This request needs the Director's standing acceptance for Launchplane."
        return None

    @staticmethod
    def address_refusal(release: AcceptedRelease, product: ProductRecord) -> str | None:
        if (
            release.addresses
            and not release.description.single_instance
            and (release.addresses.url, release.addresses.alias)
            != (product["public_address"] or None, RequestStore.description(product).production_alias)
        ):
            return "The production address changed after review. Request a new release."
        return None

    def check_private_settings_request(self, row: MoveRequest, product: ProductRecord) -> str | None:
        if not row["asked_by_id"] or not is_director(row.env(user=row["asked_by_id"].ids[0], su=False)):
            return "Only the Director can change production settings."
        declared = self.description(product)
        selected = product_description(row["accepted_description"])
        if selected.single_instance and not declared.single_instance:
            return "The product no longer declares a single-instance bot."
        if selected.odoo and not declared.odoo:
            return "The product no longer declares Odoo."
        return None

    def production_lane(self, product: ProductRecord) -> LaneRegistration:
        lanes = records(product.env, LaneRegistration)
        lane = lanes.search([("product_id", "=", product.id), ("name", "=", "production")], limit=1)
        host = self.is_bot(product) and product["host_id"].id
        return lane or lanes.create({"product_id": product.id, "name": "production", "host_id": host})

    def keep_accepted(
        self,
        review: ReleaseReview,
        proof: ReleaseInvitation,
        actor: int,
        *,
        asked: MoveRequest | None = None,
        release_at: datetime | None = None,
        hold_revision: str = "",
    ) -> MoveRequest:
        env = review.env
        product = self.registration(env, proof.product, proof.registration)
        accepted = self.accepted_values(env, proof, self.description(product), serving=review["baseline_id"]) | {
            "build": proof.build,
            "release_review_id": review.id,
            "hotfix_hold_revision": hold_revision or False,
            "release_client_id": review["client_id"].id,
            "asked_by_id": actor,
            "asked_by": self.gate.clean(env["res.users"].browse(actor)["name"]),
            "lane_id": self.production_lane(product).id,
        }
        if asked:
            row = asked
            row.write(accepted | CLEAR_RELEASE_WINDOW | {"retry_at": False, "answer": False})
        else:
            place = {"product": proof.product, "product_id": product.id, "lane": "production", "host_id": self.host_id}
            row = records(env, MoveRequest).create(accepted | place | {"work": Work.MOVE.value, "release_at": release_at})
        self.wait_for_release_time(row, datetime.now(UTC).replace(tzinfo=None))
        return row

    def ask_for_release(self, product: ProductRecord, asked: Asked, by: int, build: str | None, testing: MoveRequest) -> MoveRequest:
        from .moves import release_blocker
        from .release_reviews import CHECKING_ON_FRESH_DATA, opening_refusal, wait_to_open

        env = product.env
        require_idle_testing(testing, asked)
        lock_lane(env, asked.product, "production")
        model = records(env, MoveRequest)
        pending = model.search(active_lane_request_domain(asked.product, "production"), order="id")
        unopened = model.search(fields.Domain("product_id", "=", product.id) & UNOPENED_RELEASE)
        lock_requests(pending | unopened)
        pending = pending.filtered(lambda row: row.stands in (Stands.WAITING, Stands.WORKING))
        unopened = unopened.filtered(is_unopened_release)
        wanted = asked.model_copy(update={"lane": "production", "build": build, "release_replaces": None})
        # A request that something overtook ends by itself, so a new one is never answered with it.
        same = unopened.filtered(
            lambda row: as_request(row).asked() == wanted and row["asked_by_id"].id == by and not opening_refusal(row, product)
        )
        if same:
            return same
        replaced = agreed_replacement(pending, asked.release_replaces)
        pending -= replaced
        waiting = unopened or pending.filtered(lambda row: row.stands == Stands.WAITING)
        blocker = waiting[:1] or release_blocker(pending, str(build))
        if blocker:
            raise Refused(f"Production is busy. Request the release once request {blocker.id} has finished.")
        lane = records(env, LaneRegistration).search([("product_id", "=", product.id), ("name", "=", "production")], limit=1)
        row = records(env, MoveRequest).create(
            wanted.model_dump(mode="json")
            | {
                "asked_by_id": by,
                "release_client_id": product["client_id"].id,
                "run": str(asked.run) if asked.run is not None else False,
                "release_at": asked.release_at and asked.release_at.replace(tzinfo=None),
                "asked_by": self.gate.clean(actor_label(env, by)),
                "release_production_use": product.production_use,
                "product_id": product.id,
                "lane_id": lane.id,
                "host_id": self.host_id or False,
            }
        )
        replaced.record_end(Stands.REPLACED, {"replaced_by_id": row.id})
        if check := testing.filtered(lambda check: check.work == Work.CHECK and check.build == build):
            row["answer"] = {"release_review": {"check": check.ids[0]}}
            wait_to_open(self, row, CHECKING_ON_FRESH_DATA, "Launchplane")
        return row

    def bind_retry_backup(self, generation: str, proof: InvitationBackup) -> None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation), ("release_retry", "=", True)]).ensure_one()
            values = self.accepted_values(env, proof, product_description(row["accepted_description"]))
            row.write({name: values[name] for name in ("accepted_backup_id", "accepted_testing_settings")})

    @staticmethod
    def replay(env: api.Environment, digest: str | None, asked: Asked, product: ProductRecord, by: int) -> Request | None:
        keys = records(env, RequestKey)
        row: MoveRequest = keys.search([("digest", "=", digest)], limit=1)["request_id"]
        if not row:
            return None
        if row["product_id"] != product:
            raise Refused("This key belongs to a different product registration. Use a new key.")
        # An accepted release belongs to whoever accepted it. Its review keeps who asked.
        asker = row["release_review_id"]["asked_by_id"] or row["asked_by_id"]
        if asked.release_changes and (row["release_client_id"] != product["client_id"] or asker.id != by):
            raise Refused("This key belongs to an earlier release request. Use a new key.")
        kept = as_request(row)
        # A release is asked for on Testing, and its request can be on Production.
        wanted = asked.model_copy(update={"lane": kept.lane, "release_at": kept.release_at}) if asked.release_changes else asked
        if kept.asked().named() != wanted.named():
            raise key_reused(kept)
        return kept

    # Commits that change nothing in the image publish the same build. The first stays its commit, so no later one changes it.
    def commit_of(self, build: str) -> str | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("build", "=", build), ("build_commit", "!=", False)], order="id", limit=1)
            return row.build_commit or None

    def product_for_move(self, generation: str) -> Product:
        with self.transaction() as env:
            request = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            product = request["product_id"]
            if not product:
                raise MissingProductRegistration("The registration that requested this move no longer exists.")
            description = self.description(product)
            try:
                settings = self.move_settings(request)
                sizing = settings if works_on_a_copy(str(request.work)) else request["applied_settings"] or {}
                return description.with_lane_settings(str(request.lane), settings).with_lane_size(sizing)
            except ValueError as error:
                raise ProductError(str(error)) from error

    def product_on_testing(self, generation: str) -> Product:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            product = testing_description(self.description(row["product_id"]), row)
        if not isinstance(product, Product):
            raise product or MissingProductRegistration("No registration describes the version on Testing.")
        return product

    @staticmethod
    def move_settings(request: MoveRequest) -> dict[str, object]:
        if request.work == Work.REFRESH:
            settings: dict[str, object] = request["lane_id"]["settings"] or {}
            return settings
        if request.testing_settings_move:
            return request["applied_settings"] or {}
        return applied_to_lane(request)

    # Whether Testing's sign-in changed since the preview last took it.
    def take_testing_sign_in(self, generation: str) -> bool:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            settings: dict[str, object] = row["applied_settings"] or {}
            sizing = {key: value for key, value in settings.items() if key == SIZE_SETTING}
            taken = sizing | self.preview_sign_in(row["product_id"], self.description(row["product_id"]))
            row.write({"applied_settings": taken})
            return taken != settings

    # What an open preview was made with, if this move gives it another sign-in.
    def product_before_new_sign_in(self, generation: str) -> Product | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            served = last_settings_request(row["lane_id"], is_preview=True)
            if not served:
                return None
            settings: dict[str, object] = served["applied_settings"] or {}
            product, lane = self.description(row["product_id"]), str(row.lane)
            before = product.with_lane_settings(lane, settings).with_lane_size(settings)
            after = product.with_lane_settings(lane, self.move_settings(row))
            return before if before.testing_settings != after.testing_settings else None

    def settings_before_testing_move(self, generation: str) -> Product | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            if not row.testing_settings_move:
                return None
            applied = applied_settings_request(row)
            previous: dict[str, object] = applied["applied_settings"] or {}
            product = self.description(row["product_id"])
            selected = product.with_testing_settings(self.move_settings(row))
            try:
                original = product.with_testing_settings(previous).with_lane_size(previous)
            except ProductError, ValueError:
                return product.with_lane_size(previous)
            if original.testing_settings != selected.testing_settings:
                return original
            if applied and self.testing_settings_need_recovery(row, applied, original.testing_settings):
                return original
            return None

    @staticmethod
    def testing_settings_need_recovery(row: MoveRequest, applied: MoveRequest, previous: dict[str, object]) -> bool:
        failed = records(row.env, MoveRequest).search(
            [
                ("lane_id", "=", row["lane_id"].id),
                ("testing_settings_move", "=", True),
                ("stands", "in", [Stands.FAILED, Stands.CANCELLED]),
                "|",
                ("ended_at", ">", applied.ended_at),
                "&",
                ("ended_at", "=", applied.ended_at),
                ("id", ">", applied.id),
            ]
        )
        address = web_address_of(str(row.product), "testing")
        for request in failed:
            settings: dict[str, object] = request["applied_settings"] or {}
            if {key: value for key, value in settings.items() if key != SIZE_SETTING} == previous:
                continue
            # Without sending the maintenance route, this request could only change its private copy.
            if any(
                event.action is not None
                and (event.action.web_address, event.action.to) == (address, BACK_SOON)
                and (event.is_own or event.has_no_answer or (event.outcome is not None and event.outcome.already))
                for event in with_history(request.sudo()).events
            ):
                return True
        return False

    def release_backup_wait(self, generation: str) -> tuple[BackupRefusal | None, bool]:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
            refusal = BackupRefusal(str(row.release_backup_refusal)) if row.release_backup_refusal else None
            return refusal, bool(row.release_backup_reopened)

    def release_backup_capture(self, generation: str) -> str | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
            return str(row.release_backup_capture) if row.release_backup_capture else None

    def release_backup_task(self, generation: str) -> str | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
            return str(row.release_backup_task) if row.release_backup_task else None

    def record_release_backup_task(self, attempt: int, task: str) -> None:
        with self.open_attempt(attempt) as row:
            release = row["request_id"]
            if release.stands != Stands.WORKING or release.release_backup_task:
                raise Interrupted("The release changed while starting its backup. Read its current request.")
            release.release_backup_task = task

    def end_other_backup(self, attempt: int) -> None:
        with self.open_attempt(attempt) as row:
            if waits_for_other_backup(release := row["request_id"]):
                release.write(CLEAR_RELEASE_WINDOW)

    def record_release_backup_wait(
        self,
        attempt: int,
        refusal: BackupRefusal | None,
        *,
        reopened: bool = False,
        resuming: bool = False,
        discard_capture: bool = False,
    ) -> None:
        with self.open_attempt(attempt) as row:
            release = row["request_id"]
            if release.stands != Stands.WORKING:
                raise Interrupted("This release request has been replaced.")
            values: dict[str, object] = {"release_backup_refusal": refusal or False, "release_backup_reopened": reopened}
            if discard_capture:
                values.update(release_backup_task=False, release_backup_capture=new_generation())
            if resuming:
                values.update(error=False, waiting_for=False, waiting_since=False, wait_error_digest=False, needs_operator=False)
            release.write(values)

    def release_recovery(self, generation: str, original: str | None = None) -> tuple[str | None, ReleaseWriteCheck]:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
            if original and not row.release_original:
                row.release_original = original
            if original and row.release_original != original:
                raise NeedsOperator("Production no longer serves from the original instance recorded for this release.")
            name = row.release_original or None
            verified = bool(row.release_rollback_verified)

        def save(position: str) -> str | None:
            with self.transaction() as transaction:
                release = records(transaction, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
                if refusal := self.check_release(release):
                    return refusal
                release.write({"release_write_position": position, "release_switch_sent": True})
                return None

        def verify(position: str) -> None:
            with self.transaction() as transaction:
                release = records(transaction, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
                if not release.release_write_position:
                    raise NeedsOperator(
                        "Production is in maintenance on the candidate data. No write position was saved at the switch."
                    )
                if position_at_switch(release.release_write_position, position) != position:
                    raise ReleaseRecoveryWaiting(
                        "Production is in maintenance on the candidate data. Its write position changed after the switch."
                    )
                release.release_rollback_verified = True

        return name, ReleaseWriteCheck(save, verify, verified)

    # The old site serves again and the new one is gone, so this release left nothing that serves.
    def record_old_site_back(self, generation: str) -> None:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1).ensure_one()
            row.release_rollback_verified = True

    def staged_refresh_settings(self, request: Request, product: Product) -> Product:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request.id)
            settings: dict[str, object] = row["applied_settings"] or {}
            return product.with_testing_settings(settings).with_lane_size(settings)

    def bind_refresh_settings(self, request: Request, settings: dict[str, object], displaced: str | None) -> None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request.id)
            row.write({"applied_settings": settings, "displaced_data_set": displaced})

    def displaced_data(self, request: Request) -> str | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request.id)
            return row.displaced_data_set or None

    def prove_preview(self, generation: str, reading: Reading, target: LaneBuild) -> Reading:
        with self.transaction() as env:
            request = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            key = target.product, target.lane
            if not request["lane_id"] or not request["product_id"] or (request.product, request.lane) != key:
                raise Stopped("The original preview registration is gone. Request the preview again.")
            resolved = resolve(env, reading, None)
            owners = lane_owners(resolved.reading, resolved.owners)
            found = resolved.reading.lane(*key)
            if key in owners and owners[key] != request["product_id"].id:
                raise Stopped(f"Cannot confirm ownership of {found.web_address}. Its resources were left in place.")
            if found.route.in_maintenance and not found.instances:
                from .preview_idle import is_idle_pause, latest_preview_move

                pause = latest_preview_move(env, request["product_id"].id, target.lane)
                if not is_idle_pause(pause) or pause.generation != found.route.installed_by.partition(" ")[0]:
                    raise Stopped("The route is not the last idle pause. Check the preview before retrying.")
                if pause["lane_id"] != request["lane_id"] or pause["lane_id"].hold_since:
                    raise Stopped("Check the preview's maintenance hold before moving it.")
            if found.route.names - {BACK_SOON, *(part.container for part in found.instances)}:
                raise Stopped(f"Scratch cannot identify the preview instance routed at {found.web_address}.")
            if any(
                part.generation == generation and (part.other_image is not None or part.build != target.build)
                for part in found.instances
            ):
                raise Stopped(f"The preview at {found.web_address} has a candidate whose image cannot be confirmed.")
            return resolved.reading

    def admit(
        self,
        asked: Asked,
        by: int,
        key: str,
        *,
        release_scope: tuple[int, int] | None = None,
        agent: bool = False,
        shown_build: str | None = None,
    ) -> Request:
        self.gate.refuse(*said(asked))
        digest = key_digest(key)
        source: Publisher | None = None
        build, commit = asked.build, None
        verified_product_id = release_scope[0] if release_scope else None
        release_client = release_scope[1] if release_scope else None
        if asked.run is not None:
            with self.transaction() as env:
                product = self.registration(env, asked.product, verified_product_id, release_client)
                verified_product_id = product["id"]
                if previous := self.replay(env, digest, asked, product, by):
                    return previous
                named = self.description(product).named_build(asked.product, asked.build, asked.run)
            if not isinstance(named, tuple):
                raise NotABuild(named.reason if isinstance(named, Stop) else "This product takes a literal build.")
            publisher, number = named
            source = publisher
            try:
                preview = PREVIEW.fullmatch(asked.lane) if agent and release_scope is None else None
                if preview is None:
                    verified = git_host.published_build(publisher, number)
                else:
                    verified = git_host.published_build(publisher, number, preview=int(preview.group(1)))
            except GitHostError:
                with self.transaction() as env:
                    product = self.registration(env, asked.product, verified_product_id, release_client)
                    if previous := self.replay(env, digest, asked, product, by):
                        return previous
                raise
            build, commit = verified.image, verified.commit
            self.gate.refuse(build)
            if shown_build and build != shown_build:
                raise Refused("This version was published again. Reload the page.")

        return self.keep(
            asked, by, digest, build, source, verified_product_id, release_client=release_client, agent=agent, commit=commit
        )

    def invitation_check(self, env: api.Environment, asked: Asked, registration: int) -> dict[str, JsonValue]:
        lock_lane(env, asked.product, "testing")
        pending = records(env, MoveRequest).search(
            [
                ("product_id", "=", registration),
                ("lane", "=", "testing"),
                ("work", "=", Work.CHECK),
                ("build", "=", asked.build),
                ("stands", "in", ["waiting", "working"]),
            ],
            limit=1,
        )
        if not pending:
            product = self.registration(env, asked.product, registration)
            pending = self.ask_for_check(product, self.description(product), str(asked.build))
        return {
            "check": pending.ids[0],
            "waiting": f"Checking this version on fresh data first. Request {pending.id}.",
            "next_actor": str(pending.next_actor or "Lane worker"),
        }

    def check_newest(self, name: str, product_id: int) -> None:
        with self.transaction() as env:
            product = self.registration(env, name, product_id)
            lock_testing_admission(env, product)
            description = self.description(product)
            if build := build_due_for_check(product, description):
                self.ask_for_check(product, description, build)

    def ask_for_check(self, product: ProductRecord, description: Product, build: str) -> MoveRequest:
        asked = Asked(product=str(product.name), lane="testing", work=Work.CHECK, build=build)
        active = records(product.env, MoveRequest).search(active_lane_request_domain(asked.product, asked.lane))
        lock_requests(active)
        replaced = replace_waiting(active, asked.work, agent=False)
        check = self.new_request(product.env, asked, product, description, SUPERUSER_ID, build, event=True, agent_move=True)
        replaced.replaced_by_id = check
        return check

    def keep(
        self,
        asked: Asked,
        by: int,
        digest: str | None,
        build: str | None,
        source: Publisher | None,
        verified_product_id: int | None,
        *,
        transaction: api.Environment | None = None,
        release_client: int | None = None,
        agent: bool = False,
        event: EventAdmission | None = None,
        commit: str | None = None,
    ) -> Request:
        observation = self.observe_event(asked, verified_product_id, event) if event is not None else None
        with nullcontext(transaction) if transaction is not None else self.transaction() as env:
            if event is None and digest is not None:
                lock_request_key(env, digest)
            product = self.registration(env, asked.product, verified_product_id, release_client, actor=by if agent else None)
            if event is None and (previous := self.replay(env, digest, asked, product, by)):
                return previous
            event_testing = event is not None and asked.lane == "testing"
            copy_work = agent and is_disposable_copy_operation(asked.work, asked.lane)
            testing_move = asked.lane == "testing" and asked.work == Work.MOVE
            routine = copy_work or event_testing or (agent and (testing_move or asked.run is not None))
            protects_testing = event_testing or (agent and self.shares_testing(asked.lane))
            lock_admission(env, product, asked, protect_testing=protects_testing or bool(asked.release_changes))
            if observation is not None:
                product.invalidate_recordset()
            description = self.description(product)
            check_publisher(asked, description, source)
            if routine and protects_testing:
                refuse_routine_move(env, product)
            model = records(env, MoveRequest)
            active = model.search(active_lane_request_domain(asked.product, asked.lane), order="id")
            lock_requests(active)
            if observation is not None:
                publication, lane, attempt = observation
                active = active.filtered(lambda row: row.stands in (Stands.WORKING, Stands.WAITING))
                if source is None or source != description.publishing_source or (publication and build != publication.build):
                    raise Refused("The publisher or verified build changed before event admission.")
                self.gate.refuse(*said(asked), build)
                if self.event_attempt(product, asked.lane) != attempt:
                    raise Refused("The lane changed while checking the source event. Waiting to read it again.")
                check_event(env, product, asked, publication, lane, active)
            if asked.release_changes and has_standing_acceptance(product):
                return self.answer(self.ask_for_release(product, asked, by, build, active), digest, commit)
            verified = asked.model_copy(update={"build": build})
            testing_settings_move = self.selects_testing_settings(asked, description, event=event is not None)
            picked = self.testing_move_selection(product, description) if testing_settings_move else None
            matching = active.filtered(
                lambda r: (
                    r["product_id"] == product
                    and (not copy_work or r["asked_by_id"].id == by)
                    and (picked is None or (r.testing_settings_move and (r["applied_settings"] or {}) == picked))
                    and r.stands in ("working", "waiting")
                    and not r.cancel_asked_at
                    and (
                        not asked.release_changes
                        or (
                            r["release_client_id"] == product["client_id"]
                            and r["asked_by_id"].id == by
                            and r.release_production_use == product.production_use
                        )
                    )
                    and as_request(r).asked() == verified
                    and (event is not None or not testing_move or r.stands == Stands.WORKING or not automatic_request(r))
                    and (event is None or r.stands == Stands.WAITING or not any(other.stands == Stands.WAITING for other in active))
                )
            )[:1]
            if not matching:
                check_preview(env, product, asked, description, event=event is not None)
                require_idle_testing(active, asked)
                waiting = replace_waiting(active, asked.work, agent=agent, actor=by)
                matching = self.new_request(
                    env,
                    asked,
                    product,
                    description,
                    by,
                    build,
                    event=event is not None,
                    agent_move=routine or asked.work == Work.CHECK,
                    testing_selection=picked,
                )
                waiting.filtered(lambda r: r["product_id"] == product).replaced_by_id = matching
                self.stop_older_check(active, asked, build)
            return self.answer(matching, digest, commit)

    # A newer version, perhaps a fix, need not wait for a check of the one it replaces.
    @staticmethod
    def stop_older_check(active: MoveRequest, asked: Asked, build: str | None) -> None:
        if asked.work != Work.MOVE or asked.release_changes:
            return
        older = active.filtered(lambda row: row.work == Work.CHECK and row.build != build and automatic_request(row))
        older.filtered(lambda row: row.stands == Stands.WORKING and not row.cancel_asked_at).write(
            {"cancel_asked_at": datetime.now(UTC).replace(tzinfo=None), "cancel_asked_by": EVENT_ACTOR}
        )

    @staticmethod
    def answer(row: MoveRequest, digest: str | None, commit: str | None) -> Request:
        if commit is not None:
            row.build_commit = commit
        if digest is not None:
            records(row.env, RequestKey).create({"digest": digest, "request_id": row.id})
        return as_request(row)

    def observe_event(
        self, asked: Asked, product_id: int | None, event: EventAdmission
    ) -> tuple[Published | None, LaneReading, tuple[int, str]]:
        if not event_lane_allowed(asked):
            raise Refused("Source events can only move testing or numbered previews, or retire a numbered preview.")
        with self.transaction() as env:
            product = self.registration(env, asked.product, product_id)
            if asked.lane == "testing":
                refuse_routine_move(env, product)
            active = records(env, MoveRequest).search(active_lane_request_domain(asked.product, asked.lane))
            check_event_requests(active, asked.work)
            attempt = self.event_attempt(product, asked.lane)
        return event.publication, event.read_lane(), attempt

    @classmethod
    def event_attempt(cls, product: ProductRecord, lane: str) -> tuple[int, str]:
        attempt = cls.last_turn_attempt(product, lane)
        return next(iter(attempt.ids), 0), str(attempt.ended or "")

    @staticmethod
    def selects_testing_settings(asked: Asked, description: Product, *, event: bool) -> bool:
        return (
            asked.lane == "testing" and asked.work == Work.MOVE and bool(description.odoo) and not (event or asked.release_changes)
        )

    @staticmethod
    def testing_move_selection(product: ProductRecord, description: Product) -> dict[str, object]:
        lane = product.env["launchplane.lane.registration"].search(
            [("product_id", "=", product.id), ("name", "=", "testing")], limit=1
        )
        return (lane["settings"] or {}) if lane else description.lane_settings()

    def new_request(
        self,
        env: api.Environment,
        asked: Asked,
        product: ProductRecord,
        description: Product,
        by: int,
        build: str | None,
        *,
        event: bool,
        agent_move: bool,
        testing_selection: dict[str, object] | None = None,
    ) -> MoveRequest:
        lanes = records(env, LaneRegistration)
        registration = lanes.search([("product_id", "=", product.id), ("name", "=", asked.lane)], limit=1)
        if not self.matches_host(assigned_host(product, asked.lane)["id"]):
            raise Refused("The lane's host changed during admission. Retry the request.")
        if not registration:
            registration = lanes.create(
                {
                    "product_id": product.id,
                    "name": asked.lane,
                    "host_id": self.host_id or False,
                    "settings": description.lane_settings() if asked.work == Work.MOVE and asked.lane != "production" else {},
                }
            )
        elif not registration["host_id"] and self.host_id:
            registration.write({"host_id": self.host_id})
        if registration.placement_only:
            registration.placement_only = False
        settings: dict[str, object] = registration["settings"] or {}
        sizing = {SIZE_SETTING: settings[SIZE_SETTING]} if SIZE_SETTING in settings else {}
        if PREVIEW.fullmatch(asked.lane) and asked.work == Work.MOVE:
            sizing |= self.preview_sign_in(product, description)
        return records(env, MoveRequest).create(
            asked.model_dump(mode="json")
            | {
                "build": build,
                "run": str(asked.run) if asked.run is not None else False,
                "release_at": asked.release_at and asked.release_at.replace(tzinfo=None),
                "asked_by_id": by if not event else False,
                "agent_move": agent_move,
                "asked_by": self.gate.clean(actor_label(env, by)) if not event else EVENT_ACTOR,
                "lane_id": registration.id,
                "host_id": registration["host_id"].id or False,
                "product_id": product.id,
                "release_client_id": product["client_id"].id if asked.release_changes else False,
                "release_production_use": product.production_use if asked.release_changes else False,
                "testing_settings_move": testing_selection is not None,
                "applied_settings": testing_selection
                if testing_selection is not None
                else sizing
                if asked.lane != "production" and asked.work == Work.MOVE
                else {},
            }
        )

    # Whoever may sign in to Testing as it runs now may sign in to a preview made now.
    @staticmethod
    def preview_sign_in(product: ProductRecord, description: Product) -> dict[str, object]:
        lanes = records(product.env, LaneRegistration)
        testing = lanes.search([("product_id", "=", product.id), ("name", "=", "testing")], limit=1)
        if not testing or description.odoo is None:
            return {}
        return description.odoo.testing.preview_sign_in(last_settings_request(testing)["applied_settings"] or {})

    def matches_host(self, assigned: int | bool) -> bool:
        return assigned == (self.host_id or False) or (self.default and assigned is False)

    def read(self, request: int) -> Kept | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            return with_history(row) if row else None

    def unfinished(self) -> list[Kept]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([*self.on_host(), ("stands", "in", ["waiting", "working"])])
            links = readable_links(rows)
            return [with_history(row, links=links) for row in rows]

    def working(self) -> dict[tuple[str, str], Work]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([*self.on_host(), ("stands", "=", "working")])
            return {(str(row.product), str(row.lane)): Work(row.work) for row in rows}

    def first_start_recorded(self, step: Initialize) -> bool:
        with self.transaction() as env:
            requests = records(env, MoveRequest)
            lane = requests.search([*self.on_host(), ("product", "=", step.target.product), ("lane", "=", step.target.lane)])
            if records(env, EventRecord).search_count(
                [("attempt_id.request_id", "in", lane.ids), ("saved_did", "=", named(step)), ("saved_error", "=", False)], limit=1
            ):
                return True
            origin = lane.filtered(lambda row: row.generation == step.found.first_start_generation)
            for row in lane:
                data_set = cast(dict[str, JsonValue], row["answer"] or {}).get("data_set")
                if data_set == step.found.data_set:
                    return True
                if not data_set and row.release_verdict == Verdict.COMMITTED and (not origin or row.ids[0] >= origin.ids[0]):
                    return True
            return False

    def recent_cancels(self) -> list[Request]:
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=MINUTES_AN_ENDED_REQUEST_IS_SHOWN)
        with self.transaction() as env:
            rows = records(env, MoveRequest).search(
                [*self.on_host(), ("ended_at", ">", since), "|", ("cancel_asked_at", "!=", False), ("stands", "=", "replaced")],
                order="id",
            )
            links = readable_links(rows)
            return [as_request(row, links=links) for row in rows]

    @staticmethod
    def ready_for_turn(row: MoveRequest, now: datetime) -> bool:
        if is_unopened_release(row) or is_late(row, now):
            return False
        if row.needs_operator and (row.work == Work.RESTART or row.error == PREVIOUS_RESTART_EXHAUSTED or release_can_retry(row)):
            return False
        if row.needs_operator and failed_to_reopen(row):
            return bool(row.cancel_asked_at and not row.retry_at and row.waiting_for != "Director")
        return not row.retry_at or row.retry_at <= now

    # A crash stops everything the worker was doing, so requests that keep crashing it are tried one at a time, after pauses
    # long enough for the checks, the alerts and the other requests.
    @staticmethod
    def held_back_after_crashes(env: api.Environment, now: datetime) -> MoveRequest:
        working = records(env, MoveRequest).search(fields.Domain("stands", "=", Stands.WORKING) & LANE_WORK)
        crashing = working.filtered(keeps_crashing).sorted(last_began)
        if not crashing:
            return crashing
        since = now - last_began(crashing[-1])
        waiting = [row.ids[0] for place, row in enumerate(crashing) if since < pause_after_crashes(row) + place * CRASH_PAUSE]
        return crashing.browse(waiting)

    def next_up(self) -> list[Request]:
        from .release_reviews import reconcile_opening

        reconcile_opening(self)
        with self.transaction() as env:
            unfinished = fields.Domain([*self.on_host(), ("stands", "in", ["working", "waiting"])]) & LANE_WORK
            rows = records(env, MoveRequest).search(unfinished, order="id")
            now = datetime.now(UTC).replace(tzinfo=None)
            rows = rows.filtered(
                lambda row: row.stands == Stands.WORKING or not works_on_a_copy(str(row.work)) or self.ready_for_turn(row, now)
            )
            heads = [next_on_lane(lane) for lane in rows.grouped(lambda r: (r.product, r.lane)).values()]
            ready = [row for row in heads if not is_own_production(row.product, row.lane) and self.ready_for_turn(row, now)]
            ready.sort(key=lambda row: (row.retry_at or row["create_date"], row.id))
            held_back = self.held_back_after_crashes(env, now)
            requests = [readable_request(row) for row in ready if row not in held_back]
            return [request for request in requests if request is not None]

    def turn(self, product: str, lane: str) -> AbstractContextManager[Held | None]:
        # noinspection PyUnnecessaryCast
        parameters = cast(dict[str, str], connection_info_for(self.registry.db_name)[1])
        return lane_turn(make_dsn(**parameters), product, lane)

    # An unreadable description counts as a bot, so its lanes stay on one host and it gets no preview.
    @staticmethod
    def is_bot(product: ProductRecord) -> bool:
        try:
            return bool(product and RequestStore.description(product).single_instance)
        except ProductError:
            return True

    @staticmethod
    def shares_testing(lane: str) -> bool:
        return not PREVIEW.fullmatch(lane)

    @staticmethod
    def last_turn_attempt(product: ProductRecord, lane: str) -> AttemptRecord:
        scope = fields.Domain("request_id.product_id", "=", product.id) & fields.Domain("request_id.lane", "=", lane)
        return records(product.env, AttemptRecord).search(scope, order="id desc", limit=1)

    def check_writer_host(self, name: str) -> None:
        with self.transaction() as env:
            product = self.registration(env, name)
            if not self.description(product).single_instance:
                return
            if not all(self.matches_host(host) for host in writer_hosts(product)):
                raise ProductError("Keep all of a bot's lanes on one host so its identity guard sees every copy.")

    def take_up(self, request: int) -> Taken | None:
        from .preview_idle import has_room, preview_start

        with self.transaction() as env:
            starts = preview_start(records(env, MoveRequest).browse(request))
        if self.server is None or not starts:
            return self.start_attempt(request)
        # One start is weighed at a time. The next one finds this one at work.
        with self.turn("preview room", self.server[0].address) as held:
            if held and has_room(self, *self.server, request):
                return self.start_attempt(request)
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            if row.stands == Stands.WAITING:
                self.wait_on_routine_move(row, datetime.now(UTC).replace(tzinfo=None), ROOM_WAIT, "Launchplane")
        return None

    def start_attempt(self, request: int) -> Taken | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            if self.passes_over(row):
                return None
            waiting_for = None
            if row.agent_move and row.stands == Stands.WAITING and row.work != Work.CHECK:
                product: ProductRecord = row["product_id"]
                if self.shares_testing(str(row.lane)):
                    lock_testing_admission(env, product)
                    waiting_for = routine_move_wait(env, product, current=row)
            lock_requests(row)
            now = datetime.now(UTC).replace(tzinfo=None)
            unready = row.stands not in (Stands.WORKING, Stands.WAITING) or not self.ready_for_turn(row, now)
            if unready or row in self.held_back_after_crashes(env, now):
                return None
            again = row.stands == "working"
            if not again and self.waits_to_release(row, now):
                return None
            if not again and row.agent_move:
                if waiting_for:
                    self.wait_on_routine_move(row, now, *waiting_for)
                    return None
                row.write({"error": False, "waiting_for": False, "waiting_since": False, "wait_error_digest": False})
            history: AttemptRecord = row["attempt_ids"]
            history.filtered(lambda a: not a.ended).write(
                {"ended": "interrupted", "ended_at": datetime.now(UTC).replace(tzinfo=None)}
            )
            # A crashed try can be weighed only once it is over.
            if again and is_late(row, now):
                return None
            waiting = CLEAR_RELEASE_WINDOW if waits_for_release_window(row) or waits_for_room(row) else {}
            row.write({"stands": "working", "retry_at": False} | waiting)
            attempt = records(env, AttemptRecord).create({"request_id": request})
            return Taken(attempt["id"], again)

    def waits_to_release(self, row: MoveRequest, now: datetime) -> bool:
        try:
            return self.wait_for_release_hold(row, now) or self.wait_for_release_time(row, now)
        except Refused as error:
            self.wait_for_administrator(row, str(error))
            return True

    def passes_over(self, row: MoveRequest) -> bool:
        try:
            return (
                is_own_production(row.product, row.lane)
                or another_production_request_goes_first(row)
                or self.end_overtaken_check(row)
            )
        except ProductError as error:
            self.wait_for_administrator(row, str(error))
            return True

    @staticmethod
    def wait_for_administrator(row: MoveRequest, why: str) -> None:
        retry = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN)
        row.write({"error": why, "retry_at": retry, "waiting_for": "Control administrator"})

    # Testing or production moved on while this check waited, so there is nothing left for it to answer.
    @classmethod
    def end_overtaken_check(cls, row: MoveRequest) -> bool:
        if row.work != Work.CHECK:
            return False
        lock_requests(row)
        if row.stands != Stands.WAITING:
            return False
        product: ProductRecord = row["product_id"]
        wanted = version_to_check(product, cls.description(product))
        testing = testing_switch(product)
        build = (wanted and wanted[0]) if automatic_request(row) else testing.build or row.build
        if build == row.build:
            return False
        row.record_end(Stands.REPLACED, {"replaced_by_id": testing.id if testing.build != row.build else False})
        return True

    @staticmethod
    def wait_for_release_hold(row: MoveRequest, now: datetime) -> bool:
        if (
            row.lane != "production"
            or not (row["release_review_id"] or row["rollback_to_id"] or row["settings_source_id"])
            or row["hotfix_hold_revision"]
            or not (row["product_id"].releases_held or RequestStore.is_archived_release(row))
            or RequestStore.owns_closed_site(row)
        ):
            return False
        row.write(
            {
                "error": RELEASE_HELD,
                "waiting_for": "Control administrator",
                "waiting_since": row.waiting_since or now,
                "wait_error_digest": wait_fingerprint(RELEASE_HELD),
                "retry_at": now + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN),
            }
        )
        return True

    @staticmethod
    def wait_for_release_time(row: MoveRequest, now: datetime) -> bool:
        at = row.release_at
        if row.lane != "production" or not at or at <= now:
            return False
        row.write(
            {
                "error": f"The release goes live at {at:%Y-%m-%d %H:%M} UTC.",
                "waiting_for": "Release window",
                "waiting_since": row.waiting_since or now,
                "retry_at": at,
            }
        )
        return True

    @staticmethod
    def wait_on_routine_move(row: MoveRequest, now: datetime, reason: str, actor: str) -> None:
        row.write(
            {
                "error": reason,
                "wait_error_digest": wait_fingerprint(reason),
                "waiting_since": row.waiting_since or now,
                "waiting_for": actor,
                "retry_at": now + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN),
            }
        )

    @contextmanager
    def open_attempt(self, attempt: int, *, release_lock: bool = False, release_commit: bool = False) -> Generator[AttemptRecord]:
        with self.transaction() as env:
            row = records(env, AttemptRecord).browse(attempt)
            request: MoveRequest = row["request_id"]
            if release_lock or (
                release_commit
                and request.lane == "production"
                and (
                    self.is_first_live_release(request)
                    or request["release_review_id"].temporary_hotfix
                    or request["settings_source_id"]
                )
            ):
                review_lock(request["product_id"])
                lock_lane(env, str(request.product), str(request.lane))
            lock_requests(row["request_id"])
            row.invalidate_recordset()
            if row.ended or row["request_id"].stands in ENDED:
                raise Interrupted(f"Attempt {attempt} has ended. Its worker must stop.")
            yield row

    def leave_open(
        self, attempt: int, why: str, *, needs_operator: bool = False, waiting_for: str | None = None, park_committed: bool = False
    ) -> None:
        with self.open_attempt(attempt) as row:
            row.write({"ended": "unfinished", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
            request = row["request_id"]
            error = self.gate.clean(why)
            now = datetime.now(UTC).replace(tzinfo=None)
            since = request.waiting_since if request.error == error and request.waiting_since else now
            if waiting_for and works_on_a_copy(str(request.work)):
                self.wait_for_copy(request, now)
            retry: datetime | Literal[False] = now + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN)
            if park_committed:
                request.release_verdict = Verdict.COMMITTED
                park_committed = needs_operator = committed_release(request)
            if park_committed or (needs_operator and (request.work == Work.RESTART or error == PREVIOUS_RESTART_EXHAUSTED)):
                retry, waiting_for = False, "Director"
            elif needs_operator and isinstance(error, str) and failed_to_reopen(request, reason=error):
                after_start = isinstance(request.cancel_asked_at, datetime) and request.cancel_asked_at > row["create_date"]
                retry, waiting_for = False, None if after_start else "Director"
            request.write(
                {
                    "error": error,
                    "wait_error_digest": wait_fingerprint(error) if isinstance(error, str) else False,
                    "waiting_since": since,
                    "needs_operator": needs_operator,
                    "waiting_for": waiting_for,
                    "retry_at": retry,
                }
            )

    @staticmethod
    def wait_for_copy(request: MoveRequest, now: datetime) -> None:
        if request.cancel_asked_at:
            request.record_end(Stands.CANCELLED, {"answer": PutBack().model_dump()}, at=now)
            return
        queued = request.search(
            [
                ("product", "=", request.product),
                ("lane", "=", request.lane),
                ("work", "=", request.work),
                ("stands", "=", "waiting"),
            ],
            limit=1,
        )
        if queued:
            request.record_end(Stands.REPLACED, {"replaced_by_id": queued.id}, at=now)
            return
        request.stands = Stands.WAITING

    def refresh_hold(self, generation: str) -> bool:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            return bool(self.refresh_lane(row["lane_id"]).hold_since)

    @staticmethod
    def refresh_lane(lane: LaneRegistration) -> LaneRegistration:
        if not lane:
            raise Stopped("The testing registration is gone. Request a new refresh on the current lane.")
        return lane

    def backup_may_have_closed_production(self, request: Request) -> bool:
        kept = self.read(request.id)
        if kept is None:
            return False
        address = web_address_of(request.product, "production")
        last = next(
            (line for line in reversed(kept.events) if line.action and line.action.web_address == address),
            None,
        )
        return last is not None and (
            last.action is None
            or last.action.to == BACK_SOON
            or last.outcome is None
            or not (last.outcome.made or last.outcome.already or last.outcome.read_back_at)
        )

    def set_settings(
        self, name: str, lane_name: str, changes: dict[str, JsonValue], *, actor: int | None = None
    ) -> dict[str, object]:
        self.gate.refuse(changes)
        with self.transaction() as env:
            product = self.registration(env, name, actor=actor)
            lock_lane(env, name, lane_name)
            lanes = records(env, LaneRegistration)
            lane = lanes.search([("product_id", "=", product.id), ("name", "=", lane_name)], limit=1)
            if not self.matches_host(assigned_host(product, lane_name)["id"]):
                raise Refused("The lane's host changed while checking its settings. Retry the change.")
            settings: dict[str, object] = lane["settings"] or {}
            actual = {key: value for key, value in (settings | changes).items() if value is not None}
            description = self.description(product)
            if (
                lane_name == "production"
                and product.production_use == LIVE
                and description.odoo
                and changes.get(SIZE_SETTING) is not None
            ):
                reason = "Use the site's Restart action to change web workers and memory now."
                raise ProductError(reason)
            if lane_name != "production":
                description = description.with_testing_settings(actual)
            description.with_lane_size(actual)
            if lane:
                values: dict[str, object] = {"settings": actual}
                if lane.placement_only:
                    values["placement_only"] = False
                lane.write(values)
            else:
                lanes.create({"product_id": product.id, "name": lane_name, "host_id": self.host_id or False, "settings": actual})
            return actual

    @contextmanager
    def before_refresh_switch(self, lane_id: int | None) -> Generator[tuple[bool, dict[str, object]]]:
        with self.transaction() as env:
            env.cr.execute("SELECT id FROM launchplane_lane_registration WHERE id = %s FOR UPDATE", [lane_id])  # pyright: ignore[reportUnknownMemberType]
            lane = self.refresh_lane(records(env, LaneRegistration).browse(lane_id or ()).exists())
            settings: dict[str, object] = lane["settings"] or {}
            yield bool(lane.hold_since), settings

    def live_since(self, registration: int) -> datetime | None:
        with self.transaction() as env:
            return live_since(records(env, ProductRecord).browse(registration))

    def record_replica(self, product: int, snapshot: Snapshot) -> None:
        with self.transaction() as env:
            backups = records(env, Backup)
            if not self.backup_record(backups, product, snapshot):
                backups.create(receipt(product, snapshot))

    def restore_failed(self, product: int, snapshot: Snapshot) -> bool:
        with self.transaction() as env:
            return bool(self.backup_record(records(env, Backup), product, snapshot).restore_failed)

    def replica_to_recheck(self, product: int, found: list[Snapshot], asked_at: datetime) -> Snapshot | None:
        with self.transaction() as env:
            backups = records(env, Backup)
            cutoff = asked_at.astimezone(UTC).replace(tzinfo=None)
            for replica in found:
                if not replica.received or replica.needs_refresh_at(asked_at):
                    continue
                row = self.backup_record(backups, product, replica)
                if (
                    row.restore_failed
                    and row.checked_at
                    and row.checked_at < cutoff
                    and BackupFacts.model_validate(row["facts"]) == replica.facts
                ):
                    return replica
        return None

    @staticmethod
    def backup_record(backups: Backup, product: int, snapshot: Snapshot) -> Backup:
        return backups.search(
            [("product_id", "=", product), ("snapshot", "=", snapshot.name), ("guid", "=", snapshot.guid)],
            limit=1,
        )

    def eligible_replica(self, product: int, found: list[Snapshot]) -> Snapshot | None:
        verified = self.verified_replicas(product, found)
        return verified[0].snapshot if verified else None

    def verified_replicas(self, product: int, found: list[Snapshot]) -> list[VerifiedBackup]:
        with self.transaction() as env:
            return verified_backups(records(env, Backup).search([("product_id", "=", product)]), found)

    def checked_replica(
        self,
        product: int,
        snapshot: Snapshot,
        problem: str | None = None,
        *,
        restore_failed: bool = False,
    ) -> None:
        with self.transaction() as env:
            self.backup_record(records(env, Backup), product, snapshot).write(
                {
                    "replica_problem": problem or False,
                    "restore_failed": restore_failed,
                    "checked_at": datetime.now(UTC).replace(tzinfo=None),
                }
            )

    def record_pass(self, request: Request, snapshot: Snapshot, settings: str | None) -> None:
        if request.product_id is None or not settings:
            raise Stopped("The version, its backup and Testing's settings could not all be identified for this check.")
        self.checked_replica(request.product_id, snapshot)
        with self.transaction() as env:
            backup = self.backup_record(records(env, Backup), request.product_id, snapshot)
            records(env, MoveRequest).browse(request.id).write({"passed_backup_id": backup.id, "passed_settings": settings})

    def tested_backup(self, registration: int, testing: RunningInstance, production: RunningInstance) -> tuple[Snapshot, str] | None:
        settings = self.product_on_testing(str(testing.generation))
        with self.transaction() as env:
            product = records(env, ProductRecord).browse(registration)
            passed = passed_check(product, str(testing.build), settings, production)
            return (passed[1], str(passed[0].passed_settings)) if passed else None

    def can_use_replica(self, product: int, snapshot: Snapshot) -> bool:
        with self.transaction() as env:
            row = self.backup_record(records(env, Backup), product, snapshot)
            return bool(verified_backups(row, [snapshot]))

    def note(self, attempt: int, did: str, error: str | None) -> None:
        with self.open_attempt(attempt) as row:
            records(row.env, EventRecord).create(
                {"attempt_id": row.id, "did": self.gate.clean(did), "error": self.gate.clean(error)}
            )

    def observe_pause(self, attempt: int, paused: bool, at: datetime) -> None:
        with self.open_attempt(attempt) as row:
            move: MoveRequest = row["request_id"]
            started = move.release_pause_observed_at
            when = at.astimezone(UTC).replace(tzinfo=None)
            if paused and not started:
                move["release_pause_observed_at"] = when
            elif not paused and isinstance(started, datetime):
                seconds = ceil((when - started).total_seconds())
                move.write(
                    {
                        "release_pause_observed_at": False,
                        "release_pause_seconds": max(move.release_pause_seconds, seconds),
                    }
                )

    def about_to(self, attempt: int, did: str, action: Sent | Command) -> int:
        with self.open_attempt(attempt) as row:
            event = records(row.env, EventRecord).create(
                {
                    "attempt_id": row.id,
                    "did": self.gate.clean(did),
                    "action": self.gate.clean(action.model_dump(mode="json")),
                }
            )
            return event["id"]

    def complete(self, attempt: int, line: int, outcome: Reply, error: str | None = None) -> None:
        with self.open_attempt(attempt) as row:
            event = records(row.env, EventRecord).browse(line)
            if event["attempt_id"]["request_id"] != row["request_id"]:
                raise Interrupted("The host command belongs to another request.")
            # noinspection PyUnnecessaryCast
            previous = cast(dict[str, JsonValue], event["outcome"] or {})
            event.write(
                {
                    "outcome": self.gate.clean(previous | outcome.model_dump(mode="json", exclude_unset=True)),
                    "error": self.gate.clean(error) or event.error,
                }
            )

    def end(
        self, attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> bool:
        from .event_intake import revisit_preview_source
        from .release_reviews import plan_opening, save_opening, tell_hotfix_client

        build = (answer or {}).get("build")
        opening = plan_opening(self, attempt, build, decided) if stands == Stands.DONE and isinstance(build, str) else None
        with self.open_attempt(attempt, release_lock=opening is not None, release_commit=decided == Verdict.COMMITTED) as row:
            request: MoveRequest = row["request_id"]
            if (
                Work(request.work).switches_route
                and request.cancel_asked_at
                and decided not in (Verdict.COMMITTED, Verdict.ABANDONED)
            ):
                return False
            now = datetime.now(UTC).replace(tzinfo=None)
            row.write({"ended": stands.value, "ended_at": now})
            request.record_end(
                stands,
                {
                    "answer": self.gate.clean(answer),
                    "error": self.gate.clean(error),
                    "release_verdict": decided.value if Work(request.work).switches_route and decided else None,
                },
                at=now,
            )
            if opening is not None:
                save_opening(request, opening, self)
            if stands == Stands.DONE and decided == Verdict.COMMITTED:
                if request["settings_source_id"]:
                    lane: LaneRegistration = request["lane_id"]
                    description = product_description(request["accepted_description"])
                    selected = (
                        {"bot_settings": description.bot_settings}
                        if description.single_instance
                        else {"odoo_bundle": description.odoo_bundle}
                    )
                    lane["settings"] = (lane["settings"] or {}) | selected
                tell_hotfix_client(request)
                self.mark_first_live_release(request)
            if stands == Stands.DONE and request.work == Work.END_MAINTENANCE:
                revisit_preview_source(request)
            if stands == Stands.FAILED and decided == Verdict.NONE and answer:
                self.retry_interrupted_release(request, answer)
            return True

    @staticmethod
    def is_first_live_release(request: MoveRequest) -> bool:
        return bool(request.lane == "production" and request["release_review_id"].production_use == FIRST_LIVE_RELEASE)

    @classmethod
    def mark_first_live_release(cls, request: MoveRequest) -> None:
        product = request["product_id"]
        if cls.is_first_live_release(request) and product["production_use"] == FIRST_LIVE_RELEASE:
            product.write({"production_use": LIVE})

    @staticmethod
    def retry_interrupted_release(request: MoveRequest, answer: dict[str, Any]) -> None:
        reason = str(answer.get("error") or "")
        if (
            not (request["release_review_id"] or request["rollback_to_id"])
            or request["release_retry"]
            or request["hotfix_hold_revision"]
            or answer.get("outcome") != Outcome.NOT_UPDATED
            or not request.release_original
            or answer.get("container_receiving_visitors") != request.release_original
            or not reason.startswith(NOT_FINISHED)
        ):
            return
        lock_lane(request.env, str(request.product), "production")
        RequestStore.replace_release(request)

    @staticmethod
    def replace_release(request: MoveRequest) -> MoveRequest:
        names = (
            "product",
            "lane",
            "work",
            "build",
            "asked_by",
            "accepted_build",
            "accepted_testing_settings",
            "invited_at",
            "accepted_description",
        )
        links = (
            "product_id",
            "lane_id",
            "host_id",
            "asked_by_id",
            "accepted_backup_id",
            "release_review_id",
            "release_client_id",
            "rollback_of_id",
            "rollback_to_id",
        )
        values = {name: request[name] for name in names} | {name: request[name].id or False for name in links}
        if request["rollback_to_id"] and (host := production_backup_host(request["product_id"])):
            values["host_id"] = host.id
        row = request.create(values | {"release_retry": True})
        request.replaced_by_id = row
        return row

    def cancel(self, request: int, by: int, *, unless_started: bool = False) -> Request | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            actor = env(user=by, su=False)
            if not row or (is_seat(actor) and not can_work_on(actor, row["product_id"].id)):
                return None
            lock_requests(row)
            waits = row.stands == Stands.WAITING and (row.lane == "testing" or is_planned(row))
            if not unless_started or waits or is_unopened_release(row):
                self.cancel_locked(row, by)
            return as_request(row)

    def cancel_locked(self, row: MoveRequest, by: int) -> None:
        if row.stands in ENDED:
            return
        parked = row.needs_operator and failed_to_reopen(row)
        if row.cancel_asked_at:
            if parked and (row.waiting_for == "Director" or row.retry_at):
                row.write({"waiting_for": False, "retry_at": False})
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        values: dict[str, Any] = {
            "cancel_asked_at": now,
            "cancel_asked_by_id": by,
            "cancel_asked_by": self.gate.clean(actor_label(row.env, by)),
            "retry_at": False,
        }
        if parked:
            values["waiting_for"] = False
        if row.stands == Stands.WAITING:
            row.record_end(Stands.CANCELLED, values | {"answer": PutBack().model_dump()}, at=now)
        else:
            row.write(values)

    def cancel_asked(self, request: int) -> bool:
        with self.transaction() as env:
            return bool(records(env, MoveRequest).browse(request).cancel_asked_at)

    def refuse_cancel(self, request: int, why: str) -> None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            if not row.cancel_refused:
                row.write({"cancel_refused": self.gate.clean(why)})

    def give_up(self, request: int, last: int) -> Request | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            attempts: AttemptRecord = row["attempt_ids"]
            if row.stands != "working" or row.cancel_asked_at or attempts[-1:].id != last:
                return None
            unfinished = attempts.filtered(lambda attempt: not attempt.ended)
            if unfinished - attempts[-1:]:
                return None
            now = datetime.now(UTC).replace(tzinfo=None)
            unfinished.write({"ended": "interrupted", "ended_at": now})
            row.record_end(Stands.FAILED, {"error": GIVEN_UP}, at=now)
            return as_request(row)
