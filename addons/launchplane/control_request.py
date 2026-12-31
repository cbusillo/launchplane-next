from typing import NamedTuple

from odoo import api
from odoo.orm.utils import SUPERUSER_ID
from pydantic import JsonValue, TypeAdapter

from launchplane.act import Lanes, RefreshWaiting
from launchplane.control_handoff import ControlHandoff
from launchplane.control_move import ControlResult
from launchplane.control_release import CONTROL_ACTOR, DIGEST, PRODUCT, TESTING_COPIES
from launchplane.instance import RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.plan import too_late_to_cancel
from launchplane.product import Product
from launchplane.record import ENDED, Asked, Gate, Refused, Stands
from launchplane.steps import Outcome
from launchplane.worker import NOT_A_SUCCESS

from .boundary import process_secrets
from .description import product_description
from .reports import Product as ProductRecord
from .requests import SELF_RELEASE, MoveRequest, records
from .reviews import review_lock
from .store import RequestStore, active_lane_request_domain, is_host_control_request, lock_lane, lock_requests, try_lane_turn

PROXY_WENT_BACK = "proxy_went_back"


class ControlRequest(NamedTuple):
    number: int
    generation: str
    build: str
    registration: int
    description: Product
    earlier: Product


def active_control_request(env: api.Environment, product: ProductRecord) -> MoveRequest:
    review_lock(product)
    lock_lane(env, PRODUCT, "production")
    active = records(env, MoveRequest).search(active_lane_request_domain(PRODUCT, "production"))
    lock_requests(active)
    return active


def prepared_request(store: RequestStore, active: MoveRequest, original: RunningInstance, registration: int) -> ControlRequest:
    if (
        len(active) != 1
        or not is_host_control_request(active)
        or active.release_original != original.container
        or active.accepted_build != active.build
        or not DIGEST.fullmatch(str(active.accepted_build).partition("@")[2])
    ):
        reason = "Finish the existing production request before starting another control release."
        raise Refused(reason)
    return ControlRequest(
        active.ids[0],
        str(active.generation),
        str(active.accepted_build),
        registration,
        product_description(active["accepted_description"]),
        store.released_product(original, registration),
    )


def begin_control_request(
    store: RequestStore, env: api.Environment, original: RunningInstance, build: str, run: int
) -> ControlRequest:
    lane = "production"
    if (original.product, original.lane) != (PRODUCT, lane) or not DIGEST.fullmatch(build.partition("@")[2]) or run < 1:
        reason = "The control release needs its running production instance and exact qualified image."
        raise Refused(reason)
    store.gate.refuse(build)
    product = store.registration(env, PRODUCT)
    active = active_control_request(env, product)
    registration = product.ids[0]
    if active:
        request = prepared_request(store, active, original, registration)
        if (request.build, active.run) != (build, str(run)):
            reason = "Finish the existing production request before starting another control release."
            raise Refused(reason)
        return request
    earlier = store.released_product(original, registration)
    Lanes.require_release_close(store.control_standing_refusal(product) or store.hold_refusal(product))
    description = store.with_production_release_settings(env, registration, store.description(product))
    asked = Asked(product=PRODUCT, lane=lane, work=Work.MOVE, build=build, run=run)
    if not try_lane_turn(env, PRODUCT, lane):
        raise RefreshWaiting(TESTING_COPIES, "Lane worker")
    releasing = env(context={"self_release": SELF_RELEASE})
    row = store.new_request(releasing, asked, product, description, SUPERUSER_ID, build, event=False, agent_move=False)
    row.write(
        {
            "asked_by": CONTROL_ACTOR,
            "stands": Stands.WORKING,
            "accepted_build": build,
            "accepted_description": description.model_dump(mode="json"),
            "release_original": original.container,
        }
    )
    return ControlRequest(row.ids[0], str(row.generation), build, registration, description, earlier)


def recover_control_request(store: RequestStore, env: api.Environment, original: RunningInstance) -> ControlRequest | str | None:
    if (original.product, original.lane) != (PRODUCT, "production"):
        reason = "The saved control request needs its earlier production instance."
        raise Refused(reason)
    product = store.registration(env, PRODUCT)
    active = active_control_request(env, product)
    if not active:
        return None
    if len(active) == 1 and is_host_control_request(active) and active.release_original != original.container:
        reason = "The host release record is missing and the route no longer names the earlier control build."
        active.write({"error": reason, "waiting_for": "Control administrator"})
        return reason
    registration = product.ids[0]
    return prepared_request(store, active, original, registration)


def control_request(env: api.Environment, generation: str) -> MoveRequest:
    row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
    if not row or not is_host_control_request(row):
        reason = "The control host could not find its original release request."
        raise Refused(reason)
    return row


