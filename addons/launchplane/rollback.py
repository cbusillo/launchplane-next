from contextlib import closing
from hashlib import sha256
from http import HTTPStatus

from docker.errors import DockerException
from odoo import api, http

from launchplane.act import Lanes, RefreshWaiting, Scope, Stopped
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import RELEASE_HELD, RELEASES_ON_HOLD, Gate, RecordError, Refused, Stands, key_digest
from launchplane.secret_boundary import JsonValue

from .backup_work import ProductionStorage, current_production
from .boundary import process_secrets
from .controllers import current, has_browser_session, json_response
from .description import product_description
from .hosts import lane_host
from .moves import SLUG, cancel_request, keep_held_releases, release_work
from .operations import Reply, forward_operation
from .people import is_director
from .release_reviews import (
    ReleaseReading,
    ReviewNotReady,
    assignments,
    check_original,
    decision_reason_store,
    lane_work_wait,
    last_switch,
    observe,
    review_for,
)
from .reports import Product
from .requests import MoveRequest, RequestKey, records
from .reviews import ReleaseReview, existing_decision, review_lock
from .store import RequestStore, lock_lane, lock_request_key, try_lane_turn


def read_production(env: api.Environment, product: Product, *, public: bool = False) -> tuple[RunningInstance, bool]:
    name = str(product.name)
    target = lane_host(env, name, "testing")
    if target is None:
        raise Refused("Testing has no attached host.")
    host = target.connect(process_secrets, reading=True)
    with closing(host.client):
        store = RequestStore(env.registry, Gate(host))
        source = ProductionStorage.for_product(store, name)
        if source is None:
            raise Refused("Production has no attached backup source.")
        with source.open(host, reading=True) as production:
            lanes = Lanes(production, source.proxy(production), lambda _name: RequestStore.description(product))
            reading = lanes.read(Scope(lane=(name, "production"), storage=False, web_addresses=public))
            lane = reading.lane(name, "production")
            checked = public and lane.web_address in reading.web_address_failures and lane.web_address_failure is None
            return current_production(lane), checked


def observe_hotfix(env: api.Environment, review: ReleaseReview) -> tuple[RequestStore, RunningInstance]:
    active, _ = read_production(env(su=True), review["product_id"])
    return decision_reason_store(env, review), active


def rollback_reply(row: MoveRequest) -> Reply:
    original: MoveRequest = row["rollback_of_id"]
    target: MoveRequest = row["rollback_to_id"]
    if row.stands == Stands.DONE:
        active, checked = read_production(row.env, row["product_id"], public=True)
        if not checked or (active.build, active.generation, active.data_set) != (
            row.build,
            row.generation,
            RequestStore.checked_data(row),
        ):
            raise Refused("The rollback record is complete, but its release is not confirmed serving production now.")
    return Reply(
        status=202 if row.stands in (Stands.WAITING, Stands.WORKING) else 200,
        location=f"/requests/{row.id}",
        body={
            "request": row.ids[0],
            "rollback_of": original.ids[0],
            "rollback_to": target.ids[0],
            "build": row.build,
            "stands": row.stands,
            "waiting": row.wait_reason or None,
            "next_actor": row.next_actor or None,
            "error": row.error or None,
            "replaced_by": next(iter(row["replaced_by_id"].ids), None),
        },
    )


def replay(env: api.Environment, product: Product, original: MoveRequest, digest: str, actor: int) -> MoveRequest:
    row: MoveRequest = records(env, RequestKey).search([("digest", "=", digest)], limit=1)["request_id"]
    if row and (
        row["rollback_of_id"] != original
        or row["product_id"] != product
        or row["asked_by_id"].id != actor
        or row["release_client_id"] != product["client_id"]
    ):
        raise Refused("This key belongs to another request. Use a new key.")
    while (replacement := row["replaced_by_id"]) and (
        replacement.id > row.id
        and replacement.release_retry
        and replacement["rollback_of_id"] == original
        and replacement["rollback_to_id"] == row["rollback_to_id"]
    ):
        row = replacement
    return row


def rejection_key(review: ReleaseReview) -> str:
    return sha256(f"hotfix-rejection:{review.id}".encode()).hexdigest()


def can_retry_rejection(review: ReleaseReview, actor: int) -> bool:
    if not review.temporary_hotfix or review.decision != "reject" or review["decided_by_id"].id != actor:
        return False
    original = review._request()  # pyright: ignore[reportPrivateUsage]
    row = replay(review.env, review["product_id"], original, rejection_key(review), actor)
    return retryable_rejection(row)


def retryable_rejection(row: MoveRequest) -> bool:
    return (
        bool(row)
        and row.stands == Stands.FAILED
        and not row.cancel_asked_at
        and row.release_verdict == Verdict.NONE
        and not row.release_switch_sent
    )


