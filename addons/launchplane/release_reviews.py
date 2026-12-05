from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import cast

from docker.errors import DockerException
from odoo import api, http
from odoo.http import request
from werkzeug.exceptions import Forbidden, NotFound

from launchplane.act import Lanes, Scope, Stopped
from launchplane.control_release import DIGEST
from launchplane.docker_answers import ContainerHostError
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import TraefikProxy
from launchplane.record import RETRY_RELEASE, CarriesASecret, Gate, RecordError, Refused, Stands
from launchplane.secret_boundary import JsonValue

from .backup_work import ProductionStorage
from .backups import InvitationBackup
from .boundary import process_secrets
from .controllers import current, json_response
from .hosts import default_host_record, lane_host
from .moves import SLUG, admit_accepted
from .operations import OperationsUnavailable, Reply, call_operation
from .reports import Product
from .requests import LaneRegistration, MoveRequest, records
from .reviews import ReleaseReview, client_reviews, existing_decision, review_lock
from .self_move import BedLanes
from .store import RequestStore, lock_lane

REVIEW_LIMIT = 4000


@dataclass(frozen=True)
class ReleaseReading:
    store: RequestStore
    proof: InvitationBackup
    testing: str
    baseline: str
    original: str
    hosts: tuple[int, int]


def assignments(env: api.Environment, product: Product) -> tuple[int, int]:
    lanes = records(env, LaneRegistration).search([("product_id", "=", product.id), ("name", "in", ["testing", "production"])])
    attached = {str(row.name): row["host_id"].id for row in lanes}
    default = next(iter(default_host_record(env).ids), 0)
    testing = attached.get("testing", product["host_id"].id) or default
    production = attached.get("production", product["host_id"].id) or default
    return int(testing), int(production)


def observe(env: api.Environment, product: Product, build: str) -> ReleaseReading:
    name = str(product.name)
    if not SLUG.fullmatch(name) or not DIGEST.fullmatch(build.rsplit("@", 1)[-1]):
        raise Refused("The release needs a verified immutable image.")
    testing = lane_host(env, name, "testing")
    if testing is None:
        raise Refused("Testing has no attached host.")
    hosts = assignments(env, product)
    registry, registration = env.registry, product.ids[0]
    env.cr.rollback()
    host = testing.connect(process_secrets)
    with closing(host.client):
        store = RequestStore(registry, Gate(host), host_id=testing.id, default=testing.is_default)
        lanes = BedLanes(host, TraefikProxy(host, attached_address=None if testing.is_default else testing.address), store)
        serving = lanes.testing_for_invitation(name, build)
        proof, _ = lanes.tested_proof(serving, registration, build, datetime.now(UTC))
        if proof is None:
            raise Refused("Testing needs a fresh verified backup restore before accepting this release.")
        storage = ProductionStorage.for_product(store, name)
        if storage is None:
            raise Refused("Production needs a separate backup source.")
        active = serving.active
        if active is None or not isinstance(active.generation, str):
            raise Refused("The serving testing move could not be confirmed.")
        with storage.open(host) as source:
            production = Lanes(source, storage.proxy(source), store.product).read(Scope(lane=(name, "production"), storage=False))
            original = production.lane(name, "production").active
        if original is None or not original.build or original.other_image:
            raise Refused("The build serving production could not be confirmed.")
        if original.build == build:
            raise Refused("Production already serves this build.")
        return ReleaseReading(store, proof, str(active.generation), original.build, str(original.generation), hosts)


def prepare_review(env: api.Environment, product: Product, build: str, changes: str) -> int:
    if not env.is_admin():
        raise Refused("Only an administrator can prepare a release review.")
    if not valid_text(changes):
        raise Refused("Describe the changes in plain text.")
    reading = observe(env, product, build)
    with reading.store.transaction() as transaction:
        proof = reading.proof
        product = reading.store.registration(transaction, proof.product, proof.registration)
        review_lock(product)
        if product["director_standing"] or not product["client_id"] or assignments(transaction, product) != reading.hosts:
            raise Refused("The product is no longer ready for a Client review.")
        model = records(transaction, MoveRequest)
        testing = completed(model, product, "testing", reading.testing)
        baseline = completed(model, product, "production", reading.original)
        description = reading.store.description(product)
        values = reading.store.accepted_values(transaction, proof, description)
        reading.store.gate.refuse(changes)
        reviews = cast(ReleaseReview, transaction["launchplane.release.review"])
        source = description.odoo or description.publisher
        pending = reviews.search([("product_id", "=", product.id)], limit=1)
        if (
            pending
            and not pending.decision
            and pending.build == build
            and pending.baseline == reading.baseline
            and pending["client_id"] == product["client_id"]
        ):
            return pending.ids[0]
        review = reviews.create(
            {
                "product_id": product.id,
                "client_id": product["client_id"].id,
                "testing_id": testing.id,
                "baseline_id": baseline.id,
                "backup_id": values["accepted_backup_id"],
                "build": build,
                "source": source.repository if source else build.partition("@")[0],
                "baseline": reading.baseline,
                "changes": changes,
                "invited_at": values["invited_at"],
            }
        )
        return review.ids[0]


