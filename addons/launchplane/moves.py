import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http import HTTPStatus
from urllib.parse import urlsplit
from uuid import uuid4

from docker.errors import DockerException
from odoo import api, fields, http
from odoo.exceptions import AccessError
from pydantic import BaseModel

from launchplane.act import ROUTES_ONLY, Cancelled, Lanes, Scope, Stopped
from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import RELEASES_ITSELF, is_control
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, NotABuild
from launchplane.instance import BACK_SOON, BOT_SETTINGS_NAME, TEST_COPY_ONLY, Unread, Verdict, is_test_copy, web_address_of
from launchplane.judge import Shown, Work, is_loaded_as_written, judge
from launchplane.legacy_import import DIGEST
from launchplane.product import Product, ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import (
    RELEASE_HELD,
    Asked,
    CarriesASecret,
    Gate,
    Kept,
    RecordError,
    Refused,
    Stands,
    key_digest,
    why_not_cancelled,
)
from launchplane.secret_boundary import JsonValue
from launchplane.sizing import SIZE_SETTING
from launchplane.telling import Witness
from launchplane.worker import carried_out, failed_bot_restarts

from .backup_work import committed_release, failed_to_reopen, release_can_retry, rollback_can_retry
from .backups import ReleaseInvitation
from .boundary import history_for_request, process_secrets, read_admission_gate
from .controllers import bearer_get, bearer_post, current, has_browser_session, json_response
from .description import product_description
from .hosts import Host, default_host, host_connection, lane_host
from .operations import forward_operation
from .people import can_hold_testing, can_operate, can_work_on, is_director
from .release_time import suggested_time
from .reports import Product as ProductRecord
from .reports import product_named
from .requests import (
    LANE_WORK,
    MoveRequest,
    is_disposable_copy_operation,
    is_routine_lane,
    is_unopened_release,
    records,
    release_bound,
    with_history,
)
from .reviews import ReleaseReview, review_lock
from .self_move import BedLanes
from .store import (
    PreviewMoveNeedsWake,
    RequestStore,
    agreed_replacement,
    is_host_control_request,
    lock_lane,
    lock_requests,
    set_testing_hold,
    try_lane_turn,
    waits_for_release_window,
)

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")


def error_response(message: str, status: HTTPStatus) -> http.Response:
    return json_response({"error": message}, status)


def request_host(row: MoveRequest) -> Host | None:
    record = row.sudo()
    assigned = record["host_id"] or record["lane_id"]["host_id"]
    return host_connection(assigned) if assigned else default_host(row.env)


@contextmanager
def execution(env: api.Environment, target: Host | None) -> Generator[tuple[ContainerHost, RequestStore, Lanes]]:
    registry = env.registry
    if target is None:
        raise ProductError("This lane has no attached host.")
    env.cr.rollback()
    host = target.connect(process_secrets)
    with closing(host.client):
        store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
        yield host, store, BedLanes(host, TraefikProxy(host, attached_address=None if target.is_default else target.address), store)


def answer(body: BaseModel, status: HTTPStatus) -> http.Response:
    return json_response(body.model_dump(mode="json"), status)


def located(body: BaseModel, number: int, status: HTTPStatus = HTTPStatus.ACCEPTED) -> http.Response:
    response = answer(body, status)
    response.headers["Location"] = f"/requests/{number}"  # pyright: ignore[reportUnknownMemberType]
    return response


def observing_only(why: str, kept: Kept, *, cancelled: bool = False) -> Witness:
    def stop(*_args: str) -> None:
        raise Stopped(why)

    return Witness(
        generation=kept.generation, attempt=kept.attempts[-1].id, hold=stop, cancel_asked=lambda: cancelled, refuse_cancel=stop
    )


def unchanged(lanes: Lanes, kept: Kept, *, cancelled: bool = False) -> bool:
    try:
        result = carried_out(
            lanes, kept, kept.attempts[-1].id, observing_only("The lane is part way through the request.", kept, cancelled=cancelled)
        )
        return not result.logins_not_read
    except Cancelled as error:
        return not error.put_back.logins_not_read
    except ProductError, Stopped:
        return False