def rollback_original(env: api.Environment, product: Product, number: int) -> MoveRequest:
    original = records(env, MoveRequest).search([("id", "=", number), ("product_id", "=", product.id)], limit=1)
    if not original:
        raise Refused("No production release has that number for this product.")
    if RequestStore.settings_origin(original)["rollback_to_id"]:
        raise Refused("This release is already a rollback. Read its current production status.")
    return original


def admit_rollback(env: api.Environment, name: str, number: int, digest: str, actor: int, *, rejection: str | None = None) -> Reply:
    env = env(su=True)
    product = RequestStore.registration(env, name)
    original = rollback_original(env, product, number)
    previous = replay(env, product, original, digest, actor)
    if previous and (rejection is None or not retryable_rejection(previous)):
        return rollback_reply(previous)
    finished = records(env, MoveRequest).search(
        [
            ("rollback_of_id", "=", original.id),
            ("release_client_id", "=", product["client_id"].id),
            ("stands", "=", Stands.DONE),
            ("release_verdict", "=", "committed"),
        ],
        limit=1,
    )
    if finished and rejection is None:
        return rollback_reply(finished)
    target = RequestStore.rollback_target(original)
    if rejection is None:
        if blocker := release_work(RequestStore.review_binding(target))[:1]:
            raise lane_work_wait(blocker, env)
        reading = observe_rollback(env, product, target)
        store = reading.store
        generation, build, observed_after = reading.original, reading.baseline, reading.observed_after
    else:
        reading = None
        observed_after = last_switch(product)
        store, active = observe_hotfix(env, original["release_review_id"])
        generation, build = str(active.generation), str(active.build)
    request = keep_rollback(
        store, name, number, target.ids[0], digest, actor, reading, generation, build, observed_after, rejection=rejection
    )
    with store.transaction() as transaction:
        return rollback_reply(records(transaction, MoveRequest).browse(request))


def observe_rollback(env: api.Environment, product: Product, target: MoveRequest) -> ReleaseReading:
    try:
        return observe(env, product, str(target.build))
    except ReviewNotReady:
        raise
    except RefreshWaiting as error:
        raise ReviewNotReady(str(error), error.actor) from error
    except (Refused, Stopped) as error:
        raise ReviewNotReady(f"The earlier build must pass testing before rollback. {error}", "Testing operator") from error


def rollback_blocker(review: ReleaseReview, original: MoveRequest, *, rejected_hotfix: bool) -> MoveRequest:
    pending = release_work(review, lock=True)
    if rejected_hotfix:
        pending = pending.filtered(lambda row: row.lane == "production")
        if original["hotfix_hold_revision"]:
            pending = keep_held_releases(pending)
    return pending[:1]


def keep_rollback(
    store: RequestStore,
    name: str,
    number: int,
    target_id: int,
    digest: str,
    actor: int,
    reading: ReleaseReading | None,
    generation: str,
    build: str,
    observed_after: int,
    *,
    rejection: str | None = None,
) -> int:
    with store.transaction() as env:
        if rejection is None and not is_director(env(user=actor, su=False)):
            raise Refused("Only the signed-in Director can start a rollback.")
        lock_request_key(env, digest)
        product = store.registration(env, name, reading.proof.registration if reading else None)
        review_lock(product)
        lock_lane(env, name, "testing")
        lock_lane(env, name, "production")
        original = rollback_original(env, product, number)
        previous = replay(env, product, original, digest, actor)
        if previous and (rejection is None or not retryable_rejection(previous)):
            return previous.ids[0]
        target = store.rollback_target(original)
        review = store.review_binding(target)
        if not try_lane_turn(env, name, "production"):
            raise ReviewNotReady("Waiting for the production lane worker to finish.", "Lane worker")
        if blocker := rollback_blocker(review, original, rejected_hotfix=rejection is not None):
            raise lane_work_wait(blocker, env)
        check_original(original, generation, build, observed_after, "Director" if rejection is None else "Client")
        if target.id != target_id:
            raise Refused("The earlier accepted release changed. Read the current production release.")
        values = rollback_proof(store, env, product, target, reading)
        if (refusal := store.release_refusal(product, review)) and (refusal != RELEASE_HELD or rejection is None):
            raise ReviewNotReady(refusal, "Control administrator" if refusal == RELEASE_HELD else "Director")
        if previous:
            return retry_hotfix_rollback(store, previous, original, target, actor, rejection).ids[0]
        if rejection is not None:
            save_hotfix_rejection(store, original, actor, rejection)
        row = records(env, MoveRequest).create(
            values
            | {
                "product": name,
                "product_id": product.id,
                "lane": "production",
                "work": Work.MOVE,
                "lane_id": original["lane_id"].id,
                "host_id": original["host_id"].id if reading is None else store.host_id,
                "build": target.build,
                "rollback_of_id": original.id,
                "rollback_to_id": target.id,
                "release_client_id": product["client_id"].id,
                "asked_by_id": actor,
                "asked_by": store.gate.clean(env["res.users"].browse(actor)["name"]),
            }
        )
        records(env, RequestKey).create({"digest": digest, "request_id": row.id})
        return row.ids[0]


