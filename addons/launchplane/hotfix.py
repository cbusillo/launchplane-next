from contextlib import closing
from http import HTTPStatus

from docker.errors import DockerException
from odoo import api, http

from launchplane.act import Lanes, RefreshWaiting, Scope, Stopped
from launchplane.container_host import ContainerHost, can_reopen_database
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import DataSet, InstanceState, Verdict
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import (
    RELEASE_HELD,
    RELEASE_HOLD_CHANGED,
    RELEASES_ON_HOLD,
    CarriesASecret,
    RecordError,
    Refused,
    Stands,
    key_digest,
)
from launchplane.secret_boundary import JsonValue

from .backup_work import ProductionStorage, closed_release, holds_current_data
from .boundary import process_secrets
from .controllers import current, json_response
from .moves import SLUG, admit_accepted
from .operations import Reply, forward_operation
from .people import is_director
from .release_reviews import (
    ReleaseReading,
    ReviewNotReady,
    check_original,
    last_switch,
    observe,
    publish_review,
    reply_for,
    review_for,
    valid_text,
)
from .reports import Product, release_hold_revision
from .requests import MoveRequest, RequestKey, records
from .reviews import REVIEW_REPLACED, ReleaseReview, existing_decision, review_lock
from .rollback import admit_rollback, observe_hotfix, rejection_key, signed_in_director
from .store import NO_EARLIER_ACCEPTANCE, RequestStore, lock_lane, lock_request_key, lock_requests, try_lane_turn


def hotfix_reply(row: MoveRequest, *, replayed: bool = False) -> Reply:
    return Reply(
        status=200 if replayed else 202,
        location=f"/requests/{row.id}",
        body={"request": row.ids[0], "review": row["release_review_id"].id, "build": row.build, "stands": row.stands},
    )


def replay(
    env: api.Environment, product: Product, build: str, reason: str, digest: str, actor: int, hold_revision: str = ""
) -> MoveRequest:
    row: MoveRequest = records(env, RequestKey).search([("digest", "=", digest)], limit=1)["request_id"]
    if row and (
        row["product_id"] != product
        or row["release_client_id"] != product["client_id"]
        or row.build != build
        or (row["hotfix_hold_revision"] or "") != hold_revision
        or row["asked_by_id"].id != actor
        or not row["release_review_id"].temporary_hotfix
        or row["release_review_id"].changes != reason
    ):
        raise Refused("This key belongs to another request. Use a new key.")
    return row


def require_hotfix_hold(product: Product, confirmed_revision: str) -> None:
    current_revision = release_hold_revision(product)
    if confirmed_revision and confirmed_revision != current_revision:
        raise Refused(RELEASE_HOLD_CHANGED)
    if current_revision and not confirmed_revision:
        raise ReviewNotReady(RELEASE_HELD, "Control administrator")


def start_hotfix(env: api.Environment, name: str, build: str, reason: str, digest: str, hold_revision: str = "") -> Reply:
    actor = env.uid
    env = env(su=True)
    product = RequestStore.registration(env, name)
    if saved := replay(env, product, build, reason, digest, actor, hold_revision):
        return hotfix_reply(saved, replayed=True)
    require_hotfix_hold(product, hold_revision)
    reading = observe(env, product, build, without_backup=True, hotfix=True)
    return keep_hotfix(reading, reason, digest, actor, hold_revision)


def keep_hotfix(reading: ReleaseReading, reason: str, digest: str, actor: int, hold_revision: str = "") -> Reply:
    store, proof = reading.store, reading.proof
    with store.transaction() as env:
        if not is_director(env(user=actor, su=False)):
            raise Refused("Only the signed-in Director can start a hotfix.")
        lock_request_key(env, digest)
        product = store.registration(env, proof.product, proof.registration)
        review_lock(product)
        lock_lane(env, proof.product, "testing")
        lock_lane(env, proof.product, "production")
        if row := replay(env, product, proof.build, reason, digest, actor, hold_revision):
            return hotfix_reply(row, replayed=True)
        require_hotfix_hold(product, hold_revision)
        source = end_closed_failure(product, reading) if reading.closed_generation else ""
        review = publish_review(env, product, reading, reason, hotfix_actor=actor)
        row = admit_accepted(store, review, proof, actor, hold_revision=hold_revision, closed_handover=bool(source))
        if source:
            row.release_original = source
            review["baseline_id"].filtered(lambda closed: closed.stands == Stands.REPLACED).replaced_by_id = row
        records(env, RequestKey).create({"digest": digest, "request_id": row.id})
        return hotfix_reply(row)