def give_up_request(store: RequestStore, lanes: Lanes, number: int, kept: Kept | None) -> http.Response:
    if kept is None:
        return error_response(f"No request {number} exists.", HTTPStatus.NOT_FOUND)
    if kept.stands != Stands.WORKING or kept.cancel_asked_at or is_control(kept.product, kept.lane):
        return error_response("Only an unfinished lane operation without a cancel can be given up.", HTTPStatus.CONFLICT)
    lane = (kept.product, kept.lane)
    with store.turn(*lane) as held:
        if not held or not kept.attempts:
            return error_response("The executor is still working on this request.", HTTPStatus.SERVICE_UNAVAILABLE)
        last = kept.attempts[-1]
        reason = "The proxy is stopped. Giving up cannot start it."
        verdict = lanes.fence(*lane, kept.generation, last.id, observing_only(reason, kept)).verdict
        if verdict != Verdict.NONE:
            return error_response(f"The gate already decided {verdict}.", HTTPStatus.CONFLICT)
        if not can_leave_lane(lanes, kept):
            return error_response(
                "The lane is part way through the request or its state could not be confirmed.", HTTPStatus.SERVICE_UNAVAILABLE
            )
        if held() and (result := store.give_up(number, last.id)):
            return answer(result, HTTPStatus.OK)
    return error_response("The request changed while its lane was being read.", HTTPStatus.SERVICE_UNAVAILABLE)


def can_leave_lane(lanes: Lanes, kept: Kept) -> bool:
    if unchanged(lanes, kept):
        return True
    if not kept.work.switches_route:
        return unchanged(lanes, kept, cancelled=True)
    lane = lanes.read(Scope(lane=(kept.product, kept.lane), storage=False)).lane(kept.product, kept.lane)
    if not lane.route.proxy_runs or isinstance(lane.route.file, Unread):
        return False
    judged = judge(lane, Product(), None)
    return not (BACK_SOON in lane.route.names or judged.left_by(kept.generation) or judged.shown_as(Shown.CONFLICTING, Shown.UNREAD))


def names_build(build: str | None, run: int | None) -> bool:
    return (isinstance(build, str) and bool(build) and run is None) or (build is None and type(run) is int and run > 0)


# Nobody picked a time through the API, so a busy site's release waits for the night.
def unpicked_time(env: api.Environment, name: str) -> datetime | None:
    product = product_named(env(su=True), name)
    at = suggested_time(product, datetime.now(UTC)) if product else None
    return at.replace(tzinfo=UTC) if at else None


def replay_release(env: api.Environment, asked: Asked, key: str) -> http.Response | None:
    if not asked.release_changes:
        return None
    product = RequestStore.registration(env, asked.product).sudo()
    previous = RequestStore.replay(env(su=True), key_digest(key), asked, product, env.uid)
    if previous is None:
        return None
    row = records(env, MoveRequest).browse(previous.id)
    row.check_access("read")
    response = json_response(history_for_request(row, previous.model_dump(mode="json")), HTTPStatus.ACCEPTED)
    response.headers["Location"] = f"/requests/{previous.id}"  # pyright: ignore[reportUnknownMemberType]
    return response


def lane_refusal(asked: Asked) -> str | None:
    if is_test_copy():
        return TEST_COPY_ONLY
    return RELEASES_ITSELF if is_control(asked.product, asked.lane) else None


def admit_request(env: api.Environment, asked: Asked, key: str, *, shown_build: str | None = None) -> http.Response:
    if not can_operate(env):
        return error_response("An operator is required to move this lane.", HTTPStatus.FORBIDDEN)
    if not can_work_on(env, asked.product):
        return error_response("No visible product has this name.", HTTPStatus.NOT_FOUND)
    if refusal := lane_refusal(asked):
        return error_response(refusal, HTTPStatus.FORBIDDEN)
    if not SLUG.fullmatch(asked.product) or not SLUG.fullmatch(asked.lane):
        return error_response("Name a valid product and lane.", HTTPStatus.UNPROCESSABLE_CONTENT)
    if asked.lane == "production" and asked.work == Work.RETIRE and asked.delete_data_set is None:
        return admit_allowed_request(env, asked, key)
    if not env.is_admin() and asked.work is not Work.MOVE and not is_disposable_copy_operation(asked.work, asked.lane):
        return error_response("Only the administrator can operate this lane.", HTTPStatus.FORBIDDEN)
    if not env.is_admin() and asked.work is Work.REFRESH and asked.override_reason:
        return error_response("An administrator is required to refresh over a testing hold.", HTTPStatus.FORBIDDEN)
    if asked.lane == "production":
        if asked.work is Work.END_MAINTENANCE:
            return error_response("Reopen production through the gated release recovery.", HTTPStatus.FORBIDDEN)
        return error_response("Production needs an accepted release.", HTTPStatus.FORBIDDEN)
    return admit_allowed_request(env, asked, key, shown_build=shown_build)