def retry_hotfix_rollback(
    store: RequestStore, row: MoveRequest, original: MoveRequest, target: MoveRequest, actor: int, rejection: str | None
) -> MoveRequest:
    from .hotfix import check_client_decision

    review = review_for(original.env(user=actor, su=False), original["release_review_id"].id)
    if (
        rejection is None
        or check_client_decision(review) != original
        or not existing_decision(review, actor, "reject", rejection)
        or row["rollback_to_id"] != target
    ):
        raise Refused("The earlier accepted release or the Client's rejection has changed.")
    return store.replace_release(row)


def rollback_proof(
    store: RequestStore,
    env: api.Environment,
    product: Product,
    target: MoveRequest,
    reading: ReleaseReading | None,
) -> dict[str, object]:
    if reading is None:
        description = product_description(target["accepted_description"])
        description = store.with_production_bot_settings(description, store.production_lane_settings(env, product.ids[0]))
        return {
            "accepted_backup_id": target["accepted_backup_id"].id,
            "accepted_build": target.accepted_build,
            "accepted_testing_data_set": target.accepted_testing_data_set,
            "invited_at": target.invited_at,
            "accepted_description": description.model_dump(mode="json"),
        }
    proof = reading.proof
    if assignments(env, product) != reading.hosts or proof.build != target.build:
        raise ReviewNotReady("Production or testing changed. Test the earlier build again.", "Testing operator")
    return store.accepted_values(env, proof, product_description(target["accepted_description"]))


def save_hotfix_rejection(store: RequestStore, original: MoveRequest, actor: int, reason: str) -> None:
    from .hotfix import check_client_decision

    hotfix = review_for(original.env(user=actor, su=False), original["release_review_id"].id)
    if hotfix.decision or check_client_decision(hotfix) != original:
        raise Refused("This temporary hotfix has already been reviewed or replaced.")
    store.gate.refuse(reason)
    hotfix._save_decision(actor, "reject", reason)  # pyright: ignore[reportPrivateUsage]


def rollback_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "Only the signed-in Director can request a rollback."})
    name, number, key = values.get("product"), values.get("number"), values.get("key")
    if (
        not isinstance(name, str)
        or not SLUG.fullmatch(name)
        or type(number) is not int
        or number <= 0
        or not isinstance(key, str)
        or not key
        or values.keys() != {"product", "number", "key"}
    ):
        return Reply(status=422, body={"error": "Name the product, production request number and Idempotency-Key."})
    digest = key_digest(key)
    if digest is None:
        return Reply(status=422, body={"error": "Supply an Idempotency-Key."})
    try:
        return admit_rollback(env, name, number, digest, env.uid)
    except (ReviewNotReady, RefreshWaiting) as error:
        message = RELEASES_ON_HOLD if str(error) == RELEASE_HELD else str(error)
        return Reply(status=409, body={"error": message, "next_actor": error.actor})
    except Refused as error:
        return Reply(status=409, body={"error": str(error), "next_actor": "Director"})
    except ContainerHostError, DockerException, ProxyError, RecordError, ProductError, OSError:
        return Reply(
            status=503,
            body={"error": "Could not confirm the rollback. Retry with the same key.", "next_actor": "Control administrator"},
        )


def signed_in_director() -> bool:
    return has_browser_session() and is_director(current.env)


class Rollbacks(http.Controller):
    @http.route("/lanes/<product>/production/rollback", type="http", auth="user", methods=["POST"], csrf=True)
    def rollback(self, product: str, number: str = "", **other: object) -> http.Response:
        if not signed_in_director():
            return json_response({"error": "Only the signed-in Director can request a rollback."}, HTTPStatus.FORBIDDEN)
        if other or not number.isascii() or not number.isdecimal():
            return json_response({"error": "Name the production request being rolled back."}, HTTPStatus.UNPROCESSABLE_CONTENT)
        return forward_operation(
            current.env,
            "rollback",
            {
                "product": product,
                "number": int(number),
                "key": current.httprequest.headers.get("Idempotency-Key", ""),
            },
        )

    @http.route("/requests/<int:number>/rollback/cancel", type="http", auth="user", methods=["POST"], csrf=True)
    def cancel(self, number: int) -> http.Response:
        if not signed_in_director():
            return json_response({"error": "Only the signed-in Director can cancel a rollback."}, HTTPStatus.FORBIDDEN)
        return cancel_request(current.env, number, forward=True, director_session=True, rollback_only=True)
