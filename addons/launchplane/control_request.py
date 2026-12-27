from typing import NamedTuple

from odoo import api
from odoo.orm.utils import SUPERUSER_ID
from pydantic import JsonValue

from launchplane.act import Lanes
from launchplane.control_move import ControlResult
from launchplane.control_release import CONTROL_ACTOR, DIGEST, PRODUCT
from launchplane.instance import RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.plan import too_late_to_cancel
from launchplane.product import Product
from launchplane.record import ENDED, Asked, Refused, Stands
from launchplane.steps import Outcome
from launchplane.worker import NOT_A_SUCCESS

from .description import product_description
from .requests import MoveRequest, records
from .reviews import review_lock
from .store import RequestStore, active_lane_request_domain, is_host_control_request, lock_lane, lock_requests


class ControlRequest(NamedTuple):
    number: int
    generation: str
    registration: int
    description: Product
    earlier: Product


def begin_control_request(
    store: RequestStore, env: api.Environment, original: RunningInstance, build: str, run: int
) -> ControlRequest:
    lane = "production"
    if (original.product, original.lane) != (PRODUCT, lane) or not DIGEST.fullmatch(build.partition("@")[2]) or run < 1:
        reason = "The control release needs its running production instance and exact qualified image."
        raise Refused(reason)
    store.gate.refuse(build)
    product = store.registration(env, PRODUCT)
    review_lock(product)
    lock_lane(env, PRODUCT, lane)
    registration = product.ids[0]
    earlier = store.released_product(original, registration)
    active = records(env, MoveRequest).search(active_lane_request_domain(PRODUCT, lane))
    lock_requests(active)
    if active:
        if (
            len(active) != 1
            or not is_host_control_request(active)
            or (active.build, active.run, active.release_original) != (build, str(run), original.container)
        ):
            reason = "Finish the existing production request before starting another control release."
            raise Refused(reason)
        description = product_description(active["accepted_description"])
        return ControlRequest(active.ids[0], str(active.generation), registration, description, earlier)
    Lanes.require_release_close(store.control_standing_refusal(product) or store.hold_refusal(product))
    description = store.with_production_release_settings(env, registration, store.description(product))
    asked = Asked(product=PRODUCT, lane=lane, work=Work.MOVE, build=build, run=run)
    row = store.new_request(env, asked, product, description, SUPERUSER_ID, build, event=False, agent_move=False)
    row.write(
        {
            "asked_by": CONTROL_ACTOR,
            "stands": Stands.WORKING,
            "accepted_build": build,
            "accepted_description": description.model_dump(mode="json"),
            "release_original": original.container,
        }
    )
    return ControlRequest(row.ids[0], str(row.generation), registration, description, earlier)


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