def completed(model: MoveRequest, product: Product, lane: str, generation: str) -> MoveRequest:
    row = model.search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", lane),
            ("generation", "=", generation),
            ("stands", "=", Stands.DONE.value),
            ("work", "in", [Work.MOVE.value, Work.REFRESH.value]),
        ],
        limit=1,
    )
    if not row:
        raise Refused(f"The serving {lane} build has no completed move record.")
    return row


def valid_text(text: str) -> bool:
    return bool(text.strip()) and len(text) <= REVIEW_LIMIT and "\0" not in text


def reply_for(review: ReleaseReview, *, admitted: bool = False) -> Reply:
    row = review._request()  # pyright: ignore[reportPrivateUsage]
    decided = review["decided_at"]
    number = row.ids[0] if row else None
    return Reply(
        status=202 if admitted else 200,
        location=f"/requests/{number}" if number is not None else None,
        body={
            "review": review.ids[0],
            "decision": review.decision,
            "decided_by": review["decided_by_id"]["name"],
            "decided_at": decided.replace(tzinfo=UTC).isoformat() if isinstance(decided, datetime) else None,
            "reason": review.reason or "",
            "request": number,
            "waiting": row.wait_reason or None,
            "next_actor": row.next_actor or None,
        },
    )


def review_for(env: api.Environment, number: int) -> ReleaseReview:
    review = client_reviews(env).filtered_domain([("id", "=", number)])
    if not review:
        raise NotFound("No release review is available for this account.")
    return review


def decide(env: api.Environment, number: int, decision: str, reason: str) -> Reply:
    review = review_for(env, number)
    actor = env.uid
    if existing_decision(review, actor, decision, reason) and review._request().waiting_for != RETRY_RELEASE:  # pyright: ignore[reportPrivateUsage]
        return reply_for(review)
    accepting = decision == "accept"
    if refusal := review._refusal(accepting=accepting):  # pyright: ignore[reportPrivateUsage]
        raise Refused(refusal)
    if accepting:
        reading = observe(env, review["product_id"], str(review.build))
        return save_decision(reading.store, actor, number, decision, reason, reading)
    return save_decision(rejection_store(env, review), actor, number, decision, reason)


def rejection_store(env: api.Environment, review: ReleaseReview) -> RequestStore:
    product = str(review["product_id"]["name"])
    target = lane_host(env, product, "testing")
    if target is None:
        raise ContainerHostError("The testing host could not check the rejection.")
    env.cr.rollback()
    host = target.connect(process_secrets, reading=True)
    with closing(host.client):
        store = RequestStore(env.registry, Gate(host))
        source = ProductionStorage.for_product(store, product)
        if source is None:
            raise ContainerHostError("The production host could not check the rejection.")
        with source.open(host) as production:
            host.read_secrets()
            production.read_secrets()
    return store


def save_decision(
    store: RequestStore, actor: int, number: int, decision: str, reason: str, reading: ReleaseReading | None = None
) -> Reply:
    if (decision == "accept") != (reading is not None):
        raise Refused("Acceptance needs a verified release reading.")
    with store.transaction() as env:
        initial = review_for(env(user=actor, su=False), number)
        review_lock(initial["product_id"])
        review = review_for(env(user=actor, su=False), number)
        decided = existing_decision(review, actor, decision, reason)
        pending = review._request() if decided else records(env, MoveRequest)  # pyright: ignore[reportPrivateUsage]
        if decided and pending.waiting_for != RETRY_RELEASE:
            return reply_for(review)
        if refusal := review._refusal(accepting=decision == "accept"):  # pyright: ignore[reportPrivateUsage]
            raise Refused(refusal)
        store.gate.refuse(reason)
        if reading is not None:
            lock_lane(env, reading.proof.product, "testing")
            lock_lane(env, reading.proof.product, "production")
            proof = match_review(review, reading)
            if decided:
                return reply_for(review, admitted=store.retry_deferred_release(pending))
            admit_accepted(store, review, proof, actor)
        review._save_decision(actor, decision, reason)  # pyright: ignore[reportPrivateUsage]
        return reply_for(review, admitted=reading is not None)


