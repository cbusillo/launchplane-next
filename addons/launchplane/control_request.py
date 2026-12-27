from typing import NamedTuple

from odoo import api
from odoo.orm.utils import SUPERUSER_ID

from launchplane.backup import Snapshot
from launchplane.control_release import CONTROL_ACTOR, DIGEST, PRODUCT
from launchplane.instance import RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.product import Product
from launchplane.record import ENDED, Asked, Refused, Stands
from launchplane.steps import MoveResult, Outcome
from launchplane.worker import NOT_A_SUCCESS

from .description import product_description
from .requests import MoveRequest, records
from .reviews import has_standing_acceptance, review_lock
from .store import RequestStore, active_lane_request_domain, is_host_control_request, lock_lane, lock_requests


class ControlRequest(NamedTuple):
    number: int
    generation: str
    registration: int
    description: Product


def begin_control_request(
    store: RequestStore, env: api.Environment, original: RunningInstance, build: str, run: int
) -> ControlRequest:
    if (original.product, original.lane) != (PRODUCT, "production") or not DIGEST.fullmatch(build.partition("@")[2]) or run < 1:
        raise Refused("The control release needs its running production instance and exact qualified image.")
    store.gate.refuse(build)
    product = store.registration(env, PRODUCT)
    review_lock(product)
    lock_lane(env, PRODUCT, original.lane)
    if not has_standing_acceptance(product):
        raise Refused("This request needs the Director's standing acceptance for Launchplane.")
    description = store.released_description(env, original, product.id)
    active = records(env, MoveRequest).search(active_lane_request_domain(PRODUCT, original.lane))
    lock_requests(active)
    if active:
        if (
            len(active) != 1
            or not is_host_control_request(active)
            or (active.build, active.run, active.release_original) != (build, str(run), original.container)
        ):
            raise Refused("Finish the existing production request before starting another control release.")
        return ControlRequest(active.id, str(active.generation), product.id, product_description(active["accepted_description"]))
    asked = Asked(product=PRODUCT, lane=original.lane, work=Work.MOVE, build=build, run=run)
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
    return ControlRequest(row.id, str(row.generation), product.id, description)


def control_request(env: api.Environment, generation: str) -> MoveRequest:
    row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
    if not row or not is_host_control_request(row):
        raise Refused("The control host could not find its original release request.")
    return row


def finish_control_request(
    store: RequestStore,
    env: api.Environment,
    generation: str,
    move: MoveResult,
    verdict: Verdict,
    archive: Snapshot | None,
) -> int:
    row = control_request(env, generation)
    lock_requests(row)
    if (move.product, move.lane, move.build) != (row.product, row.lane, row.accepted_build):
        raise Refused("The control move does not match the original release request.")
    answer = move.model_dump(mode="json")
    switched = move.outcome in (Outcome.SWITCHED, Outcome.PUBLIC_CHECK_FAILED)
    if switched and (verdict is not Verdict.COMMITTED or archive is None):
        raise Refused("The control move needs its confirmed switch and checked outside backup.")
    if archive is not None:
        facts = archive.facts
        if (facts.product, facts.lane, facts.generation, facts.registration, facts.release_build) != (
            row.product,
            row.lane,
            generation,
            row["product_id"].id,
            row.accepted_build,
        ):
            raise Refused("The checked archive belongs to another release request.")
        answer["control_backup"] = archive.name
        if switched:
            answer["control_snapshot"] = facts.snapshot_name
    saved = store.gate.clean(answer)
    if row.stands in ENDED:
        if row.release_verdict != verdict or row["saved_answer"] != saved:
            raise Refused("This request already records a different control release result.")
        return row.id
    stands = Stands.FAILED if move.outcome in NOT_A_SUCCESS else Stands.DONE
    row.record_end(
        stands,
        {
            "answer": saved,
            "error": store.gate.clean(move.error),
            "release_verdict": verdict,
            "release_rollback_verified": move.outcome is Outcome.PUBLIC_CHECK_FAILED,
            "release_backup_capture": archive.facts.capture if archive is not None else False,
        },
    )
    return row.id