def admit_allowed_request(env: api.Environment, asked: Asked, key: str, *, shown_build: str | None = None) -> http.Response:
    actor = env.user["id"]
    try:
        asked, release_scope = name_release_request(env, asked)
        if previous := replay_release(env, asked, key):
            return previous
        agent = not env.is_admin()
        if agent and asked.run is not None and release_scope is None and not is_routine_lane(asked.lane):
            return error_response("An agent can admit a publishing run only to testing or a numbered preview.", HTTPStatus.FORBIDDEN)
        target = lane_host(env, asked.product, asked.lane)
        if target is None:
            raise ProductError("This lane has no attached host.")
        gate = read_admission_gate(env, asked.product, asked.lane, target, release=asked.release_changes is not None)
        env.cr.rollback()
        store = RequestStore(env.registry, gate, host_id=target.id, default=target.is_default)
        try:
            admitted = store.admit(asked, actor, key, release_scope=release_scope, agent=agent, shown_build=shown_build)
        except PreviewMoveNeedsWake as paused:
            from .preview_idle import queue_wake

            product = records(env, ProductRecord).browse(paused.product_id)
            waking = queue_wake(env, product, asked.lane)
            reason = str(paused) if waking else "The preview could not start waking. Retry after the current preview work."
            return json_response({"error": reason, "next_actor": "Preview worker"}, HTTPStatus.CONFLICT)
        from .release_reviews import project_review_answer

        admitted = admitted.model_copy(update={"answer": gate.clean(project_review_answer(env, admitted.id, admitted.answer))})
        return located(admitted, admitted.id)
    except Refused as error:
        return error_response(str(error), HTTPStatus.CONFLICT)
    except (CarriesASecret, NotABuild, ProductError) as error:
        return error_response(str(error), HTTPStatus.UNPROCESSABLE_CONTENT)
    except GitHostError as error:
        return error_response(str(error), HTTPStatus.SERVICE_UNAVAILABLE)
    except RecordError, ContainerHostError, DockerException, OSError:
        return error_response("Could not confirm the request. Retry with the same key.", HTTPStatus.SERVICE_UNAVAILABLE)


def name_release_request(env: api.Environment, asked: Asked) -> tuple[Asked, tuple[int, int] | None]:
    if asked.release_changes is None and asked.release_source is None:
        return asked, None
    from .release_reviews import valid_release_notes

    if (
        asked.work is not Work.MOVE
        or asked.lane != "testing"
        or not asked.release_changes
        or not valid_release_notes(asked.release_changes)
    ):
        raise ProductError("A release request needs plain-text changes on its testing move.")
    if asked.release_source is not None:
        try:
            link = urlsplit(asked.release_source)
        except ValueError as error:
            raise ProductError("Supply a valid link to the request.") from error
        if link.scheme not in ("http", "https") or not link.hostname or link.username is not None or link.password is not None:
            raise ProductError("Use an HTTP or HTTPS request link without sign-in details.")
    product = RequestStore.registration(env, asked.product).sudo()
    client = product["client_id"]
    if not client:
        raise ProductError("Set the product's Client before opening a release request.")
    return asked, (product.ids[0], client.ids[0])


def release_work(
    source: ReleaseReview | MoveRequest, *, lock: bool = False, lanes: tuple[str, ...] = ("testing", "production")
) -> MoveRequest:
    unfinished = [
        ("product", "=", source["product_id"]["name"]),
        ("lane", "in", lanes),
        ("stands", "in", [Stands.WORKING.value, Stands.WAITING.value]),
    ]
    pending = records(source.env, MoveRequest).search(fields.Domain(unfinished) & LANE_WORK)
    if lock and pending:
        lock_requests(pending)
    return pending.filtered(lambda row: row.stands in (Stands.WORKING, Stands.WAITING))


# A check leaves Testing and production alone, so it never holds up a release or a hotfix.
def review_work(review: ReleaseReview, *, lock: bool = False) -> MoveRequest:
    pending = release_work(review, lock=lock).filtered(lambda row: row.work != Work.CHECK)
    queued = pending.filtered(lambda row: row.lane == "testing" and row.stands == Stands.WAITING and not row["attempt_ids"])
    return pending - queued.filtered(lambda row: row.agent_move and not release_bound(row))


def release_blocker(pending: MoveRequest, build: str) -> MoveRequest:
    return pending.filtered(
        lambda row: (
            not (
                row.release_backup_reopened
                and not row.release_switch_sent
                and row.build != build
                and (row["release_review_id"] or row["rollback_to_id"])
            )
        )
    )[:1]


def can_park_held_release(row: MoveRequest) -> bool:
    attempt = row["attempt_ids"][-1:]
    parked_attempt = attempt["saved_ended"] == "unfinished" and row.error == RELEASE_HELD
    return bool(
        row.lane == "production"
        and row["release_review_id"]
        and not row["release_review_id"].temporary_hotfix
        and not row.cancel_asked_at
        and not row.release_switch_sent
        and not row["release_backup_task"]
        and (row.stands == Stands.WAITING or parked_attempt)
        and not row["attempt_ids"]["event_ids"].filtered("saved_action")
    )