def end_closed_failure(product: Product, reading: ReleaseReading) -> str:
    storage = ProductionStorage.for_registration(product)
    if storage is None:
        raise Refused("Production has no attached backup source.")
    with closing(storage.attached.connect(process_secrets)) as source:
        lanes = Lanes(source, storage.proxy(source), lambda _name: RequestStore.description(product))
        name = str(product.name)
        lane = lanes.read(Scope(lane=(name, "production"))).lane(name, "production")
        failed, original = closed_release(product, lane)
        lock_requests(failed)
        if (failed.generation, original.generation, original.build) != (
            reading.closed_generation,
            reading.original,
            reading.baseline,
        ):
            raise Refused("Production changed. Refresh the lane before starting the hotfix.")
        attempt = failed["attempt_ids"][-1:]
        if not attempt.ended_at or (failed.stands == Stands.WORKING and attempt["saved_ended"] != "unfinished"):
            raise Refused("The earlier release has not finished stopping. Try again after it stops.")
        verdict = lanes.fence(name, "production", str(failed.generation), attempt.ids[0]).verdict
        if holds_current_data(failed):
            require_unchanged_writer(source, failed, lane.data_set(original.data_set))
            failed.record_end(Stands.REPLACED, {"needs_operator": False, "waiting_for": False})
        elif verdict is Verdict.COMMITTED and not failed.release_rollback_verified:
            raise Refused("Production writes after the earlier switch are unconfirmed. Open the request.")
        elif failed.stands == Stands.WORKING:
            failed.record_end(Stands.FAILED, {"release_verdict": verdict})
        source.read_secrets()
    return original.container


def require_unchanged_writer(source: ContainerHost, failed: MoveRequest, pair: DataSet | None) -> None:
    saved = str(failed.release_write_position)
    database = pair.databases[0] if pair else None
    stopped = database is not None and database.state is InstanceState.STOPPED
    if database is None or not (stopped or can_reopen_database(saved, source.database_write_position(database.container))):
        raise Refused("Could not confirm the database that took production writes. Open the request.")


KEEPS_HOTFIX = "No earlier release accepted by this Client exists to go back to, so the live site keeps this hotfix."


def check_client_decision(review: ReleaseReview) -> MoveRequest:
    if not review.temporary_hotfix or not review._is_current():  # pyright: ignore[reportPrivateUsage]
        raise Refused(REVIEW_REPLACED)
    return review._request()  # pyright: ignore[reportPrivateUsage]


def decide_hotfix(env: api.Environment, review: ReleaseReview, decision: str, reason: str) -> Reply:
    product = str(review["product_id"].name)
    row = check_client_decision(review)
    if decision == "reject":
        try:
            return admit_rollback(env, product, row.ids[0], rejection_key(review), env.uid, rejection=reason)
        except Refused as error:
            if str(error) != NO_EARLIER_ACCEPTANCE:
                raise
            raise Refused(KEEPS_HOTFIX) from error
    actor, number = env.uid, review.ids[0]
    observed_after = last_switch(review["product_id"])
    store, active = observe_hotfix(env, review)
    with store.transaction() as transaction:
        client = transaction(user=actor, su=False)
        review = review_for(client, number)
        review_lock(review["product_id"])
        review = review_for(client, number)
        if existing_decision(review, actor, decision, reason):
            return reply_for(review)
        row = check_client_decision(review)
        lock_lane(transaction, product, "production")
        if not try_lane_turn(transaction, product, "production"):
            raise ReviewNotReady("Waiting for the production lane worker to finish.", "Lane worker")
        check_original(row, str(active.generation), str(active.build), observed_after, "Client")
        review._save_decision(actor, decision, reason)  # pyright: ignore[reportPrivateUsage]
        return reply_for(review)


def hotfix_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "Only the signed-in Director can start a hotfix."})
    name, build, reason, key = (values.get(field) for field in ("product", "build", "reason", "key"))
    hold_revision = values.get("hold_revision", "")
    if (
        not isinstance(name, str)
        or not SLUG.fullmatch(name)
        or not isinstance(build, str)
        or not isinstance(reason, str)
        or not valid_text(reason)
        or not isinstance(key, str)
        or not key
        or not (digest := key_digest(key))
        or not isinstance(hold_revision, str)
        or not {"product", "build", "reason", "key"} <= values.keys() <= {"product", "build", "reason", "key", "hold_revision"}
    ):
        return Reply(status=422, body={"error": "Supply a product, tested image digest, hotfix reason and Idempotency-Key."})
    try:
        return start_hotfix(env, name, build, reason, digest, hold_revision)
    except (ReviewNotReady, RefreshWaiting) as error:
        message = RELEASES_ON_HOLD if str(error) == RELEASE_HELD else str(error)
        return Reply(status=409, body={"error": message, "next_actor": error.actor})
    except (Refused, Stopped) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": "Director"})
    except (CarriesASecret, ProductError) as error:
        return Reply(status=422, body={"error": str(error)})
    except ContainerHostError, DockerException, ProxyError, RecordError, OSError:
        return Reply(status=503, body={"error": "Could not confirm the hotfix. Retry with the same key."})


class Hotfixes(http.Controller):
    @http.route("/lanes/<product>/production/hotfix", type="http", auth="user", methods=["POST"], csrf=True)
    def hotfix(self, product: str, build: str = "", reason: str = "", hold_revision: str = "", **other: object) -> http.Response:
        if not signed_in_director():
            return json_response({"error": "Only the signed-in Director can start a hotfix."}, HTTPStatus.FORBIDDEN)
        if other:
            return json_response({"error": "Supply the tested build and hotfix reason."}, HTTPStatus.UNPROCESSABLE_CONTENT)
        return forward_operation(
            current.env,
            "hotfix",
            {
                "product": product,
                "build": build,
                "reason": reason,
                "hold_revision": hold_revision,
                "key": current.httprequest.headers.get("Idempotency-Key", ""),
            },
        )
