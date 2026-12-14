from hashlib import sha256
from http import HTTPStatus

from docker.errors import DockerException
from odoo import api, http

from launchplane.act import RefreshWaiting, Stopped
from launchplane.docker_answers import ContainerHostError
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import RELEASE_HELD, CarriesASecret, RecordError, Refused, key_digest
from launchplane.secret_boundary import JsonValue

from .backups import WebsiteInvitation
from .controllers import current, json_response
from .moves import SLUG, admit_accepted
from .operations import Reply, forward_operation
from .people import is_director
from .release_reviews import (
    ReleaseReading,
    ReviewNotReady,
    check_original,
    observe,
    publish_review,
    reply_for,
    review_for,
    valid_text,
)
from .reports import Product
from .requests import MoveRequest, RequestKey, records
from .reviews import ReleaseReview, existing_decision, review_lock
from .rollback import admit_rollback, observe_hotfix, signed_in_director
from .store import RequestStore, lock_lane, lock_request_key, try_lane_turn


def hotfix_reply(row: MoveRequest, *, replayed: bool = False) -> Reply:
    return Reply(
        status=200 if replayed else 202,
        location=f"/requests/{row.id}",
        body={"request": row.ids[0], "review": row["release_review_id"].id, "build": row.build, "stands": row.stands},
    )


def replay(env: api.Environment, product: Product, build: str, reason: str, digest: str, actor: int) -> MoveRequest:
    row: MoveRequest = records(env, RequestKey).search([("digest", "=", digest)], limit=1)["request_id"]
    if row and (
        row["product_id"] != product
        or row["release_client_id"] != product["client_id"]
        or row.build != build
        or row["asked_by_id"].id != actor
        or not row["release_review_id"].temporary_hotfix
        or row["release_review_id"].changes != reason
    ):
        raise Refused("This key belongs to another request. Use a new key.")
    return row


def start_hotfix(env: api.Environment, name: str, build: str, reason: str, digest: str) -> Reply:
    actor = env.uid
    env = env(su=True)
    product = RequestStore.registration(env, name)
    if saved := replay(env, product, build, reason, digest, actor):
        return hotfix_reply(saved, replayed=True)
    if product["releases_held"]:
        raise ReviewNotReady(RELEASE_HELD, "Control administrator")
    reading = observe(env, product, build)
    return keep_hotfix(reading, reason, digest, actor)


def keep_hotfix(reading: ReleaseReading, reason: str, digest: str, actor: int) -> Reply:
    store, proof = reading.store, reading.proof
    if isinstance(proof, WebsiteInvitation):
        raise Refused("A temporary hotfix needs a tested restore for Client-directed rollback.")
    with store.transaction() as env:
        if not is_director(env(user=actor, su=False)):
            raise Refused("Only the signed-in Director can start a hotfix.")
        lock_request_key(env, digest)
        product = store.registration(env, proof.product, proof.registration)
        review_lock(product)
        lock_lane(env, proof.product, "testing")
        lock_lane(env, proof.product, "production")
        if row := replay(env, product, proof.build, reason, digest, actor):
            return hotfix_reply(row, replayed=True)
        if product["releases_held"]:
            raise ReviewNotReady(RELEASE_HELD, "Control administrator")
        review = publish_review(env, product, reading, reason, hotfix_actor=actor)
        row = admit_accepted(store, review, proof, actor)
        records(env, RequestKey).create({"digest": digest, "request_id": row.id})
        return hotfix_reply(row)


def check_client_decision(review: ReleaseReview, *, accepting: bool) -> MoveRequest:
    if not review.temporary_hotfix:
        raise Refused("This review does not belong to a temporary hotfix.")
    if refusal := review._refusal(accepting=accepting):  # pyright: ignore[reportPrivateUsage]
        raise Refused(refusal)
    return review._request()  # pyright: ignore[reportPrivateUsage]


def decide_hotfix(env: api.Environment, review: ReleaseReview, decision: str, reason: str) -> Reply:
    product = str(review["product_id"].name)
    row = check_client_decision(review, accepting=decision == "accept")
    if decision == "reject":
        digest = sha256(f"hotfix-rejection:{review.id}".encode()).hexdigest()
        return admit_rollback(env, product, row.ids[0], digest, env.uid, rejection=reason)
    actor, number = env.uid, review.ids[0]
    store, active = observe_hotfix(env, review)
    with store.transaction() as transaction:
        client = transaction(user=actor, su=False)
        review = review_for(client, number)
        review_lock(review["product_id"])
        review = review_for(client, number)
        if existing_decision(review, actor, decision, reason):
            return reply_for(review)
        row = check_client_decision(review, accepting=True)
        lock_lane(transaction, product, "production")
        if not try_lane_turn(transaction, product, "production"):
            raise ReviewNotReady("Waiting for the production lane worker to finish.", "Lane worker")
        check_original(row, str(active.generation), str(active.build), "Client")
        review._save_decision(actor, decision, reason)  # pyright: ignore[reportPrivateUsage]
        return reply_for(review)


def hotfix_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "Only the signed-in Director can start a hotfix."})
    name, build, reason, key = (values.get(field) for field in ("product", "build", "reason", "key"))
    if (
        not isinstance(name, str)
        or not SLUG.fullmatch(name)
        or not isinstance(build, str)
        or not isinstance(reason, str)
        or not valid_text(reason)
        or not isinstance(key, str)
        or not key
        or not (digest := key_digest(key))
        or values.keys() != {"product", "build", "reason", "key"}
    ):
        return Reply(status=422, body={"error": "Supply a product, tested image digest, hotfix reason and Idempotency-Key."})
    try:
        return start_hotfix(env, name, build, reason, digest)
    except (ReviewNotReady, RefreshWaiting) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": error.actor})
    except (Refused, Stopped) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": "Director"})
    except (CarriesASecret, ProductError) as error:
        return Reply(status=422, body={"error": str(error)})
    except ContainerHostError, DockerException, ProxyError, RecordError, OSError:
        return Reply(status=503, body={"error": "Could not confirm the hotfix. Retry with the same key."})


class Hotfixes(http.Controller):
    @http.route("/lanes/<product>/production/hotfix", type="http", auth="user", methods=["POST"], csrf=True)
    def hotfix(self, product: str, build: str = "", reason: str = "", **other: object) -> http.Response:
        if not signed_in_director():
            return json_response({"error": "Only the signed-in Director can start a hotfix."}, HTTPStatus.FORBIDDEN)
        if other:
            return json_response({"error": "Supply the tested build and hotfix reason."}, HTTPStatus.UNPROCESSABLE_CONTENT)
        return forward_operation(
            current.env,
            "hotfix",
            {"product": product, "build": build, "reason": reason, "key": current.httprequest.headers.get("Idempotency-Key", "")},
        )