def keep_held_releases(pending: MoveRequest) -> MoveRequest:
    held = pending.filtered(can_park_held_release)
    held.filtered(lambda row: row.stands == Stands.WORKING).write({"stands": Stands.WAITING, "release_original": False})
    return pending - held


def admit_accepted(
    store: RequestStore,
    review: ReleaseReview,
    proof: ReleaseInvitation,
    actor: int,
    *,
    asked: MoveRequest | None = None,
    release_at: datetime | None = None,
    replaces: int | None = None,
    hold_revision: str = "",
    closed_handover: bool = False,
) -> MoveRequest:
    pending = review_work(review, lock=True)
    if hold_revision:
        if blocker := keep_held_releases(pending)[:1]:
            raise Refused(f"Request {blocker.id} is still waiting or working. Check it before starting the hotfix.")
        return store.keep_accepted(review, proof, actor, hold_revision=hold_revision)

    blockers = pending.filtered(lambda row: not waits_for_release_window(row)) if review.temporary_hotfix else pending
    parked = pending.filtered(lambda row: closed_handover and row.stands == Stands.WAITING and can_park_held_release(row))
    if release_blocker(blockers - parked - agreed_replacement(pending, replaces), proof.build):
        raise Refused("An operation is already waiting or working on testing or production.")
    pending.record_end(Stands.REPLACED)
    pending.flush_recordset(["stands"])
    replacement = store.keep_accepted(review, proof, actor, asked=asked, release_at=release_at)
    pending.replaced_by_id = replacement
    return replacement


def operator_request(env: api.Environment, number: int) -> MoveRequest:
    model = records(env, MoveRequest)
    row = model.search([("id", "=", number)], limit=1)
    return row if row and can_work_on(env, row["product_id"].id or 0) else model.browse()


def owns_disposable_request(env: api.Environment, row: MoveRequest) -> bool:
    return (
        is_disposable_copy_operation(str(row.work), str(row.lane))
        and not is_control(str(row.product), str(row.lane))
        and row["asked_by_id"].id == env.uid
        and not release_bound(row)
    )


def cancel_request(
    env: api.Environment,
    number: int,
    *,
    forward: bool = False,
    director_session: bool = False,
    settings_only: bool = False,
    rollback_only: bool = False,
    unless_started: bool = False,
) -> http.Response:
    if not can_operate(env):
        return error_response("An operator is required to cancel a move.", HTTPStatus.FORBIDDEN)
    visible = operator_request(env, number)
    if not visible:
        return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
    if settings_only and not visible.sudo()["settings_source_id"]:
        return error_response("Name a production settings request.", HTTPStatus.UNPROCESSABLE_CONTENT)
    if rollback_only and not visible["rollback_to_id"]:
        return error_response("Name a rollback request.", HTTPStatus.UNPROCESSABLE_CONTENT)
    if problem := cancellation_permission(env, visible, director_session=director_session):
        return error_response(problem, HTTPStatus.FORBIDDEN)
    if is_host_control_request(visible):
        return queue_control_cancel(env, visible.sudo())
    if forward:
        arguments: dict[str, JsonValue] = {"number": number}
        if unless_started:
            arguments["unless_started"] = True
        return forward_operation(env, "cancel", arguments)
    return cancel_on_host(env, visible, unless_started=unless_started)


def queue_control_cancel(env: api.Environment, row: MoveRequest) -> http.Response:
    store = RequestStore(env.registry, Gate(process_secrets), default=True)
    lock_requests(row)
    store.cancel_locked(row, env.uid)
    kept = with_history(row)
    if reason := why_not_cancelled(kept):
        return error_response(reason, HTTPStatus.CONFLICT)
    if kept.stands == Stands.CANCELLED:
        return located(kept, row.ids[0], HTTPStatus.OK)
    return error_response("Cancellation was saved. The control host has not yet confirmed the gate.", HTTPStatus.SERVICE_UNAVAILABLE)


