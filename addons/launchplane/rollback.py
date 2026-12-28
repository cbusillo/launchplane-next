from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from http import HTTPStatus

from docker.errors import DockerException
from markupsafe import Markup
from odoo import api, http

from launchplane.act import Lanes, RefreshWaiting, Scope
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import RELEASE_HELD, RELEASES_ON_HOLD, Gate, RecordError, Refused, Stands, key_digest
from launchplane.secret_boundary import JsonValue

from .backup_work import ProductionStorage, current_production, production_backup_host
from .boundary import process_secrets
from .controllers import current, has_browser_session, json_response
from .description import product_description
from .moves import (
    SLUG,
    cancel_request,
    keep_held_releases,
    release_work,
    retry_committed_release,
    retry_rollback,
)
from .operations import Reply, forward_operation
from .people import is_director
from .release_reviews import (
    ReviewNotReady,
    check_original,
    decision_reason_store,
    lane_work_wait,
    last_switch,
    notify_release_account,
    reply_for,
    review_for,
)
from .reports import Product
from .requests import MoveRequest, RequestKey, records
from .reviews import ReleaseReview, existing_decision, review_lock
from .store import KEEPS_HOTFIX, RequestStore, lock_lane, lock_request_key, try_lane_turn


@dataclass(frozen=True)
class ProductionReading:
    active: RunningInstance
    checked: bool
    host_id: int = 0


def read_production(env: api.Environment, product: Product, *, public: bool = False) -> ProductionReading:
    name = str(product.name)
    source = ProductionStorage.for_registration(product.with_env(env))
    if source is None:
        raise Refused("Production has no attached backup source.")
    with closing(source.attached.connect(process_secrets, reading=True)) as production:
        lanes = Lanes(production, source.proxy(production), lambda _name: RequestStore.description(product))
        reading = lanes.read(Scope(lane=(name, "production"), storage=False, web_addresses=public))
        production.read_secrets()
        lane = reading.lane(name, "production")
        checked = public and lane.web_address in reading.web_address_failures and lane.web_address_failure is None
        return ProductionReading(current_production(lane), checked, source.attached.id or 0)


def observe_hotfix(env: api.Environment, review: ReleaseReview) -> tuple[RequestStore, RunningInstance]:
    reading = read_production(env(su=True), review["product_id"])
    return decision_reason_store(env, review), reading.active