def control_ending(row: MoveRequest, result: ControlResult, verdict: Verdict) -> Stands:
    move = result.move
    if row.cancel_asked_at:
        if verdict is Verdict.ABANDONED and move.outcome is Outcome.NOT_UPDATED:
            return Stands.CANCELLED
        if verdict is Verdict.COMMITTED and not row.cancel_refused:
            row.cancel_refused = too_late_to_cancel(move.web_address)
    return Stands.FAILED if move.outcome in NOT_A_SUCCESS else Stands.DONE


def finish_control_request(
    store: RequestStore,
    env: api.Environment,
    generation: str,
    result: ControlResult,
    verdict: Verdict,
) -> int | None:
    move, archive = result.move, result.archive
    row = control_request(env, generation)
    lock_requests(row)
    if (move.product, move.lane, move.build) != (row.product, row.lane, row.accepted_build):
        reason = "The control move does not match the original release request."
        raise Refused(reason)
    answer = move.model_dump(mode="json")
    switched = move.outcome in (Outcome.SWITCHED, Outcome.PUBLIC_CHECK_FAILED)
    if (switched and verdict is not Verdict.COMMITTED) or (verdict is Verdict.COMMITTED and archive is None):
        reason = "The control move needs its confirmed switch and checked outside backup."
        raise Refused(reason)
    if archive is not None:
        facts = archive.facts
        if (facts.product, facts.lane, facts.generation, facts.registration, facts.release_build) != (
            row.product,
            row.lane,
            generation,
            row["product_id"].id,
            row.accepted_build,
        ):
            reason = "The checked archive belongs to another release request."
            raise Refused(reason)
        answer["control_backup"] = archive.name
        if verdict is Verdict.COMMITTED:
            answer["control_snapshot"] = facts.snapshot_name
    saved = store.gate.clean(answer)
    if row.stands in ENDED:
        previous: dict[str, JsonValue] = row["saved_answer"] or {}
        identity = ("outcome", "container_receiving_visitors", "data_set", "control_backup", "control_snapshot")
        if (
            row.release_verdict != verdict
            or not isinstance(saved, dict)
            or any(previous.get(key) != saved.get(key) for key in identity)
        ):
            reason = "This request already records a different control release result."
            raise Refused(reason)
        return row.ids[0]
    if row.cancel_asked_at and verdict is Verdict.NONE:
        return None
    row.record_end(
        control_ending(row, result, verdict),
        {
            "answer": saved,
            "error": store.gate.clean(move.error),
            "release_verdict": verdict,
            "release_rollback_verified": move.outcome is Outcome.PUBLIC_CHECK_FAILED,
            "release_backup_capture": archive.facts.capture if archive is not None else False,
        },
    )
    return row.ids[0]


# The request may have told about a wait before. This is something else, so it is told as well.
def note_proxy_went_back(row: MoveRequest) -> None:
    answer: dict[str, JsonValue] = row["saved_answer"] or {}
    if PROXY_WENT_BACK not in answer:
        row.write({"saved_answer": answer | {PROXY_WENT_BACK: True}, "failure_notified": False})


def host_request(env: api.Environment, action: str, data: dict[str, JsonValue]) -> JsonValue:
    store = RequestStore(env.registry, Gate(process_secrets), default=True)
    if action in ("begin", "recover"):
        original = RunningInstance.model_validate(data["original"])
        if action == "begin":
            build = TypeAdapter(str).validate_python(data["build"])
            run = TypeAdapter(int).validate_python(data["run"], strict=True)
            request = begin_control_request(store, env, original, build, run)
        else:
            request = recover_control_request(store, env, original)
            if request is None:
                return {}
            if isinstance(request, str):
                return {"blocked": request}
        handoff = ControlHandoff(
            generation=request.generation,
            working_image=TypeAdapter(str).validate_python(data["working_image"]),
            build=request.build,
            original=original,
            original_product=request.earlier,
            description=request.description,
            registration=request.registration,
            hostname=TypeAdapter(str).validate_python(data["hostname"]),
        )
        return {"request": request.number, "handoff": handoff.model_dump(mode="json")}
    generation = TypeAdapter(str).validate_python(data["generation"])
    row = control_request(env, generation)
    if action == "permission":
        return {"refusal": store.release_permission(generation), "cancelled": bool(row.cancel_asked_at)}
    if action == "wait":
        lock_requests(row)
        if row.stands not in ENDED:
            row.write({"error": store.gate.clean(data["reason"]), "waiting_for": data["actor"]})
            # The host has just seen the new version work. The build before it drives the release and may not say this yet.
            row.release_switch_sent = data.get("works") is True
        return {"request": row.ids[0]}
    if action == "finish":
        result = TypeAdapter(ControlResult).validate_python(data["result"])
        verdict = TypeAdapter(Verdict).validate_python(data["verdict"])
        number = finish_control_request(store, env, generation, result, verdict)
        if number and data.get(PROXY_WENT_BACK) is True:
            note_proxy_went_back(row)
        return {"request": number}
    reason = "The host did not name a control release operation."
    raise Refused(reason)