def retry_rollback(env: api.Environment, number: int, *, director_session: bool, forward: bool = False) -> http.Response:
    from .recovery import version

    if not director_session or not is_director(env):
        return error_response("Only the Director can do this.", HTTPStatus.FORBIDDEN)
    visible = operator_request(env, number)
    if not visible:
        return error_response("Launchplane could not find the rollback.", HTTPStatus.NOT_FOUND)
    if not rollback_can_retry(visible.sudo()):
        return error_response("Nothing left to retry. Reload the page.", HTTPStatus.CONFLICT)
    if forward:
        return forward_operation(env, "cancel", {"number": number, "retry_rollback": True})
    try:
        with execution(env, request_host(visible)) as (host, store, lanes), store.transaction() as transaction:
            row = records(transaction, MoveRequest).browse(number)
            lock_requests(row)
            if not rollback_can_retry(row) or not try_lane_turn(transaction, str(row.product), str(row.lane)):
                return error_response("Nothing left to retry. Reload the page.", HTTPStatus.CONFLICT)
            address = web_address_of(str(row.product), str(row.lane))
            route = lanes.read(ROUTES_ONLY).proxy.route_of(address)
            if (
                not route.in_maintenance
                or not route.back_soon_runs
                or not is_loaded_as_written(route)
                or route.installed_by.partition(" ")[0] != row.generation
            ):
                return error_response("The site changed. Reload the page.", HTTPStatus.CONFLICT)
            label = f"the {version(row['rollback_of_id'])}"
            host.read_secrets()
            if (reason := lanes.abandon(str(row.product), str(row.lane), str(row.generation))) and not row.cancel_refused:
                row.cancel_refused = store.gate.clean(reason)
            store.cancel_locked(row, env.user["id"])
    except ContainerHostError, DockerException, ProductError, ProxyError, RecordError, OSError:
        return error_response("Couldn't start. See Details.", HTTPStatus.SERVICE_UNAVAILABLE)
    return json_response(
        {
            "request": number,
            "message": f"Launchplane will check {label} again and bring it back if it passes.",
        },
        HTTPStatus.ACCEPTED,
    )


def release_retry_refusal(store: RequestStore, row: MoveRequest) -> str | None:
    from .rollback import read_production

    if not try_lane_turn(row.env, str(row.product), str(row.lane)):
        return "Still finishing the last update. Try again in a minute."
    if row.stands != Stands.FAILED:
        return None
    if release_work(row, lanes=("production",)):
        return "The site changed. Reload the page."
    try:
        active = read_production(row.env, row["product_id"]).active
    except ContainerHostError, DockerException, ProxyError, Refused, Stopped, ProductError, RecordError, OSError:
        return "Couldn't read the site. Try again."
    if (active.generation, active.build) != (row.generation, row.build):
        return "The site changed. Reload the page."
    return store.check_release(row)


def retry_committed_release(env: api.Environment, number: int, *, director_session: bool, forward: bool = False) -> http.Response:
    if not director_session or not is_director(env):
        return error_response("Only the Director can do this.", HTTPStatus.FORBIDDEN)
    visible = operator_request(env, number)
    if not visible:
        return error_response("Launchplane could not find the release.", HTTPStatus.NOT_FOUND)
    if not committed_release(visible.sudo()):
        return error_response("Nothing left to retry. Reload the page.", HTTPStatus.CONFLICT)
    if forward:
        return forward_operation(env, "cancel", {"number": number, "retry_adoption": True})
    store = RequestStore(env.registry, Gate(process_secrets))
    with store.transaction() as transaction:
        row = records(transaction, MoveRequest).browse(number)
        review_lock(row["product_id"])
        lock_lane(transaction, str(row.product), str(row.lane))
        lock_requests(row)
        if not committed_release(row):
            return error_response("Nothing left to retry. Reload the page.", HTTPStatus.CONFLICT)
        if row.stands == Stands.DONE:
            return json_response({"request": number, "message": "The release already finished."})
        if release_can_retry(row):
            if refusal := release_retry_refusal(store, row):
                return error_response(refusal, HTTPStatus.CONFLICT)
            row.write(
                {
                    "stands": Stands.WORKING,
                    "ended_at": False,
                    "answer": False,
                    "needs_operator": False,
                    "retry_at": False,
                    "waiting_for": False,
                    "error": False,
                    "wait_error_digest": False,
                }
            )
        elif row.stands != Stands.WORKING or row.needs_operator:
            return error_response("Nothing left to retry. Reload the page.", HTTPStatus.CONFLICT)
    return json_response(
        {"request": number, "message": "We'll check the public page again and finish this release if it passes."},
        HTTPStatus.ACCEPTED,
    )


ALREADY_STARTED = "It's already starting, so it wasn't cancelled."