def match_review(review: ReleaseReview, reading: ReleaseReading) -> InvitationBackup:
    proof = reading.proof
    product: Product = review["product_id"]
    if (
        proof.registration != product.id
        or proof.build != review.build
        or reading.baseline != review.baseline
        or assignments(review.env, product) != reading.hosts
    ):
        raise Refused("The build or tested backup changed. A new release review is needed.")
    if proof.snapshot.needs_refresh_at(datetime.now(UTC)):
        raise Refused("The tested backup is too old. Refresh testing before a new review.")
    invited = review["invited_at"]
    if not isinstance(invited, datetime):
        raise Refused("The tested backup's review time could not be confirmed.")
    return replace(proof, invited_at=invited.replace(tzinfo=UTC))


def decide_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    number, decision, reason = values.get("number"), values.get("decision"), values.get("reason", "")
    if (
        not isinstance(number, int)
        or not isinstance(decision, str)
        or not isinstance(reason, str)
        or not ((decision == "accept" and not reason) or (decision == "reject" and valid_text(reason)))
        or values.keys() - {"number", "decision", "reason"}
    ):
        return Reply(status=422, body={"error": "Choose Accept or Reject. Enter a reason for rejection."})
    try:
        return decide(env, number, decision, reason)
    except NotFound as error:
        return Reply(status=404, body={"error": error.description})
    except Refused as error:
        return Reply(status=409, body={"error": str(error)})
    except (CarriesASecret, ProductError) as error:
        return Reply(status=422, body={"error": str(error)})
    except Stopped as error:
        return Reply(status=409, body={"error": str(error)})
    except RecordError, ContainerHostError, DockerException, OSError:
        return Reply(status=503, body={"error": "Could not confirm the release. Retry this review."})


def browser_session() -> None:
    if current.session.uid != current.env.uid or "Authorization" in current.httprequest.headers:
        raise Forbidden("A signed-in Client session is required.")


def render_review(*, number: int | None = None, error: str = "", status: int = 200) -> http.Response:
    browser_session()
    reviews = review_for(current.env, number) if number is not None else client_reviews(current.env)
    shown = [row for row in reviews if (number is not None and row.decision) or row._is_current()]  # pyright: ignore[reportPrivateUsage]
    refusals = {row.id: row._refusal(accepting=True) for row in shown if not row.decision}  # pyright: ignore[reportPrivateUsage]
    reject_refusals = {row.id: row._refusal(accepting=False) for row in shown if not row.decision}  # pyright: ignore[reportPrivateUsage]
    linked = {row.id: row._request() for row in shown if row.decision}  # pyright: ignore[reportPrivateUsage]
    context = {
        "reviews": shown,
        "error": error,
        "requests": {number: row.id for number, row in linked.items()},
        "refusals": refusals,
        "reject_refusals": reject_refusals,
        "retries": {
            number
            for number, row in linked.items()
            if row.waiting_for == RETRY_RELEASE and row.stands == Stands.WORKING and not row.release_retry
        },
    }
    response = request.render("launchplane.release_review_page", context, status=status)  # pyright: ignore[reportUnknownMemberType]
    response.headers["Cache-Control"] = "no-store"
    return response


class ReleaseReviews(http.Controller):
    @http.route("/release-reviews", type="http", auth="user", methods=["GET"])
    def review(self) -> http.Response:
        return render_review()

    @http.route("/release-reviews/<int:number>/decision", type="http", auth="user", methods=["POST"], csrf=True)
    def decision(self, number: int, **values: JsonValue) -> http.Response:
        browser_session()
        try:
            reply = call_operation(current.env, "release_decision", values | {"number": number}, seconds=45)
        except OperationsUnavailable:
            reply = Reply(status=503, body={"error": "Could not confirm the release decision. Retry this review."})
        body = reply.body if isinstance(reply.body, dict) else {}
        if "application/json" not in current.httprequest.headers.get("Accept", ""):
            current.env.cr.rollback()
            return render_review(number=number, error=str(body.get("error") or ""), status=reply.status)
        response = json_response(body, HTTPStatus(reply.status))
        if reply.location:
            response.headers["Location"] = reply.location
        return response