def rollback_reply(row: MoveRequest) -> Reply:
    original: MoveRequest = row["rollback_of_id"]
    target: MoveRequest = row["rollback_to_id"]
    if row.stands == Stands.DONE:
        reading = read_production(row.env, row["product_id"], public=True)
        active = reading.active
        if not reading.checked or (active.build, active.generation, active.data_set) != (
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
    if RequestStore.build_origin(original)["rollback_to_id"]:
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
    target = RequestStore.rollback_target(original, rejected_hotfix=rejection is not None)
    observed_after = last_switch(product)
    reading = read_production(env, product)
    store = RequestStore(env.registry, Gate(process_secrets), host_id=reading.host_id or None)
    result = keep_rollback(
        store,
        name,
        product.ids[0],
        number,
        next(iter(target.ids), None),
        digest,
        actor,
        reading,
        observed_after,
        rejection=rejection,
    )
    if isinstance(result, Reply):
        return result
    with store.transaction() as transaction:
        return rollback_reply(records(transaction, MoveRequest).browse(result))


def check_rollback_turn(review: ReleaseReview, original: MoveRequest, *, rejected_hotfix: bool) -> None:
    if not try_lane_turn(original.env, str(review["product_id"].name), "production"):
        raise ReviewNotReady("Waiting for the production lane worker to finish.", "Lane worker")
    pending = release_work(review, lock=True, lanes=("production",))
    if rejected_hotfix and (original["hotfix_hold_revision"] or not review["product_id"].active):
        pending = keep_held_releases(pending)
    if pending:
        raise lane_work_wait(pending[:1], original.env)


def keep_rollback(
    store: RequestStore,
    name: str,
    registration: int,
    number: int,
    target_id: int | None,
    digest: str,
    actor: int,
    reading: ProductionReading,
    observed_after: int,
    *,
    rejection: str | None = None,
) -> int | Reply:
    with store.transaction() as env:
        if rejection is None and not is_director(env(user=actor, su=False)):
            raise Refused("Only the Director can do this.")
        lock_request_key(env, digest)
        product = store.registration(env, name, registration)
        review_lock(product)
        lock_lane(env, name, "production")
        original = rollback_original(env, product, number)
        previous = replay(env, product, original, digest, actor)
        if previous and (rejection is None or not retryable_rejection(previous)):
            return previous.ids[0]
        target = store.rollback_target(original, rejected_hotfix=rejection is not None)
        review = store.review_binding(target) if target else original["release_review_id"]
        if target:
            check_rollback_turn(review, original, rejected_hotfix=rejection is not None)
        check_original(
            original,
            str(reading.active.generation),
            str(reading.active.build),
            observed_after,
            "Director" if rejection is None else "Client",
        )
        if next(iter(target.ids), None) != target_id or (production_backup_host(product).id or 0) != reading.host_id:
            raise Refused("The site changed. Reload the page.")
        if not target and rejection is not None:
            if previous:
                raise Refused(KEEPS_HOTFIX)
            return reply_for(save_hotfix_rejection(store, original, actor, rejection, no_rollback=True))
        if (refusal := store.release_refusal(product, review)) and (refusal != RELEASE_HELD or rejection is None):
            raise ReviewNotReady(refusal, "Control administrator" if refusal == RELEASE_HELD else "Director")
        if previous:
            return retry_hotfix_rollback(store, previous, original, target, actor, rejection).ids[0]
        if rejection is not None:
            save_hotfix_rejection(store, original, actor, rejection)
        row = records(env, MoveRequest).create(
            rollback_values(store, product, target, serving=original)
            | {
                "product": name,
                "product_id": product.id,
                "lane": "production",
                "work": Work.MOVE,
                "lane_id": original["lane_id"].id,
                "host_id": reading.host_id or False,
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


def rollback_values(
    store: RequestStore, product: Product, target: MoveRequest, *, serving: MoveRequest | None = None
) -> dict[str, object]:
    description = product_description(target["accepted_description"])
    settings = store.production_lane_settings(product.env, product.ids[0], serving=serving)
    description = store.with_production_private_settings(description.with_lane_size(settings), settings)
    return {
        "accepted_build": target.accepted_build,
        "invited_at": target.invited_at,
        "accepted_description": description.model_dump(mode="json"),
    }


def save_hotfix_rejection(
    store: RequestStore, original: MoveRequest, actor: int, reason: str, *, no_rollback: bool = False
) -> ReleaseReview:
    from .hotfix import check_client_decision

    hotfix = review_for(original.env(user=actor, su=False), original["release_review_id"].id)
    if hotfix.decision:
        if no_rollback and existing_decision(hotfix, actor, "reject", reason):
            return hotfix
        raise Refused("This temporary hotfix has already been reviewed or replaced.")
    if check_client_decision(hotfix) != original:
        raise Refused("This temporary hotfix has already been reviewed or replaced.")
    store.gate.refuse(reason)
    hotfix._save_decision(actor, "reject", reason)  # pyright: ignore[reportPrivateUsage]
    if no_rollback:
        requester = original["asked_by_id"]
        notify_release_account(
            original,
            requester["partner_id"],
            requester,
            Markup('<p>%s rejected the fix for %s.</p><p>%s</p><p>%s <a href="/odoo/launchplane-requests/%s">Open request</a></p>')
            % (hotfix["decided_by_id"].name, original["product_id"].display_name, reason, KEEPS_HOTFIX, original.id),
            private=True,
        )
    return hotfix


def rollback_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "Only the Director can do this."})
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
            body={"error": "No answer. Try again.", "next_actor": "Control administrator"},
        )


def signed_in_director() -> bool:
    return has_browser_session() and is_director(current.env)


class Rollbacks(http.Controller):
    @http.route("/lanes/<product>/production/rollback", type="http", auth="user", methods=["POST"], csrf=True)
    def rollback(self, product: str, number: str = "", **other: object) -> http.Response:
        if not signed_in_director():
            return json_response({"error": "Only the Director can do this."}, HTTPStatus.FORBIDDEN)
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
            return json_response({"error": "Only the Director can do this."}, HTTPStatus.FORBIDDEN)
        return cancel_request(current.env, number, forward=True, director_session=True, rollback_only=True)

    @http.route("/requests/<int:number>/rollback/retry", type="http", auth="user", methods=["POST"], csrf=True)
    def retry(self, number: int) -> http.Response:
        return retry_rollback(current.env, number, forward=True, director_session=signed_in_director())

    @http.route("/requests/<int:number>/release/retry", type="http", auth="user", methods=["POST"], csrf=True)
    def retry_release(self, number: int) -> http.Response:
        return retry_committed_release(current.env, number, forward=True, director_session=signed_in_director())