def cancel_on_host(env: api.Environment, visible: MoveRequest, *, unless_started: bool = False) -> http.Response:
    number = visible.ids[0]
    actor = env.user["id"]
    committed = False
    try:
        with execution(env, request_host(visible)) as (host, store, lanes):
            row = store.cancel(number, actor, unless_started=unless_started)
            if row is None:
                return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
            if unless_started and row.stands in (Stands.WAITING, Stands.WORKING):
                return error_response(ALREADY_STARTED, HTTPStatus.CONFLICT)
            host.read_secrets()
            if Work(row.work).switches_route and row.stands == Stands.WORKING and not row.cancel_refused:
                reason = lanes.abandon(row.product, row.lane, row.generation)
                if reason:
                    store.refuse_cancel(row.id, reason)
            kept = store.read(number)
            if kept is None:
                raise RecordError(f"Could not confirm the status of request {number}.")
            if kept.rollback_to_id and kept.cancel_refused:
                committed = lanes.gate().verdict(web_address_of(row.product, row.lane), row.generation).verdict == Verdict.COMMITTED
    except ContainerHostError, DockerException, ProductError, ProxyError, RecordError, OSError:
        return error_response("Could not confirm the cancellation. Read the request and retry.", HTTPStatus.SERVICE_UNAVAILABLE)
    if reason := why_not_cancelled(kept):
        if kept.rollback_to_id and kept.cancel_refused:
            return late_rollback_cancel(visible, kept, committed=committed)
        return error_response(reason, HTTPStatus.CONFLICT)
    return located(kept, number, HTTPStatus.OK if kept.stands == Stands.CANCELLED else HTTPStatus.ACCEPTED)


def late_rollback_cancel(row: MoveRequest, kept: Kept, *, committed: bool) -> http.Response:
    from .recovery import version

    row = row.sudo()
    reason = "It already switched." if committed else "Too late to stop."
    if kept.stands == Stands.WORKING and row.needs_operator and (earlier := row["rollback_of_id"]):
        if product_description(row["accepted_description"]).single_instance and committed:
            label = version(earlier)
            reason = (
                f"Launchplane already tried to restart the {label}."
                if failed_bot_restarts(kept)
                else f"Launchplane will check whether it can restart the {label}."
            )
        elif failed_to_reopen(row):
            reason = f"Launchplane will check whether it can reopen the {version(earlier)}."
    return json_response({"error": reason, "code": "cancel_too_late"}, HTTPStatus.CONFLICT)


def cancellation_permission(env: api.Environment, row: MoveRequest, *, director_session: bool = False) -> str:
    if row["rollback_to_id"]:
        return "" if director_session and is_director(env) else "Only the Director can do this."
    if row.sudo()["settings_source_id"]:
        return "" if director_session and is_director(env) else "Only the signed-in Director can cancel production settings."
    if row.lane == "production" and row.work == Work.RETIRE:
        return (
            ""
            if env.is_admin() or row["asked_by_id"].id == env.uid
            else "Only the requesting agent or administrator can cancel retirement."
        )
    if row.lane == "production" and (
        not env.is_admin() or not (row["release_review_id"] or is_unopened_release(row) or is_host_control_request(row))
    ):
        return "Only an administrator can cancel an accepted production release."
    if not env.is_admin():
        if owns_disposable_request(env, row):
            return ""
        if row.work != Work.MOVE.value or is_control(str(row.product), str(row.lane)) or release_bound(row):
            return "Only the administrator can cancel this operation."
        if row.run and (not is_routine_lane(str(row.lane)) or row["asked_by_id"].id != env.uid):
            return "Only the administrator or the agent that requested this move can cancel it."
    return ""


def give_up_operation(env: api.Environment, number: int) -> http.Response:
    if not can_operate(env):
        return error_response("An operator is required to give up a request.", HTTPStatus.FORBIDDEN)
    row = operator_request(env, number)
    if not row:
        return error_response(f"No request {number} exists.", HTTPStatus.NOT_FOUND)
    if row.lane == "production":
        return error_response("Production needs an accepted release.", HTTPStatus.FORBIDDEN)
    if not env.is_admin() and not owns_disposable_request(env, row):
        return error_response("Only the requesting seat can give up its refresh or retirement.", HTTPStatus.FORBIDDEN)
    try:
        with execution(env, request_host(row)) as (host, store, lanes):
            host.read_secrets()
            kept = store.read(number)
            return give_up_request(store, lanes, number, kept)
    except ContainerHostError, DockerException, RecordError, ProxyError, ProductError, Stopped, OSError:
        return error_response("Could not prove the request is safe to give up.", HTTPStatus.SERVICE_UNAVAILABLE)


