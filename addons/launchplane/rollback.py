from contextlib import closing
from http import HTTPStatus

from docker.errors import DockerException
from odoo import api, http

from launchplane.act import Lanes, RefreshWaiting, Scope, Stopped
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import RunningInstance
from launchplane.judge import Work, is_loaded_as_written
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import RELEASE_HELD, Gate, RecordError, Refused, Stands, key_digest
from launchplane.secret_boundary import JsonValue

from .backup_work import ProductionStorage
from .backups import InvitationBackup
from .boundary import process_secrets
from .controllers import current, has_browser_session, json_response
from .description import product_description
from .hosts import lane_host
from .moves import SLUG, cancel_request, release_work
from .operations import Reply, forward_operation
from .people import is_director
from .release_reviews import ReleaseReading, ReviewNotReady, assignments, lane_work_wait, observe, rejection_store, review_for
from .reports import Product
from .requests import MoveRequest, RequestKey, records
from .reviews import review_lock
from .store import RequestStore, lock_lane, lock_request_key, try_lane_turn


def read_production(env: api.Environment, product: Product) -> tuple[RunningInstance, bool]:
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
            reading = lanes.read(Scope(lane=(name, "production"), storage=False, web_addresses=True))
            lane = reading.lane(name, "production")
            active = lane.active
            if not is_loaded_as_written(lane.route) or not active or active.other_image or not active.build:
                raise Refused("The current production release could not be confirmed.")
            return active, lane.web_address in reading.web_address_failures and lane.web_address_failure is None


def confirm_original(env: api.Environment, product: Product, original: MoveRequest) -> RunningInstance:
    active, _ = read_production(env, product)
    if (active.generation, active.build) != (original.generation, original.build):
        raise Refused("Production changed. Read its current release before asking for a rollback.")
    return active


def rollback_reply(row: MoveRequest) -> Reply:
    original: MoveRequest = row["rollback_of_id"]
    target: MoveRequest = row["rollback_to_id"]
    if row.stands == Stands.DONE:
        active, checked = read_production(row.env, row["product_id"])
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
    replacement: MoveRequest = row["replaced_by_id"]
    if (
        replacement.release_retry
        and replacement["rollback_of_id"] == original
        and replacement["rollback_to_id"] == row["rollback_to_id"]
    ):
        return replacement
    return row


def rollback_original(env: api.Environment, product: Product, number: int) -> MoveRequest:
    original = records(env, MoveRequest).search([("id", "=", number), ("product_id", "=", product.id)], limit=1)
    if not original:
        raise Refused("No production release has that number for this product.")
    if original["rollback_to_id"]:
        raise Refused("This release is already a rollback. Read its current production status.")
    return original


def admit_rollback(env: api.Environment, name: str, number: int, digest: str, actor: int, *, rejection: str | None = None) -> Reply:
    env = env(su=True)
    product = RequestStore.registration(env, name)
    original = rollback_original(env, product, number)
    if previous := replay(env, product, original, digest, actor):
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
    if rejection is not None:
        store = rejection_store(env, original["release_review_id"])
        return keep_rollback(store, name, number, target.ids[0], digest, actor, None, rejection=rejection)
    if blocker := release_work(RequestStore.review_binding(target))[:1]:
        raise lane_work_wait(blocker, env)
    confirm_original(env, product, original)
    try:
        reading = observe(env, product, str(target.build))
    except ReviewNotReady:
        raise
    except RefreshWaiting as error:
        raise ReviewNotReady(str(error), error.actor) from error
    except (Refused, Stopped) as error:
        raise ReviewNotReady(
            f"Testing must pass the earlier build on a fresh production copy. {error}", "Testing operator"
        ) from error
    return keep_rollback(reading.store, reading.proof.product, number, target.ids[0], digest, actor, reading)


def keep_rollback(
    store: RequestStore,
    name: str,
    number: int,
    target_id: int,
    digest: str,
    actor: int,
    reading: ReleaseReading | None,
    *,
    rejection: str | None = None,
) -> Reply:
    with store.transaction() as env:
        if rejection is None and not is_director(env(user=actor, su=False)):
            raise Refused("Only the signed-in Director can start a rollback.")
        lock_request_key(env, digest)
        product = store.registration(env, name, reading.proof.registration if reading else None)
        review_lock(product)
        lock_lane(env, name, "testing")
        lock_lane(env, name, "production")
        original = rollback_original(env, product, number)
        if previous := replay(env, product, original, digest, actor):
            return rollback_reply(previous)
        target = store.rollback_target(original)
        review = store.review_binding(target)
        pending = release_work(review, lock=True)
        if rejection is not None:
            pending = pending.filtered(lambda request: request.lane == "production")
        if blocker := pending[:1]:
            raise lane_work_wait(blocker, env)
        if not try_lane_turn(env, name, "production"):
            raise ReviewNotReady("Waiting for the production lane worker to finish.", "Lane worker")
        active = confirm_original(env, product, original)
        if target.id != target_id:
            raise Refused("The earlier accepted release changed. Read the current production release.")
        values = rollback_proof(store, env, product, active, target, reading)
        if (refusal := store.release_refusal(product, review, rollback_from=original)) and (
            refusal != RELEASE_HELD or rejection is None
        ):
            raise ReviewNotReady(refusal, "Control administrator" if refusal == RELEASE_HELD else "Director")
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
        return rollback_reply(row)


def rollback_proof(
    store: RequestStore,
    env: api.Environment,
    product: Product,
    active: RunningInstance,
    target: MoveRequest,
    reading: ReleaseReading | None,
) -> dict[str, object]:
    if reading is None:
        return {
            "accepted_backup_id": target["accepted_backup_id"].id,
            "accepted_build": target.accepted_build,
            "accepted_testing_data_set": target.accepted_testing_data_set,
            "invited_at": target.invited_at,
            "accepted_description": target["accepted_description"],
        }
    proof = reading.proof
    if (
        not isinstance(proof, InvitationBackup)
        or assignments(env, product) != reading.hosts
        or reading.original != active.generation
        or proof.build != target.build
        or not proof.snapshot.is_from_production(active)
    ):
        raise ReviewNotReady("Production or testing changed. Refresh testing to the earlier build.", "Testing operator")
    return store.accepted_values(env, proof, product_description(target["accepted_description"]))


def save_hotfix_rejection(store: RequestStore, original: MoveRequest, actor: int, reason: str) -> None:
    from .hotfix import check_client_decision

    hotfix = review_for(original.env(user=actor, su=False), original["release_review_id"].id)
    if hotfix.decision or check_client_decision(hotfix, accepting=False) != original:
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
    except ReviewNotReady as error:
        return Reply(status=409, body={"error": str(error), "next_actor": error.actor})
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
        return cancel_request(current.env, number, forward=True, director_session=True)