class Moves(http.Controller):
    @http.route(
        ["/requests/<int:number>/bot-settings/cancel", "/requests/<int:number>/odoo-settings/cancel"],
        type="http",
        auth="user",
        methods=["POST"],
        csrf=True,
    )
    def cancel_private_settings(self, number: int) -> http.Response:
        if not has_browser_session() or not is_director(current.env):
            return error_response("Only the signed-in Director can cancel production settings.", HTTPStatus.FORBIDDEN)
        return cancel_request(current.env, number, forward=True, director_session=True, settings_only=True)

    @http.route(
        "/lanes/<product>/production/bot-settings",
        type="http",
        auth="user",
        methods=["POST"],
        csrf=True,
    )
    def bot_settings(self, product: str, number: str = "", settings: str = "", **other: object) -> http.Response:
        env = current.env
        if not has_browser_session() or not is_director(env):
            return error_response("Only the signed-in Director can change production settings.", HTTPStatus.FORBIDDEN)
        key = current.httprequest.headers.get("Idempotency-Key")
        digest = key_digest(key) if key else None
        if (
            other
            or not digest
            or not SLUG.fullmatch(product)
            or product == CONTROL_PRODUCT
            or not re.fullmatch(r"[1-9][0-9]{0,9}", number)
            or not re.fullmatch(BOT_SETTINGS_NAME, settings)
        ):
            return error_response(
                "Name the serving production request and private settings and supply a key.", HTTPStatus.UNPROCESSABLE_CONTENT
            )
        try:
            host = lane_host(env, product, "production")
            if host is None:
                raise Refused("Production has no attached host.")
            gate = read_admission_gate(env, product, "production", host)
            gate.refuse(settings)
            actor = env.uid
            env.cr.rollback()
            store = RequestStore(env.registry, gate, host_id=host.id, default=host.is_default)
            row = store.admit_bot_settings(product, int(number), settings, digest, actor)
        except (Refused, ProductError, CarriesASecret) as error:
            return error_response(str(error), HTTPStatus.CONFLICT)
        except ContainerHostError, RecordError, DockerException, OSError:
            return error_response("Could not confirm the request. Retry with the same key.", HTTPStatus.SERVICE_UNAVAILABLE)
        return located(row, row.id)

    @bearer_post("/lanes/<product>/<lane>/host")
    def place_lane(self, product: str, lane: str, host: JsonValue = None, **other: JsonValue) -> http.Response:
        if other:
            return error_response("Name only the attached host.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return forward_operation(current.env, "placement", {"product": product, "lane": lane, "host": host})

    @bearer_post("/lanes/<product>/<lane>/settings")
    def settings(self, product: str, lane: str, **changes: JsonValue) -> http.Response:
        if not can_operate(current.env) or (not current.env.is_admin() and (lane != "testing" or SIZE_SETTING in changes)):
            return error_response("Only an administrator can change these lane settings.", HTTPStatus.FORBIDDEN)
        if not can_work_on(current.env, product):
            return error_response("No visible product has this name.", HTTPStatus.NOT_FOUND)
        if not SLUG.fullmatch(product) or not SLUG.fullmatch(lane) or is_control(product, lane):
            return error_response("Name a product lane.", HTTPStatus.UNPROCESSABLE_CONTENT)
        if lane == "production" and changes.keys() != {SIZE_SETTING}:
            return error_response("A production settings change needs a verified backup and private check.", HTTPStatus.FORBIDDEN)
        try:
            env = current.env
            target = lane_host(env, product, lane)
            if target is None:
                raise ProductError("This lane has no attached host.")
            gate = read_admission_gate(env, product, lane, target)
            env.cr.rollback()
            store = RequestStore(env.registry, gate, host_id=target.id, default=target.is_default)
            store.set_settings(product, lane, changes, actor=env.uid)
        except (CarriesASecret, ProductError, ValueError) as error:
            return error_response(str(error), HTTPStatus.UNPROCESSABLE_CONTENT)
        except ContainerHostError, RecordError, DockerException, OSError, Refused:
            return error_response("Could not confirm the lane's settings.", HTTPStatus.SERVICE_UNAVAILABLE)
        return json_response({"saved": True}, HTTPStatus.OK)

    @bearer_post("/lanes/<product>/testing/refresh")
    def refresh(self, product: str, override_reason: object = None, legacy_import: object = None, **other: object) -> http.Response:
        if legacy_import is not None and (not isinstance(legacy_import, str) or not re.fullmatch(DIGEST, legacy_import)):
            return error_response("Name a staged legacy capture by its receipt digest.", HTTPStatus.UNPROCESSABLE_CONTENT)
        if other or (override_reason is not None and (not isinstance(override_reason, str) or not override_reason.strip())):
            return error_response(
                "A refresh takes an optional reason for overriding a testing hold.", HTTPStatus.UNPROCESSABLE_CONTENT
            )
        return self._admit(
            Asked(
                product=product,
                lane="testing",
                work=Work.REFRESH,
                override_reason=override_reason,
                legacy_import=legacy_import,
            )
        )

    @bearer_post("/lanes/<product>/testing/hold")
    def hold_testing(self, product: str, keep: object = None, **other: object) -> http.Response:
        if other or not isinstance(keep, bool):
            return error_response("Say whether testing should keep its current data.", HTTPStatus.UNPROCESSABLE_CONTENT)
        if not can_hold_testing(current.env, keep=keep):
            message = "Only staff can set a testing hold." if keep else "This account cannot clear a testing hold."
            return error_response(message, HTTPStatus.FORBIDDEN)
        if not SLUG.fullmatch(product) or is_control(product, "testing"):
            return error_response("Name a product testing lane.", HTTPStatus.UNPROCESSABLE_CONTENT)
        product_row = product_named(current.env, product)
        if not product_row:
            return error_response("No visible product has this name.", HTTPStatus.NOT_FOUND)
        try:
            since = set_testing_hold(current.env, product_row, keep)
        except AccessError as error:
            return error_response(str(error), HTTPStatus.FORBIDDEN)
        except RecordError, Refused, ProductError:
            return error_response("Could not confirm the testing hold.", HTTPStatus.SERVICE_UNAVAILABLE)
        return json_response({"hold_since": since.isoformat() if since else None}, HTTPStatus.OK)

    @bearer_post("/lanes/<product>/<lane>/move")
    def move(
        self,
        product: str,
        lane: str,
        build: str | None = None,
        run: int | None = None,
        release_changes: object = None,
        release_source: object = None,
        **other: object,
    ) -> http.Response:
        if other or not names_build(build, run):
            return error_response("Supply one build or one positive publishing run number.", HTTPStatus.UNPROCESSABLE_CONTENT)
        if (release_changes is not None and not isinstance(release_changes, str)) or (
            release_source is not None and not isinstance(release_source, str)
        ):
            return error_response("Supply release changes and an optional link to the request.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(
            Asked(
                product=product,
                lane=lane,
                work=Work.MOVE,
                build=build,
                run=run,
                release_changes=release_changes,
                release_source=release_source,
                release_at=unpicked_time(current.env, product) if release_changes else None,
            ),
        )

    @bearer_post("/lanes/<product>/<lane>/copy")
    def copy(self, product: str, lane: str, **body: object) -> http.Response:
        if body:
            return error_response("A copy takes no build or other input.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=Work.COPY))

    @bearer_post("/lanes/<product>/<lane>/retire")
    def retire(self, product: str, lane: str, delete_data_set: object = None, **other: object) -> http.Response:
        if other or (delete_data_set is not None and (not isinstance(delete_data_set, str) or not delete_data_set)):
            return error_response("Retire takes an optional data set name.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=Work.RETIRE, delete_data_set=delete_data_set))

    @bearer_post("/lanes/<product>/<lane>/maintenance/<action>")
    def maintenance(self, product: str, lane: str, action: str, **other: object) -> http.Response:
        work = {"begin": Work.BEGIN_MAINTENANCE, "end": Work.END_MAINTENANCE}.get(action)
        if work is None:
            return error_response("The maintenance operation is unknown.", HTTPStatus.NOT_FOUND)
        if other:
            return error_response("Maintenance takes no arguments.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=work))

    @staticmethod
    def _admit(asked: Asked) -> http.Response:
        key = current.httprequest.headers.get("Idempotency-Key")
        if key is None:
            key = current.httprequest.environ.setdefault("launchplane.admission", str(uuid4()))
        return admit_request(current.env, asked, key)

    @http.route(
        ["/lanes/<path:_operation>", "/requests/<path:_operation>"], type="json2", auth="none", methods=["POST"], save_session=False
    )
    def unavailable(self, _operation: str, **_body: object) -> http.Response:
        if current.db:
            return error_response("The lane operation is unknown.", HTTPStatus.NOT_FOUND)
        return error_response(
            "Launchplane's record could not be reached while admitting the request.", HTTPStatus.SERVICE_UNAVAILABLE
        )

    @http.route("/requests/<path:_resource>", type="http", auth="none", methods=["GET"], save_session=False)
    def record_unavailable(self, _resource: str) -> http.Response:
        if current.db:
            return error_response("The request URL is unknown.", HTTPStatus.NOT_FOUND)
        return error_response("Launchplane's record could not be reached while reading the request.", HTTPStatus.SERVICE_UNAVAILABLE)

    @bearer_get("/requests/<int:number>")
    def detail(self, number: int) -> http.Response:
        model = records(current.env, MoveRequest)
        if not model.has_access("read"):
            return error_response("You cannot read Launchplane requests.", HTTPStatus.FORBIDDEN)
        row = model.search([("id", "=", number)], limit=1)
        if not row:
            return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
        body: JsonValue = with_history(row).model_dump(mode="json")
        return json_response(history_for_request(row, body))

    @bearer_post("/requests/<int:number>/cancel")
    def cancel(self, number: int) -> http.Response:
        return cancel_request(current.env, number, forward=True)

    @bearer_post("/requests/<int:number>/give-up")
    def give_up(self, number: int, **body: object) -> http.Response:
        from .operations import forward_operation

        if body:
            return error_response("Giving up a request takes no arguments.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return forward_operation(current.env, "give_up", {"number": number})
