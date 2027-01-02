import logging
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from threading import Event
from typing import Literal

from docker.errors import DockerException
from markupsafe import Markup
from odoo import api, fields, http, models
from odoo.exceptions import AccessError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import Error as DatabaseError
from werkzeug.exceptions import Forbidden, NotFound

from launchplane.act import Lanes, RefreshWaiting, Scope, Stopped
from launchplane.adoption import Adoption, prepare_rehearsal, read_adoption, read_old_site
from launchplane.container_host import ContainerHost
from launchplane.control_release import DIGEST
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.git_host import GitHostError, linked_change_body
from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import LaneReading, RunningInstance, Verdict, WrittenRoute
from launchplane.judge import Work, serving_data_set
from launchplane.odoo import Odoo
from launchplane.product import Product as ProductDescription
from launchplane.product import ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import (
    RELEASE_HELD,
    REQUEST_CONTAINS_PRIVATE_VALUE,
    SITE_ARCHIVED,
    Asked,
    CarriesASecret,
    Gate,
    RecordError,
    Refused,
    Stands,
)
from launchplane.secret_boundary import JsonValue
from launchplane.steps import Outcome
from launchplane.worker import SECONDS_BEFORE_TAKING_UP_AGAIN

from .backup_work import (
    ProductionStorage,
    can_replace_with,
    closed_release,
    current_production,
    failed_to_reopen,
    never_switched,
)
from .backups import (
    AdoptionInvitation,
    Backup,
    FirstProductionInvitation,
    InvitationBackup,
    ReleaseAddresses,
    ReleaseInvitation,
    TakeoverInvitation,
    WebsiteInvitation,
)
from .boundary import process_secrets
from .client import is_client
from .controllers import current, has_browser_session, json_response
from .description import goes_offline, site_or_bot
from .hosts import default_host_record, lane_host
from .merges import ReleaseChange, client_note, note_title, read_changes, without_form_words
from .moves import SLUG, admit_accepted, release_blocker, review_work
from .operations import OperationsUnavailable, Reply, call_operation
from .people import has_group, is_director, is_director_client, is_seat, production_id, who_acts
from .release_time import replacing_line, time_ahead
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from .requests import (
    AttemptRecord,
    LaneRegistration,
    MoveRequest,
    client_time,
    is_unopened_release,
    records,
    release_check,
    wait_fingerprint,
    waits_for_other_backup,
    was_set_aside,
    why_not_started,
)
from .reviews import (
    COUNTED,
    RELEASE_ALREADY_DECIDED,
    RELEASE_REJECTED,
    RELEASE_ROLLED_BACK,
    RELEASE_STARTED,
    RELEASE_SWITCHING,
    RELEASE_USE_CHANGED,
    REVIEW_REPLACED,
    ReleaseReview,
    client_reviews,
    current_review,
    existing_decision,
    has_standing_acceptance,
    open_rejection_incidents,
    review_lock,
    standing_yes,
    uses_standing_acceptance,
    was_told,
)
from .self_move import BedLanes, InvitationCheck
from .store import (
    CLEAR_RELEASE_WINDOW,
    KEEPS_HOTFIX,
    RequestStore,
    has_testing_left,
    is_late,
    is_planned,
    lock_lane,
    lock_requests,
    try_lane_turn,
    waits_for_release_window,
)

REVIEW_LIMIT = 4000
CHECKING_REVIEW = "Checking the release review."
NOT_TOLD = "The Client has not been told about this release yet."
CHECKING_ON_FRESH_DATA = "Checking it on fresh data first."
REVIEW_WINDOW = timedelta(hours=24)
REVIEW_EXPIRED = "This review expired. Ask us to send it again."
RELEASE_UNAVAILABLE = "Could not confirm the release."
DECISION_UNAVAILABLE = "Could not confirm the release decision. Retry this review."
# Changing a no is an answer of its own, so an ordinary yes that arrives late never undoes a newer no.
AFTER_ALL = "accept_after_all"
CANNOT_GO_LIVE = "This version can't go live anymore."
ASKED_AGAIN = "We need to check this version again first. It takes a few minutes, and then we ask you once more."
CHECK_FAILED = "This version didn't pass its new check."
REASON_NOT_SAVED = "Stopped while the server was away. The reason wasn't saved."
REJECTION_OUTAGE_MESSAGE = "We can't reach your site and we've been alerted. Your answer was not saved."
RELEASE_INPUT = "Choose Accept or Reject. Enter a reason for Reject."
REVIEW_CLIENT_CHANGED = "The product's Client review changed. Request a new release review."
ASK_AGAIN = "Launchplane was updated while this release waited. Request it again."
CLIENT_CHANGED = "Ask again for a release to the product's current Client."
HOTFIX_WITHOUT_FALLBACK = "There's no earlier version to go back to, so this fix stays live. We'll read your answer."
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReleaseReading:
    store: RequestStore
    proof: ReleaseInvitation
    testing: str
    baseline: str
    original: str
    hosts: tuple[int, int]
    observed_after: int = 0
    closed_generation: str = ""
    addresses: ReleaseAddresses | None = None
    testing_settings: str = ""


def assignments(env: api.Environment, product: Product) -> tuple[int, int]:
    lanes = records(env, LaneRegistration).search([("product_id", "=", product.id), ("name", "in", ["testing", "production"])])
    attached = {str(row.name): row["host_id"].id for row in lanes}
    default = next(iter(default_host_record(env).ids), 0)
    testing = attached.get("testing", product["host_id"].id) or default
    production = attached.get("production", product["host_id"].id) or default
    return int(testing), int(production)


def serving_testing(lanes: BedLanes, testing: LaneReading, *, check_parts: bool) -> tuple[str, str]:
    active = testing.active
    if active is None or not isinstance(active.generation, str):
        raise Refused("Launchplane can't tell which version passed its checks in Testing.")
    if check_parts:
        lanes.require_fit_testing(testing, lanes.store.product_on_testing(active.generation))
    return active.generation, active.settings_revision or ""


def observe(
    env: api.Environment,
    product: Product,
    build: str,
    *,
    inviting: bool = False,
    invited_at: datetime | None = None,
    hotfix: bool = False,
    check_parts: bool = False,
) -> ReleaseReading:
    name = str(product.name)
    description = RequestStore.description(product)
    stateless = description.guest_backup_only
    address = None if description.single_instance else product.sudo()["public_address"] or None
    if not stateless and description.database is None:
        raise ReviewNotReady("A website with stored files needs testing restore support before release.", "Release requester")
    if not SLUG.fullmatch(name) or not DIGEST.fullmatch(build.rsplit("@", 1)[-1]):
        raise Refused("The release needs a verified immutable image.")
    testing = lane_host(env, name, "testing")
    if testing is None:
        raise Refused("Testing has no attached host.")
    hosts = assignments(env, product)
    observed_after = last_switch(product)
    adoption_candidate = not hotfix and awaits_adoption(product, description)
    plain_takeover = stateless and not description.single_instance and not hotfix and product["production_use"] == LIVE
    adopted_settings = adoption_settings(env, product, description).settings_revision if adoption_candidate else ""
    use = product["production_use"]
    first_production = inviting and use == PRELAUNCH
    registry, registration = env.registry, product.ids[0]
    env.cr.rollback()
    host = testing.connect(process_secrets, reading=True)
    with closing(host.client):
        store = RequestStore(registry, Gate(host), host_id=testing.id, default=testing.is_default)
        lanes = BedLanes(host, TraefikProxy(host, attached_address=None if testing.is_default else testing.address), store)
        serving = lanes.testing_for_invitation(
            name, build, stateless=stateless, wait_for_start=first_production and description.odoo is not None
        )
        storage = ProductionStorage.for_product(store, name)
        if storage is None:
            raise Refused("Production needs a separate backup source.")
        testing_generation, testing_settings = serving_testing(lanes, serving, check_parts=check_parts)
        # Who may call a bot directly is part of the release, but not of its settings.
        if description.bridge:
            testing_settings = ""
        with storage.open(host, reading=True) as source:
            production = Lanes(source, storage.proxy(source), store.product).read(Scope(lane=(name, "production"), storage=False))
            lane = production.lane(name, "production")
            host.read_secrets()
            source.read_secrets()
            addresses = ReleaseAddresses(
                url=address,
                previous_host=lane.route.public_host,
                alias=description.production_alias,
                previous_alias=lane.route.alias,
            )
            proof = observe_old_site(source, lane, registration, build, addresses, invited_at, adopted_settings, plain_takeover)
            if proof is not None:
                return ReleaseReading(
                    store, proof, testing_generation, "", "", hosts, addresses=addresses, testing_settings=testing_settings
                )
        if first_production and lane.is_unopened():
            check_prelaunch_testing(lanes, description.odoo, serving)
            proof = FirstProductionInvitation(registration, name, build, datetime.now(UTC))
            return ReleaseReading(store, proof, testing_generation, "", "", hosts, addresses=addresses)
        original, closed_generation = release_origin(product, lane, build, hotfix=hotfix)
        if not original.settings_revision:
            raise ReviewNotReady("Confirm the settings serving production before release.", "Production operator")
        original_build = str(original.build)
        if original_build == build and use != FIRST_LIVE_RELEASE and not addresses.changed:
            raise ReviewNotReady("Production already serves this build.", "Release requester")
        proof = invitation_evidence(
            lanes,
            serving,
            original,
            registration,
            build,
            stateless=stateless,
            inviting=inviting,
            invited_at=invited_at,
            hotfix=hotfix,
        )
        return ReleaseReading(
            store,
            proof,
            testing_generation,
            original_build,
            str(original.generation),
            hosts,
            observed_after,
            closed_generation,
            addresses,
            testing_settings,
        )


def adoption_settings(env: api.Environment, product: Product, description: ProductDescription) -> ProductDescription:
    settings = RequestStore.production_lane_settings(env, product.ids[0])
    return RequestStore.with_production_private_settings(description.with_lane_size(settings), settings)


def observe_adoption(
    source: ContainerHost, lane: LaneReading, registration: int, build: str, addresses: ReleaseAddresses, settings: str
) -> Adoption | None:
    if not settings or lane.route.in_maintenance or lane.instances:
        return None
    try:
        proof = read_adoption(source, lane, registration=registration, build=build, address=addresses.url, settings=settings)
    except ContainerHostError as error:
        raise ReviewNotReady(str(error), "Production operator") from error
    if proof and addresses.alias != addresses.previous_alias:
        reason = "Stage the production alias before takeover."
        raise ReviewNotReady(reason, "Production operator")
    return proof


def observe_old_site(
    source: ContainerHost,
    lane: LaneReading,
    registration: int,
    build: str,
    addresses: ReleaseAddresses,
    invited_at: datetime | None,
    adopted_settings: str,
    plain: bool,
) -> TakeoverInvitation | AdoptionInvitation | None:
    at = invited_at or datetime.now(UTC)
    if not plain:
        adoption = observe_adoption(source, lane, registration, build, addresses, adopted_settings)
        return AdoptionInvitation(registration, lane.product, build, at, adoption) if adoption else None
    try:
        old_site = read_old_site(source, lane, build)
    except ContainerHostError as error:
        raise ReviewNotReady(str(error), "Production operator") from error
    if old_site and not lane.is_unopened(old_site=old_site):
        reason = "Production has managed parts beside the old site. Retire them before its takeover."
        raise ReviewNotReady(reason, "Production operator")
    if old_site and addresses.changed:
        reason = "Stage the old site's route for the product's public address and alias before its takeover."
        raise ReviewNotReady(reason, "Production operator")
    return TakeoverInvitation(registration, lane.product, build, at, old_site) if old_site else None


# What a review binds of a site Launchplane did not start.
def taken_over(proof: ReleaseInvitation) -> dict[str, object] | Literal[False]:
    if isinstance(proof, TakeoverInvitation):
        return proof.old_site.model_dump(mode="json")
    return proof.adoption.model_dump(mode="json") if isinstance(proof, AdoptionInvitation) else False


def release_origin(product: Product, lane: LaneReading, build: str, *, hotfix: bool) -> tuple[RunningInstance, str]:
    if not hotfix or not lane.route.in_maintenance:
        return current_production(lane), ""
    failed, original = closed_release(product, lane)
    if not can_replace_with(failed, build):
        raise ReviewNotReady("Put a different fix on Testing and let it pass its checks.", "Testing operator")
    return original, str(failed.generation)


def check_prelaunch_testing(lanes: BedLanes, odoo: Odoo | None, testing: LaneReading) -> None:
    if odoo is None:
        return
    if odoo.first_start is None:
        raise ReviewNotReady("Configure Odoo first start before releasing to an empty guest.", "Product maintainer")
    if not lanes.testing_initialized(testing):
        raise ReviewNotReady("Deploy testing from a clean Odoo first start before opening production.", "Testing operator")


def invitation_evidence(
    lanes: BedLanes,
    testing: LaneReading,
    production: RunningInstance,
    registration: int,
    build: str,
    *,
    stateless: bool,
    inviting: bool,
    invited_at: datetime | None,
    hotfix: bool = False,
) -> ReleaseInvitation:
    at = invited_at or datetime.now(UTC)
    if stateless:
        if production.data_set is not None:
            raise ReviewNotReady("Production still has a data set. Verify the product's release configuration.", "Testing operator")
        return WebsiteInvitation(registration, production.product, build, at)
    if hotfix:
        data_set = serving_data_set(testing)
        if testing.active is None or not isinstance(data_set, str):
            raise ReviewNotReady("Confirm the data serving testing.", "Testing operator")
        return InvitationBackup(registration, production.product, build, testing.active.settings_revision or data_set, None, at)
    if inviting:
        return lanes.invitation_backup(production.product, build, at, defer=True, testing=testing, production=production)
    proof = lanes.tested_proof(testing, registration, build, at, production=production)
    if proof is None:
        raise ReviewOutdated("This version needs a new check on fresh data. Request the release again.", "Release requester")
    return proof


class ReviewNotReady(Refused):
    def __init__(self, reason: str, actor: str) -> None:
        super().__init__(reason)
        self.actor = actor


# The version may be good, but what was checked for this question no longer proves it.
class ReviewOutdated(ReviewNotReady):
    pass


def prepare_review(env: api.Environment, product: Product, build: str, changes: str) -> int:
    if not env.is_admin():
        raise Refused("Only an administrator can prepare a release review.")
    if not valid_release_notes(changes):
        raise Refused("Describe the changes in plain text.")
    reading = observe(env, product, build)
    with reading.store.transaction() as transaction:
        product = reading.store.registration(transaction, reading.proof.product, reading.proof.registration)
        review_lock(product)
        review = publish_review(transaction(user=env.uid, su=True), product, reading, changes)
        return review.ids[0]


def last_switch(product: Product) -> int:
    scope = fields.Domain([("product_id", "=", product.id), ("lane", "=", "production")])
    scope &= fields.Domain(
        ["|", ("release_verdict", "=", Verdict.COMMITTED), "&", ("work", "=", Work.RETIRE), ("stands", "=", Stands.DONE)]
    )
    latest = records(product.env, MoveRequest).search(scope, order="id desc", limit=1)
    return next(iter(latest.ids), 0)


def check_original(row: MoveRequest, generation: str, build: str, observed_after: int, actor: str) -> None:
    if (row.generation, row.build) != (generation, build) or last_switch(row["product_id"]) > max(row.ids[0], observed_after):
        raise ReviewNotReady("Production changed. Check the current release and retry.", actor)


def review_baseline(env: api.Environment, product: Product, reading: ReleaseReading, hotfix: bool) -> MoveRequest:
    model = records(env, MoveRequest)
    if isinstance(reading.proof, TakeoverInvitation):
        return model.browse()
    if isinstance(reading.proof, AdoptionInvitation):
        if hotfix or product["production_use"] != LIVE or last_switch(product):
            raise ReviewNotReady("Production already has a release. Confirm the serving build.", "Production operator")
        return model.browse()
    if isinstance(reading.proof, FirstProductionInvitation):
        if hotfix or product["production_use"] != PRELAUNCH:
            raise ReviewNotReady("Production already has a release. Confirm the serving build.", "Production operator")
        return model.browse()
    baseline = completed(model, product, "production", reading.original)
    # A handover ends the closed request first, and that can record its switch. The Director has seen that request.
    closed = model.search([("product_id", "=", product.id), ("generation", "=", reading.closed_generation or False)], limit=1)
    seen = max([reading.observed_after, *closed.ids])
    check_original(baseline, reading.original, reading.baseline, seen, "Director" if hotfix else "Release requester")
    return baseline


def publish_review(
    env: api.Environment,
    product: Product,
    reading: ReleaseReading,
    changes: str,
    intent: MoveRequest | None = None,
    *,
    hotfix_actor: int | None = None,
) -> ReleaseReview:
    proof = reading.proof
    addresses = reading.addresses.model_dump(mode="json") if reading.addresses else False
    adoption = taken_over(proof)
    if (hotfix_actor is not None and product["production_use"] != LIVE) or (
        product["production_use"] == PRELAUNCH and intent is None
    ):
        raise Refused("Request a Prelaunch release from testing. A temporary hotfix needs a Live product.")
    if (
        (intent is None and hotfix_actor is None and is_director_client(product["client_id"]))
        or not product["client_id"]
        or assignments(env, product) != reading.hosts
    ):
        raise Refused("The product is no longer ready for a Client review.")
    if not try_lane_turn(env, proof.product, "production"):
        raise ReviewNotReady("Production is being changed. Request the review again when it finishes.", "Release requester")
    model = records(env, MoveRequest)
    testing = completed(model, product, "testing", reading.testing)
    baseline = review_baseline(env, product, reading, hotfix_actor is not None)
    description = reading.store.description(product)
    values = reading.store.accepted_values(env, proof, description, serving=baseline)
    reading.store.gate.refuse(changes)
    opener = intent["asked_by_id"] if intent is not None else env.user
    asker = (intent["release_asked_by_id"] or opener) if intent is not None else opener
    earlier_opener = opener.id if opener and opener != asker else False
    source_link = intent.release_source if intent is not None else False
    reviews = records(env, ReleaseReview)
    production_use = product["production_use"]
    pending = current_review(reviews, product, product["client_id"])
    if hotfix_actor is not None and not RequestStore.replaced_an_accepted_release(baseline):
        reading.store.checked_acceptance(
            baseline, missing_acceptance="A temporary hotfix needs an earlier verified Client-accepted release."
        )
    if intent is not None:
        decided = reviews.search(
            [
                *COUNTED,
                ("product_id", "=", product.id),
                ("build", "=", proof.build),
                ("decision", "!=", False),
                ("production_use", "=", production_use),
                ("client_id", "=", product["client_id"].id),
            ],
            limit=1,
        )
        if (
            decided
            and not decided.asks_again
            and decided["addresses"] == addresses
            and decided.sudo()["adoption"] == adoption
            and reusable_decision(decided, pending, baseline, intent)
            and not decided._superseded()  # pyright: ignore[reportPrivateUsage]
        ):
            return decided
    if (
        pending
        and hotfix_actor is None
        and not pending.temporary_hotfix
        and not pending.decision
        and not review_expired(pending)
        and pending.build == proof.build
        and pending["addresses"] == addresses
        and pending.sudo()["adoption"] == adoption
        and (pending.baseline or "") == reading.baseline
        and pending["client_id"] == product["client_id"]
        and is_same_testing(pending, reading)
        and pending["baseline_id"] == baseline
        and pending["backup_id"].id == values["accepted_backup_id"]
        and (intent is None or (pending["asked_by_id"] == asker and pending.source_link == source_link))
    ):
        return pending
    source = description.publishing_source
    review = reviews.create(
        {
            "product_id": product.id,
            "client_id": product["client_id"].id,
            "production_use": production_use,
            "asked_by_id": hotfix_actor or asker.id,
            "temporary_hotfix": hotfix_actor is not None,
            "relayed_by_id": earlier_opener,
            "source_link": source_link,
            "testing_id": testing.id,
            "testing_settings": reading.testing_settings,
            "baseline_id": baseline.id,
            "backup_id": values["accepted_backup_id"],
            "build": proof.build,
            "source": source.repository if source else proof.build.partition("@")[0],
            "baseline": reading.baseline,
            "addresses": addresses,
            "adoption": adoption,
            "changes": changes,
            "invited_at": values["invited_at"],
        }
    )
    wanted = [("product_id", "=", product.id), ("client_id", "=", review["client_id"].id), ("build", "=", review.build)]
    reviews.search([*wanted, ("asks_again", "=", True)]).write({"reopened_review_id": review.id, "asks_again": False})
    return review


def reusable_decision(review: ReleaseReview, latest_review: ReleaseReview, baseline: MoveRequest, intent: MoveRequest) -> bool:
    if review["reopened_review_id"]:
        return False
    if review.decision == "reject":
        return True
    if uses_standing_acceptance(review):
        return False
    move = review._request()  # pyright: ignore[reportPrivateUsage]
    if not is_new_release_intent(intent, move):
        return True
    if move.stands == Stands.DONE and move.release_verdict == Verdict.COMMITTED:
        return True
    if not can_retry_before_switch(move):
        return False
    reviewed_baseline: MoveRequest = review["baseline_id"]
    return review.ids == latest_review.ids and reviewed_baseline.ids == baseline.ids and str(review.baseline) == str(baseline.build)


def has_current_client(intent: MoveRequest) -> bool:
    return bool(intent["release_client_id"] and intent["release_client_id"] == intent["product_id"]["client_id"])


def opening_refusal(intent: MoveRequest, product: Product) -> str | None:
    if not product.active:
        return SITE_ARCHIVED
    if not has_current_client(intent):
        return CLIENT_CHANGED
    if intent.release_production_use != product.production_use:
        return "Production use changed. Request the tested build again."
    if intent.lane == "testing" and has_standing_acceptance(product):
        return ASK_AGAIN
    # A hotfix, a rollback, a key change or a retirement went first. Opening now would undo it.
    if intent.lane == "production" and last_switch(product) > intent.ids[0]:
        return "Production changed before this release could start. Request it again."
    return None


@dataclass(frozen=True)
class Opening:
    intent: int
    reading: ReleaseReading | None = None
    reason: str = ""
    actor: str = ""
    check: Asked | None = None
    retry: bool = False


def requested_release(row: MoveRequest, build: str) -> MoveRequest:
    if row.lane != "testing" or not row["product_id"] or not build:
        return row.browse()
    if row.work == Work.MOVE:
        return (
            row
            if row.release_changes and (row["asked_by_id"] or row["release_asked_by_id"]) and row.build == build
            else row.browse()
        )
    if row.work not in (Work.REFRESH, Work.CHECK):
        return row.browse()
    intent = row.search(
        [
            ("product_id", "=", row["product_id"].id),
            ("lane", "=", "testing"),
            ("work", "=", Work.MOVE),
            ("stands", "=", Stands.DONE),
            ("build", "=", build),
            ("saved_release_changes", "!=", False),
        ],
        order="id desc",
        limit=1,
    )
    if not intent or not is_request_open(intent):
        return row.browse()
    if has_standing_acceptance(row["product_id"]) and saved_invitation(intent).get("check") != row.id:
        return row.browse()
    return intent


def plan_opening(store: RequestStore, attempt: int, build: str, decided: Verdict | None) -> Opening | None:
    with store.transaction() as env:
        attempt_row = records(env, AttemptRecord).browse(attempt)
        row: MoveRequest = attempt_row["request_id"]
        if attempt_row.ended or row.stands != Stands.WORKING or row.cancel_asked_at:
            return None
        if row.work == Work.REFRESH and decided is not Verdict.COMMITTED:
            return None
        intent = requested_release(row, build)
        if not intent:
            return None
        return read_opening(intent, build, inviting=row.work == Work.MOVE)


def read_opening(intent: MoveRequest, build: str, *, inviting: bool) -> Opening:
    number = intent.ids[0]
    product: Product = intent["product_id"]
    if refusal := opening_refusal(intent, product):
        return Opening(number, reason=refusal, actor="Release requester")
    try:
        if inviting:
            rehearse_if_needed(intent.env, product, build)
        # A request on testing had its parts checked by the move itself.
        parts = intent.lane == "production"
        return Opening(number, observe(intent.env, product, build, inviting=inviting, check_parts=parts))
    except InvitationCheck as error:
        return Opening(number, check=error.asked)
    except (RefreshWaiting, ReviewNotReady) as error:
        return Opening(number, reason=str(error), actor=error.actor, retry=isinstance(error, RefreshWaiting))
    except (Refused, Stopped, ProductError) as error:
        return Opening(number, reason=str(error), actor="Release requester")
    except DockerException, ContainerHostError, ProxyError, OSError:
        return Opening(number, reason="Could not confirm testing and production for a review.", actor="Testing operator", retry=True)


def awaits_adoption(product: Product, description: ProductDescription) -> bool:
    return product["production_use"] == LIVE and description.database is not None and not last_switch(product)


def rehearse_if_needed(env: api.Environment, product: Product, build: str) -> None:
    description = RequestStore.description(product)
    if not awaits_adoption(product, description) or not product["public_address"]:
        return
    storage = ProductionStorage.for_registration(product)
    if storage is None:
        return
    name = str(product.name)
    description = adoption_settings(env, product, description)
    image = description.database
    if image is None:
        return
    registration = product.ids[0]
    address = str(product["public_address"])
    registry = env.registry
    env.cr.rollback()
    with closing(storage.attached.connect(process_secrets)) as host:
        lane = (
            Lanes(host, storage.proxy(host), lambda _product: description)
            .read(Scope(lane=(name, "production"), storage=False))
            .lane(name, "production")
        )
        if not isinstance(lane.route.file, WrittenRoute) or lane.route.in_maintenance or lane.instances:
            return
        if not host.lane_storage().overlay("adoption-profile", f"adopt-{name}", "record"):
            return
        store = RequestStore(registry, Gate(host), host_id=storage.attached.id)
        rehearse_on_host(
            store,
            partial(
                prepare_rehearsal,
                host,
                lane,
                registration=registration,
                build=build,
                address=address,
                settings=description.settings_revision,
                image=image.image,
                keeps_files=description.run.files is not None,
            ),
        )


def rehearse_on_host(
    store: RequestStore,
    prepare: Callable[..., None],
) -> None:
    with store.turn("launchplane", "adoption-rehearsal") as held:
        if not held:
            raise RefreshWaiting("Another rehearsal is using the worker. Launchplane will try again.", "Launchplane")

        def hold() -> None:
            if not held():
                raise ContainerHostError("The worker lost the adoption rehearsal turn.")

        try:
            prepare(hold=hold)
        except ContainerHostRefused as error:
            raise ReviewNotReady(str(error), "Production operator") from error
        except ValueError as error:
            raise ReviewNotReady("The legacy rehearsal profile or its host readback is invalid.", "Production operator") from error


def keep_latest_opening(row: MoveRequest, *, due_by: datetime | None = None) -> bool:
    if not row.retry_at or (due_by is not None and row.retry_at > due_by):
        return False
    latest = row.search(
        [
            ("product_id", "=", row["product_id"].id),
            ("lane", "=", "testing"),
            ("stands", "=", Stands.DONE),
            ("saved_release_changes", "!=", False),
        ],
        order="ended_at desc nulls last, id desc",
        limit=1,
    )
    if latest != row or not is_request_open(row):
        row.retry_at = False
        return False
    return True


def reconcile_opening(store: RequestStore) -> None:
    try:
        retry_due_opening(store)
    except Exception as error:  # noqa: BLE001
        _logger.warning("Could not retry opening a release review (%s). Lane work can continue.", type(error).__name__)


def is_ready_to_open(row: MoveRequest, now: datetime) -> bool:
    due = not row.retry_at or row.retry_at <= now
    return (
        is_unopened_release(row)
        and due
        and not is_late(row, now)
        and release_check(row).stands not in (Stands.WAITING, Stands.WORKING)
    )


def retry_due_opening(store: RequestStore) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    with store.transaction() as env:
        asked = fields.Domain([*store.on_host(), ("saved_release_changes", "!=", False)])
        finished = fields.Domain([("lane", "=", "testing"), ("stands", "=", Stands.DONE), ("retry_at", "<=", now)])
        waiting = fields.Domain([("lane", "=", "production"), ("stands", "=", Stands.WAITING), ("release_review_id", "=", False)])
        due = records(env, MoveRequest).search(asked & (finished | waiting), order="retry_at,id")
        candidates = [(row.ids[0], str(row.product)) for row in due if row.lane == "testing" or is_ready_to_open(row, now)]
    for number, name in candidates:
        with store.turn(name, "testing") as held, store.transaction() as env:
            row = records(env, MoveRequest).browse(number)
            if not held:
                continue
            if not (is_ready_to_open(row, now) if row.lane == "production" else keep_latest_opening(row, due_by=now)):
                continue
            retry = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN)
            row.retry_at = retry
            observed_after = next(iter(store.last_turn_attempt(row["product_id"], "testing").ids), 0)
        reopen_after_read(store, number, name, retry, observed_after)
        return


def reopen_after_read(store: RequestStore, number: int, name: str, retry: datetime, observed_after: int) -> None:
    with store.transaction() as env:
        opening = read_due_opening(records(env, MoveRequest).browse(number))
    with store.turn(name, "testing") as held:
        if not held:
            return
        with store.transaction() as env:
            row = records(env, MoveRequest).browse(number)
            review_lock(row["product_id"])
            lock_lane(env, name, "testing")
            lock_requests(row)
            has_proof = opening.reading is not None or opening.check is not None
            still_open = is_unopened_release if row.lane == "production" else keep_latest_opening
            if (
                (has_proof or row.retry_at == retry)
                and still_open(row)
                and next(iter(store.last_turn_attempt(row["product_id"], "testing").ids), 0) == observed_after
            ):
                if row.lane == "production":
                    open_release(store, row, opening)
                else:
                    save_opening(row, opening, store, claimed_retry=retry)


def read_due_opening(row: MoveRequest) -> Opening:
    check = release_check(row)
    if not check:
        return read_opening(row, str(row.build), inviting=True)
    if check.stands != Stands.DONE:
        reason = f"The version did not pass on fresh data. {check.error or ''}".strip()
        return Opening(row.ids[0], reason=reason, actor="Testing operator")
    return read_opening(row, str(row.build), inviting=False)


def wait_to_open(
    store: RequestStore, row: MoveRequest, reason: str, actor: str, *, retry_at: datetime | Literal[False] = False
) -> None:
    error = str(store.gate.clean(reason))
    row.write(
        {
            "error": error,
            "wait_error_digest": wait_fingerprint(error),
            "waiting_since": row.waiting_since or datetime.now(UTC).replace(tzinfo=None),
            "waiting_for": actor,
            "retry_at": retry_at,
        }
    )


def open_release(store: RequestStore, row: MoveRequest, opening: Opening) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        if opening.check is not None:
            row["answer"] = {"release_review": store.invitation_check(row.env, opening.check, row["product_id"].id)}
            wait_to_open(store, row, CHECKING_ON_FRESH_DATA, "Launchplane")
        elif opening.retry:
            retry_at = now + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN)
            wait_to_open(store, row, opening.reason, opening.actor, retry_at=retry_at)
        elif opening.reading is None:
            raise ReviewNotReady(opening.reason, opening.actor)
        else:
            with row.env.cr.savepoint():
                release_with_standing_acceptance(store, row, opening.reading)
    except (Refused, CarriesASecret, ProductError) as error:
        reason = store.gate.clean(str(error))
        actor = error.actor if isinstance(error, ReviewNotReady) else "Release requester"
        answer = {"release_review": {"waiting": reason, "next_actor": actor}}
        ended = CLEAR_RELEASE_WINDOW | {"retry_at": False, "release_verdict": Verdict.NONE.value}
        row.record_end(Stands.FAILED, ended | {"answer": answer, "error": reason}, at=now)


def notify_client(review: ReleaseReview, intent: MoveRequest) -> int | None:
    partner: models.BaseModel = review["client_id"]
    body = Markup('<p>%s: %s <a href="/release-reviews/%s">Open</a></p>') % (
        review["product_id"].display_name,
        "Urgent fix is live. Keep or reject it." if review.temporary_hotfix else "New release to review.",
        review.ids[0],
    )
    return notify_release_account(intent, partner, partner["user_ids"], body)


def notify_release_account(
    intent: MoveRequest, partner: models.BaseModel, accounts: models.BaseModel, body: Markup, *, private: bool = False
) -> int | None:
    users = accounts.filtered(
        lambda user: (
            user["active"]
            and not has_group(intent.env(user=user.ids[0], su=False), "launchplane.group_agent")
            and intent.with_user(user).has_access("read")
        )
    )
    if not users:
        return None
    message = intent.env["mail.message"].create(
        {
            "model": "launchplane.request",
            "res_id": intent.id,
            "message_type": "user_notification" if private else "comment",
            "subtype_id": intent.env.ref("mail.mt_note" if private else "mail.mt_comment").id,
            "partner_ids": [fields.Command.link(partner.ids[0])],
            "body": body,
        }
    )
    recipient = users.filtered(lambda user: message.with_user(user).has_access("read"))[:1]
    if not recipient:
        message.unlink()
        return None
    intent._notify_thread_by_inbox(message, [{"id": partner.id, "uid": recipient.id, "notif": "inbox"}])  # pyright: ignore[reportPrivateUsage,reportUnknownMemberType,reportAttributeAccessIssue]
    return message.ids[0]


def own_origin(env: api.Environment) -> str:
    # noinspection PyUnresolvedReferences
    return str(env(su=True)["ir.config_parameter"].get_str("web.base.url")).rstrip("/")  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]


# The Client may have changed that answer while the second try ran, so it counts only as it stands now.
def keeps_first_yes(row: MoveRequest) -> bool:
    review: ReleaseReview = row["release_review_id"]
    if not review["first_review_id"]:
        return False
    first = standing_yes(row)
    review["first_review_id"] = first
    if first:
        review.write({name: first[name] for name in ("decision", "reason", "decided_by_id", "decided_at")})
    return bool(first)


def tell_hotfix_client(row: MoveRequest) -> None:
    review: ReleaseReview = row["release_review_id"]
    if keeps_first_yes(row):
        return
    if (
        review.temporary_hotfix
        and not review["notice_id"]
        and review["client_id"] == row["product_id"]["client_id"]
        and (notice := notify_client(review, row))
    ):
        review["notice_id"] = notice


def opening_result(store: RequestStore, opening: Opening, intent: MoveRequest) -> dict[str, JsonValue]:
    env = intent.env
    product: Product = intent["product_id"]
    if refusal := opening_refusal(intent, product):
        return {"waiting": refusal, "next_actor": "Release requester"}
    if opening.check is not None:
        try:
            return store.invitation_check(env, opening.check, product.ids[0])
        except (Refused, CarriesASecret, ProductError) as error:
            return {"waiting": str(error), "next_actor": "Control administrator"}
    if opening.reading is None:
        return {"waiting": opening.reason, "next_actor": opening.actor}
    try:
        with env.cr.savepoint():
            review = publish_review(env, product, opening.reading, str(intent.release_changes), intent)
            if review.decision == "accept":
                retry_accepted_release(store, review, intent)
                return decision_state(review, env)
    except ReviewNotReady as error:
        return {"waiting": str(error), "next_actor": error.actor}
    except (Refused, CarriesASecret) as error:
        return {"waiting": str(error), "next_actor": "Release requester"}
    return opened_review(review, intent)


def can_retry_before_switch(row: MoveRequest) -> bool:
    if row.release_switch_sent:
        return False
    if row.stands == Stands.FAILED:
        return row.release_verdict == Verdict.NONE
    return row.stands == Stands.CANCELLED and (row.release_verdict == Verdict.ABANDONED or not row["attempt_ids"])


def is_new_release_intent(intent: MoveRequest, previous: MoveRequest) -> bool:
    if not previous:
        return True
    asked = intent["create_date"]
    ended = previous.ended_at
    return intent.ids[0] > previous.ids[0] and isinstance(asked, datetime) and isinstance(ended, datetime) and asked > ended


def was_released_since(intent: MoveRequest) -> bool:
    released = intent.search(
        [
            ("product_id", "=", intent["product_id"].id),
            ("lane", "=", "production"),
            ("build", "=", intent.build),
            ("release_review_id", "!=", False),
            ("release_verdict", "=", Verdict.COMMITTED),
        ],
        order="id desc",
        limit=1,
    )
    return bool(released) and not is_new_release_intent(intent, released)


def saved_invitation(intent: MoveRequest) -> dict[str, JsonValue]:
    answer: dict[str, JsonValue] = intent["saved_answer"] or {}
    invitation = answer.get("release_review")
    return invitation if isinstance(invitation, dict) else {}


def saved_review(intent: MoveRequest) -> JsonValue:
    invitation = saved_invitation(intent)
    return invitation.get("review") or invitation.get("earlier_review")


def is_request_open(intent: MoveRequest) -> bool:
    if was_released_since(intent) or saved_invitation(intent).get("standing_acceptance"):
        return False
    number = saved_review(intent)
    if type(number) is not int:
        return True
    review = invitation_review(intent, number)
    waits = review.asks_again if review.decision else not review_expired(review)
    return review._is_current() and waits  # pyright: ignore[reportPrivateUsage]


def retry_accepted_release(store: RequestStore, review: ReleaseReview, intent: MoveRequest) -> None:
    previous = decision_request(review)
    if review.temporary_hotfix or not can_retry_before_switch(previous) or not is_new_release_intent(intent, previous):
        return
    if refusal := review._refusal(accepting=True):  # pyright: ignore[reportPrivateUsage]
        raise ReviewNotReady(refusal, refusal_actor(refusal))
    if blocker := review_work(review, lock=True)[:1]:
        raise lane_work_wait(blocker, review.env)
    row = store.replace_release(previous)
    # The Client picked it. Asking again doesn't move it.
    row.release_at = time_ahead(previous) or intent.release_at
    store.wait_for_release_time(row, datetime.now(UTC).replace(tzinfo=None))


def release_with_standing_acceptance(store: RequestStore, row: MoveRequest, reading: ReleaseReading) -> None:
    product: Product = row["product_id"]
    if refusal := opening_refusal(row, product):
        raise Refused(refusal)
    review = publish_review(row.env, product, reading, str(row.release_changes), row)
    if not uses_standing_acceptance(review):
        raise Refused(CLIENT_CHANGED)
    if review.decision:
        raise Refused(RELEASE_REJECTED)
    actor = production_id(review.env, "admin")
    if not actor or not is_director(review.env(user=actor, su=False)):
        raise ReviewNotReady("Record the Director's account before releasing under standing acceptance.", "Control administrator")
    if refusal := review._refusal(accepting=True):  # pyright: ignore[reportPrivateUsage]
        raise ReviewNotReady(refusal, refusal_actor(refusal))
    proof = match_review(review, reading)
    review._save_decision(actor, "accept", "Director's standing acceptance.")  # pyright: ignore[reportPrivateUsage]
    admit_accepted(store, review, proof, actor, asked=row)


def opened_review(review: ReleaseReview, intent: MoveRequest) -> dict[str, JsonValue]:
    if review.decision:
        return {"review": review.ids[0], "decision": str(review.decision), "next_actor": None}
    if not review["notice_id"] and (notice := notify_client(review, intent)):
        review["notice_id"] = notice
    return {"review": review.ids[0]}


def save_opening(row: MoveRequest, opening: Opening, store: RequestStore, *, claimed_retry: datetime | None = None) -> None:
    intent = records(row.env, MoveRequest).browse(opening.intent)
    if intent.stands != Stands.DONE or intent["product_id"] != row["product_id"] or (row != intent and not is_request_open(intent)):
        return
    earlier = saved_review(intent)
    result = opening_result(store, opening, intent)
    if (
        claimed_retry is not None
        and intent.retry_at != claimed_retry
        and not {"review", "standing_acceptance", "check"} & result.keys()
    ):
        return
    if earlier and "review" not in result:
        result |= {"earlier_review": earlier}
    result = store.gate.clean(result)
    client = intent["release_client_id"]
    intent.retry_at = (
        datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN) if opening.retry else False
    )
    for request_row in row | intent:
        if request_row != intent and (
            not client or (request_row["release_client_id"] and request_row["release_client_id"] != client)
        ):
            continue
        request_row.write({"answer": (request_row["answer"] or {}) | {"release_review": result}, "release_client_id": client.id})


def completed(model: MoveRequest, product: Product, lane: str, generation: str) -> MoveRequest:
    row = model.search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", lane),
            ("generation", "=", generation),
            ("work", "in", [Work.MOVE.value, Work.REFRESH.value]),
        ],
        limit=1,
    )
    if not row or (row.stands != Stands.DONE and not RequestStore.ended_after_switching(row)):
        raise Refused(f"The serving {lane} build has no completed move record.")
    return row


def checked_at(review: ReleaseReview) -> object:
    passed = [("passed_backup_id", "=", review.sudo()["backup_id"].id or 0), ("build", "=", review.build)]
    return records(review.env(su=True), MoveRequest).search(passed, order="id desc", limit=1).ended_at


def valid_release_notes(text: str) -> bool:
    return bool(text.strip()) and "\0" not in text


def valid_text(text: str) -> bool:
    return valid_release_notes(text) and len(text.replace("\r\n", "\n")) <= REVIEW_LIMIT


def visible_request(row: MoveRequest, env: api.Environment) -> MoveRequest:
    visible = row.with_env(env)
    return visible if not visible or visible.has_access("read") else visible.browse()


def decision_request(review: ReleaseReview) -> MoveRequest:
    row = review._request()  # pyright: ignore[reportPrivateUsage]
    if review.temporary_hotfix and review.decision == "reject":
        return row.search([("rollback_of_id", "=", row.id)], order="id desc", limit=1)
    return row


def rejected_hotfix_without_rollback(review: ReleaseReview, move: MoveRequest) -> bool:
    return bool(review.temporary_hotfix and review.decision == "reject" and not move)


def decision_progress(review: ReleaseReview, move: MoveRequest, row: MoveRequest) -> dict[str, JsonValue]:
    if rejected_hotfix_without_rollback(review, move) and review._is_current():  # pyright: ignore[reportPrivateUsage]
        return {"waiting": KEEPS_HOTFIX, "next_actor": "Director"}
    return {"waiting": row.wait_reason or None, "next_actor": row.next_actor or None}


def utc_text(at: object) -> str | None:
    return at.replace(tzinfo=UTC).isoformat() if isinstance(at, datetime) else None


def reply_for(review: ReleaseReview, *, admitted: bool = False) -> Reply:
    move = decision_request(review)
    row = visible_request(move, review.env(su=False))
    number = row.ids[0] if row else None
    return Reply(
        status=202 if admitted else 200,
        location=f"/requests/{number}" if number is not None else None,
        body={
            "review": review.ids[0],
            "decision": review.decision,
            "decided_by": review["decided_by_id"]["name"],
            "decided_at": utc_text(review["decided_at"]),
            "reason": review.reason or "",
            "release_at": utc_text(move.release_at),
            "request": number,
            **decision_progress(review, move, row),
        },
    )


def review_for(env: api.Environment, number: int) -> ReleaseReview:
    review = client_reviews(env).filtered_domain([("id", "=", number)])
    if not review:
        raise NotFound("No release review is available for this account.")
    return review


def is_decided(review: ReleaseReview, actor: int, decision: str, reason: str, release_at: datetime | None) -> bool:
    if not existing_decision(review, actor, decision, reason):
        return False
    if decision == "accept" and (decision_request(review).release_at or None) != release_at:
        raise Refused(RELEASE_ALREADY_DECIDED)
    return True


def decide(
    env: api.Environment,
    number: int,
    decision: str,
    reason: str,
    release_at: datetime | None = None,
    replaces: int | None = None,
) -> Reply:
    review = review_for(env, number)
    actor = env.uid
    if review.temporary_hotfix:
        return decide_hotfix_review(env, review, decision, reason)
    if decision == AFTER_ALL:
        return accept_after_all(env, review, release_at, replaces)
    if not takes_back_acceptance(review, actor, decision) and is_decided(review, actor, decision, reason, release_at):
        return reply_for(review)
    if refusal := decision_refusal(review, actor, decision):
        raise Refused(refusal)
    if decision == "accept":
        check_review_age(review)
        reading = observe_review(review)
        return save_decision(reading.store, actor, number, decision, reason, reading, release_at, replaces)
    return save_decision(decision_reason_store(env, review), actor, number, decision, reason)


def decide_hotfix_review(env: api.Environment, review: ReleaseReview, decision: str, reason: str) -> Reply:
    from .hotfix import decide_hotfix
    from .rollback import can_retry_rejection

    if review.decision == decision == "reject":
        saved = review.reason or ""
        if reason.replace("\r\n", "\n") == saved.replace("\r\n", "\n"):
            reason = saved
    if existing_decision(review, env.uid, decision, reason) and (decision != "reject" or not can_retry_rejection(review, env.uid)):
        return reply_for(review)
    return decide_hotfix(env, review, decision, reason)


def decision_reason_store(env: api.Environment, review: ReleaseReview) -> RequestStore:
    product = str(review["product_id"]["name"])
    target = lane_host(env, product, "testing")
    if target is None:
        raise ContainerHostError("The testing host could not check the reason.")
    env.cr.rollback()
    host = target.connect(process_secrets, reading=True)
    with closing(host.client):
        store = RequestStore(env.registry, Gate(host))
        source = ProductionStorage.for_product(store, product)
        if source is None:
            raise ContainerHostError("The production host could not check the reason.")
        with source.open(host, reading=True) as production:
            host.read_secrets()
            production.read_secrets()
    return store


# Their reason can't be checked now, so it isn't saved. The release they planned must still stop.
def stop_planned_release(env: api.Environment, number: int) -> Reply | None:
    review = review_for(env, number)
    planned = not review.temporary_hotfix and decision_request(review).stands == Stands.WAITING
    if not planned or not takes_back_acceptance(review, env.uid, "reject"):
        return None
    store = RequestStore(env.registry, Gate(process_secrets))
    reply = save_decision(store, env.uid, number, "reject", REASON_NOT_SAVED)
    body = reply.body if isinstance(reply.body, dict) else {}
    return reply.model_copy(update={"body": body | {"reason_not_saved": True}})


def record_rejection_incident(env: api.Environment, number: int) -> bool:
    store = RequestStore(env.registry, Gate(process_secrets))
    with store.transaction() as transaction:
        client = transaction(user=env.uid, su=False)
        review = review_for(client, number)
        review_lock(review["product_id"])
        review = review_for(client, number)
        if review.decision or review._refusal(accepting=False):  # pyright: ignore[reportPrivateUsage]
            return False
        review.rejection_host_failed_at = datetime.now(UTC).replace(tzinfo=None)
        return True


def clear_recovered_rejections(registry: Registry, stopped: Event) -> None:
    if stopped.is_set():
        return
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        pending = [
            (review.ids[0], review.rejection_host_failed_at)
            for review in open_rejection_incidents(env)
            if not review.temporary_hotfix
        ]
    for number, failed_at in pending:
        if stopped.is_set():
            return
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            review = records(env, ReleaseReview).browse(number).exists()
            if not review or review.decision or review.temporary_hotfix or review.rejection_host_failed_at != failed_at:
                continue
            try:
                decision_reason_store(env, review)
            except ContainerHostError, DockerException, OSError, ProductError, ProxyError, RecordError, Refused, Stopped:
                continue
            except (DatabaseError, KeyError, ValueError) as error:
                _logger.warning("Could not recheck hosts for release review %s (%s).", number, type(error).__name__)
                continue
            review_lock(review["product_id"])
            if not review.decision and review.rejection_host_failed_at == failed_at:
                review.rejection_host_failed_at = False


def unavailable_decision(env: api.Environment, number: int, decision: str, error: Exception) -> Reply:
    body: dict[str, JsonValue] = {"error": "Could not confirm the release. Retry this review."}
    if decision == "reject" and isinstance(error, (ContainerHostError, DockerException, OSError)):
        try:
            if stopped := stop_planned_release(env, number):
                return stopped
            alerted = record_rejection_incident(env, number)
        except Refused as refused:
            return Reply(status=409, body={"error": str(refused)})
        except AccessError, NotFound:
            alerted = False
        except DatabaseError, RecordError:
            _logger.warning("Could not record the host failure for release review %s", number)
            alerted = False
        if alerted:
            body["incident_reported"] = True
    return Reply(status=503, body=body)


def can_accept_after_all(review: ReleaseReview, actor: int) -> bool:
    return bool(
        review.decision == "reject"
        and not review.temporary_hotfix
        and not review["reopened_review_id"]
        and review["decided_by_id"].id == actor
        and not review._refusal(accepting=False)  # pyright: ignore[reportPrivateUsage]
        and not has_testing_left(review)
    )


def cancel_earlier_acceptance(store: RequestStore, review: ReleaseReview, actor: int) -> None:
    moves = records(review.env, MoveRequest)
    unsettled = fields.Domain("stands", "in", [Stands.WAITING, Stands.WORKING])
    earlier = (
        fields.Domain(
            [
                ("product_id", "=", review["product_id"].id),
                ("release_client_id", "=", review["client_id"].id),
                ("lane", "=", "production"),
                ("build", "=", review.build),
                ("release_review_id.temporary_hotfix", "!=", True),
                "|",
                ("release_review_id", "!=", False),
                ("rollback_to_id", "!=", False),
            ]
        )
        & unsettled
    )
    while pending := moves.search(earlier):
        lock_requests(pending)
        for row in pending.filtered_domain(unsettled):
            if row.stands == Stands.WORKING or row.release_switch_sent or row["rollback_to_id"]:
                raise ReviewNotReady("Work on this release has already started.", "Lane worker")
            store.cancel_locked(row, actor)
            if row.stands != Stands.CANCELLED:
                raise ReviewNotReady("Wait for the previous release to finish cancelling.", "Lane worker")


def takes_back_acceptance(review: ReleaseReview, actor: int, decision: str) -> bool:
    return review.decision == "accept" and decision == "reject" and review["decided_by_id"].id == actor


def decision_refusal(review: ReleaseReview, actor: int, decision: str) -> str | None:
    if not takes_back_acceptance(review, actor, decision):
        return review._refusal(accepting=decision == "accept")  # pyright: ignore[reportPrivateUsage]
    move = decision_request(review)
    if move.stands != Stands.WAITING:
        return review._refusal(accepting=False) if can_retry_before_switch(move) else RELEASE_STARTED  # pyright: ignore[reportPrivateUsage]
    # A newer review may be open by now, but this release still goes live, so it can still be stopped.
    return RELEASE_SWITCHING if review._has_switched() else None  # pyright: ignore[reportPrivateUsage]


def copy_review(review: ReleaseReview, changed: dict[str, object]) -> ReleaseReview:
    return review.copy({name: review[name] for name in ("source_link", "addresses", "adoption")} | changed)


def take_back_acceptance(store: RequestStore, review: ReleaseReview, actor: int) -> None:
    store.cancel_locked(decision_request(review), actor)
    copy_review(review, {"reopened_review_id": review.id})


# Their no stands until the new yes is saved, or until the version is really being checked again.
def accept_after_all(env: api.Environment, review: ReleaseReview, release_at: datetime | None, replaces: int | None) -> Reply:
    number, actor = review.ids[0], env.uid
    if answered := review["reopened_review_id"]:
        # The same press sent twice is one answer. It never decides a question that was asked or answered since.
        if answered["decided_by_id"].id == actor and is_decided(answered, actor, "accept", "", release_at):
            return reply_for(answered)
        raise Refused(REVIEW_REPLACED)
    if not can_accept_after_all(review, actor):
        raise Refused(CANNOT_GO_LIVE)
    invited = datetime.now(UTC).replace(microsecond=0) if review_expired(review) else invitation_time(review)
    try:
        reading = observe(env, review["product_id"], str(review.build), invited_at=invited)
        return save_decision(reading.store, actor, number, "accept", "", reading, release_at, replaces, asked_anew=invited)
    except ReviewOutdated as error:
        if not check_again(env, number):
            raise Refused(CANNOT_GO_LIVE) from error
        raise ReviewNotReady(ASKED_AGAIN, "Launchplane") from error


def reopen_rejected(store: RequestStore, review: ReleaseReview, actor: int, invited: datetime) -> ReleaseReview:
    if not can_accept_after_all(review, actor):
        raise Refused(CANNOT_GO_LIVE)
    cancel_earlier_acceptance(store, review, actor)
    undecided = {"decision": False, "reason": False, "decided_by_id": False, "decided_at": False}
    reopened = copy_review(review, {**undecided, "invited_at": invited.replace(tzinfo=None)})
    review["reopened_review_id"] = reopened.id
    return reopened


# The release request behind the question asks again, as it did the first time.
def check_again(env: api.Environment, number: int) -> bool:
    store = RequestStore(env.registry, Gate(process_secrets))
    actor = env.uid
    with store.transaction() as transaction:
        review = review_for(transaction(user=actor, su=False), number)
        review_lock(review["product_id"])
        review = review_for(transaction(user=actor, su=False), number)
        asked = [("product_id", "=", review["product_id"].id), ("lane", "=", "testing"), ("stands", "=", Stands.DONE)]
        intent = records(transaction, MoveRequest).search(
            fields.Domain([*asked, ("saved_release_changes", "!=", False)]), order="ended_at desc nulls last, id desc", limit=1
        )
        lock_requests(intent)
        if not intent or intent.build != review.build or opening_refusal(intent, review["product_id"]):
            return False
        if not can_accept_after_all(review, actor):
            return False
        review.asks_again = True
        intent.retry_at = datetime.now(UTC).replace(tzinfo=None)
        return True


def save_decision(
    store: RequestStore,
    actor: int,
    number: int,
    decision: str,
    reason: str,
    reading: ReleaseReading | None = None,
    release_at: datetime | None = None,
    replaces: int | None = None,
    *,
    asked_anew: datetime | None = None,
) -> Reply:
    if (decision == "accept") != (reading is not None):
        raise Refused("Acceptance needs a verified release reading.")
    with store.transaction() as env:
        initial = review_for(env(user=actor, su=False), number)
        review_lock(initial["product_id"])
        review = review_for(env(user=actor, su=False), number)
        if asked_anew:
            review = reopen_rejected(store, review, actor, asked_anew)
        taking_back = takes_back_acceptance(review, actor, decision)
        if taking_back:
            lock_requests(decision_request(review))
        elif is_decided(review, actor, decision, reason, release_at):
            return reply_for(review)
        if refusal := decision_refusal(review, actor, decision):
            raise Refused(refusal)
        store.gate.refuse(reason)
        if taking_back:
            take_back_acceptance(store, review, actor)
        if reading is not None:
            check_review_age(review)
            lock_lane(env, reading.proof.product, "testing")
            lock_lane(env, reading.proof.product, "production")
            proof = match_review(review, reading)
            review._save_decision(actor, decision, reason)  # pyright: ignore[reportPrivateUsage]
            admit_accepted(store, review, proof, actor, release_at=release_at, replaces=replaces)
        else:
            review._save_decision(actor, decision, reason)  # pyright: ignore[reportPrivateUsage]
        return reply_for(review, admitted=reading is not None)


def observe_review(review: ReleaseReview) -> ReleaseReading:
    return observe(
        review.env,
        review["product_id"],
        str(review.build),
        invited_at=invitation_time(review),
    )


# The version is compared apart from this. Putting the same one on Testing again with the same settings changes nothing.
def is_same_testing(review: ReleaseReview, reading: ReleaseReading) -> bool:
    return review["testing_id"].generation == reading.testing or bool(
        reading.testing_settings and review.testing_settings == reading.testing_settings
    )


def match_review(review: ReleaseReview, reading: ReleaseReading) -> ReleaseInvitation:
    proof = reading.proof
    product: Product = review["product_id"]
    if reading.baseline != (review.baseline or "") or (review["baseline_id"].generation or "") != reading.original:
        raise ReviewOutdated("Production changed. Request a new release review.", "Release requester")
    if proof.registration != product.id or proof.build != review.build or assignments(review.env, product) != reading.hosts:
        raise ReviewOutdated("The build or tested backup changed. A new release review is needed.", "Testing operator")
    if review["addresses"] and (not reading.addresses or review["addresses"] != reading.addresses.model_dump(mode="json")):
        raise ReviewOutdated("The production address changed. Request a new release review.", "Release requester")
    adoption = taken_over(proof)
    if adoption != review.sudo()["adoption"]:
        raise ReviewOutdated("The staged live adoption changed. Request a new release review.", "Production operator")
    invited = invitation_time(review)
    if isinstance(proof, InvitationBackup) and proof.snapshot and proof.snapshot.needs_refresh_at(invited):
        raise ReviewOutdated("The tested backup is too old. Request a new release review.", "Release requester")
    backup: Backup = review["backup_id"]
    same_testing = is_same_testing(review, reading)
    if isinstance(proof, InvitationBackup) and proof.snapshot is not None:
        if (
            not same_testing
            or backup != reading.store.backup_record(backup, proof.registration, proof.snapshot)
            or not reading.store.matches_check(backup, proof)
        ):
            raise ReviewOutdated("Testing or its check on fresh data changed. Request a new release review.", "Testing operator")
    elif backup:
        raise ReviewOutdated("Testing no longer has the data set in the review. Request a new release review.", "Testing operator")
    elif not same_testing:
        raise ReviewOutdated("The build serving testing changed. Request a new release review.", "Testing operator")
    return replace(proof, invited_at=invited)


def invitation_time(review: ReleaseReview) -> datetime:
    invited = review["invited_at"]
    if not isinstance(invited, datetime):
        raise Refused("The tested backup's review time could not be confirmed.")
    return invited.replace(tzinfo=UTC)


def review_expired(review: ReleaseReview) -> bool:
    invited = review["invited_at"]
    return not isinstance(invited, datetime) or invited.replace(tzinfo=UTC) + REVIEW_WINDOW <= datetime.now(UTC)


def check_review_age(review: ReleaseReview) -> None:
    if not review.temporary_hotfix and not review.decision and review_expired(review):
        raise ReviewNotReady(REVIEW_EXPIRED, "Release requester")


def refusal_actor(refusal: str) -> str:
    return "Control administrator" if refusal == RELEASE_HELD else "Release requester"


def lane_work_wait(blocker: MoveRequest, env: api.Environment) -> ReviewNotReady:
    visible = visible_request(blocker, env)
    if not visible:
        return ReviewNotReady("Waiting for earlier lane work to finish.", "Lane worker")
    return ReviewNotReady(
        str(visible.wait_reason or f"Waiting for request {visible.id} to finish."), str(visible.next_actor or "Lane worker")
    )


def review_wait(review: ReleaseReview, env: api.Environment, *, include_lane_work: bool = True) -> dict[str, JsonValue] | None:
    if review["product_id"]["client_id"] != review["client_id"] or uses_standing_acceptance(review):
        changed: dict[str, JsonValue] = {"error": REVIEW_CLIENT_CHANGED, "next_actor": "Release requester"}
        return changed
    refusal = review._refusal(accepting=True)  # pyright: ignore[reportPrivateUsage]
    if refusal in (None, RELEASE_HELD):
        try:
            check_review_age(review)
        except ReviewNotReady as error:
            status: dict[str, JsonValue] = {"error": str(error), "next_actor": error.actor}
            return status
    if refusal:
        return {"error": refusal, "next_actor": refusal_actor(refusal)}
    if review.temporary_hotfix:
        return None
    if not include_lane_work:
        return None
    # Accepting offers to take a planned release's place.
    in_the_way = review_work(review).filtered(lambda row: not is_planned(row))
    if blocker := release_blocker(in_the_way, str(review.build)):
        wait = lane_work_wait(blocker, env)
        return {"error": str(wait), "next_actor": wait.actor}
    return None


def telling_wait(review: ReleaseReview) -> dict[str, JsonValue] | None:
    if was_told(review):
        return None
    wait: dict[str, JsonValue] = {"error": NOT_TOLD, "next_actor": "Control administrator"}
    return wait


def invitation_review(row: MoveRequest, number: int) -> ReleaseReview:
    review = records(row.env(su=True), ReleaseReview).browse(number).exists()
    while reopened := review["reopened_review_id"]:
        review = reopened
    if not review or review["product_id"] != row["product_id"] or not can_read_invitation(row.env, review):
        raise NotFound("No release review is available for this request.")
    return review


def can_read_invitation(env: api.Environment, review: ReleaseReview) -> bool:
    if env.su or not is_client(env):
        return True
    partner = env.user["partner_id"]
    return (
        review["client_id"] == partner == review["product_id"]["client_id"]
        and not uses_standing_acceptance(review)
        and review["product_id"]["production_use"] != PRELAUNCH
    )


def check_wait(row: MoveRequest, saved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    number = saved.get("check")
    if type(number) is not int:
        return saved
    check = records(row.env, MoveRequest).search([("id", "=", number)], limit=1)
    if not check or check["product_id"] != row["product_id"] or check.work != Work.CHECK:
        return {"waiting": "The check on fresh data could not be read.", "next_actor": "Testing operator"}
    if check.stands in (Stands.WAITING, Stands.WORKING):
        return saved | {
            "waiting": str(check.wait_reason or f"Waiting for the check on fresh data. Request {number}."),
            "next_actor": str(check.next_actor or "Lane worker"),
        }
    return {
        "check": number,
        "waiting": str(check.error or f"The check on fresh data {check.stands}. Request {number}."),
        "next_actor": "Release requester" if check.stands in (Stands.REPLACED, Stands.CANCELLED) else "Testing operator",
    }


def live_invitation(row: MoveRequest, saved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    number = saved.get("review")
    if type(number) is not int:
        return check_wait(row, saved)
    try:
        review = invitation_review(row, number)
    except NotFound:
        return {"waiting": "The release review could not be read.", "next_actor": "Release requester"}
    if review.decision:
        return decision_state(review, row.env)
    if wait := review_wait(review, row.env) or telling_wait(review):
        return {"review": number, "waiting": wait["error"], "next_actor": wait["next_actor"]}
    return {"review": number, "waiting": CHECKING_REVIEW, "next_actor": "Testing operator"}


def decision_state(review: ReleaseReview, env: api.Environment) -> dict[str, JsonValue]:
    move = decision_request(review)
    request_row = visible_request(move, env)
    return {
        "review": review.ids[0],
        "decision": str(review.decision),
        "request": request_row.ids[0] if request_row else None,
        "request_state": str(request_row.stands) if request_row else None,
        **decision_progress(review, move, request_row),
    }


def request_review(env: api.Environment, number: int) -> ReleaseReview:
    row = records(env, MoveRequest).search([("id", "=", number)], limit=1)
    answer: dict[str, JsonValue] = row.sudo()["saved_answer"] or {} if row else {}
    saved = answer.get("release_review")
    if not isinstance(saved, dict) or type(review := saved.get("review")) is not int:
        raise NotFound("No release review is available for this request.")
    return invitation_review(row, review)


def project_review_answer(env: api.Environment, number: int, answer: dict[str, JsonValue] | None) -> dict[str, JsonValue] | None:
    if not answer:
        return answer
    saved = answer.get("release_review")
    if not isinstance(saved, dict) or type(review_number := saved.get("review")) is not int:
        return answer
    if saved.get("decision"):
        review = records(env, ReleaseReview).sudo().browse(review_number).exists()
        if not review["reopened_review_id"] and review.decision == saved["decision"]:
            return answer
    elif saved.get("waiting") not in (None, CHECKING_REVIEW, "Awaiting approval"):
        return answer
    try:
        reply = call_operation(env, "release_status", {"number": number, "request": True}, seconds=45)
        status = reply.body if isinstance(reply.body, dict) else {}
    except OperationsUnavailable:
        status = {}
    projected = dict(answer)
    if status.get("decision"):
        projected["release_review"] = status
    else:
        waiting = status.get("error") or (
            "Awaiting approval" if status.get("next_actor") else "Could not confirm the release review."
        )
        projected["release_review"] = {
            "review": status.get("review", review_number),
            "waiting": waiting,
            "next_actor": status.get("next_actor") or "Testing operator",
        }
    return projected


def review_status(env: api.Environment, number: int, *, from_request: bool = False) -> Reply:
    try:
        review = request_review(env, number) if from_request else review_for(env, number)
        if from_request and review.decision:
            return Reply(status=200, body=decision_state(review, env))
        if wait := review_wait(review, env) or (telling_wait(review) if from_request else None):
            return Reply(status=409, body=wait | {"review": review.ids[0]} if from_request else wait)
        if review.temporary_hotfix:
            return Reply(status=200, body={"next_actor": str(review["client_id"].name)})
        reading = observe_review(review)
        if from_request and review.decision:
            return Reply(status=200, body=decision_state(review, env))
        match_review(review, reading)
        ready: dict[str, JsonValue] = {"next_actor": str(review["client_id"].name)}
        return Reply(status=200, body=ready | {"review": review.ids[0]} if from_request else ready)
    except NotFound as error:
        return Reply(status=404, body={"error": error.description})
    except (ReviewNotReady, RefreshWaiting) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": error.actor})
    except (Refused, Stopped) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": "Testing operator"})
    except RecordError, ContainerHostError, DockerException, ProxyError, OSError, ProductError:
        return Reply(status=503, body={"error": RELEASE_UNAVAILABLE, "next_actor": "Testing operator"})


def decide_from_session(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    number, decision, reason = values.get("number"), values.get("decision"), values.get("reason", "")
    picked, replaces = values.get("release_at", ""), values.get("replaces", "")
    if (
        not isinstance(number, int)
        or not isinstance(decision, str)
        or not isinstance(reason, str)
        or not ((decision in ("accept", AFTER_ALL) and not reason) or (decision == "reject" and valid_text(reason)))
        or not isinstance(picked, str)
        or not isinstance(replaces, str)
        or not (replaces.isascii() and (replaces or "0").isdigit())
        or ((picked or replaces) and decision == "reject")
        or values.keys() - {"number", "decision", "reason", "release_at", "replaces"}
    ):
        return Reply(status=422, body={"error": RELEASE_INPUT})
    try:
        release_at = fields.Datetime.to_datetime(picked) or None  # pyright: ignore[reportUnknownMemberType]
    except ValueError:
        return Reply(status=422, body={"error": RELEASE_INPUT})
    try:
        return decide(env, number, decision, reason, release_at, int(replaces or 0) or None)
    except NotFound as error:
        return Reply(status=404, body={"error": error.description})
    except (ReviewNotReady, RefreshWaiting) as error:
        return Reply(status=409, body={"error": str(error), "next_actor": error.actor})
    except Refused as error:
        return Reply(status=409, body={"error": str(error)})
    except (CarriesASecret, ProductError) as error:
        return Reply(status=422, body={"error": str(error)})
    except Stopped as error:
        return Reply(status=409, body={"error": str(error)})
    except (RecordError, ContainerHostError, DockerException, ProxyError, OSError) as error:
        return unavailable_decision(env, number, decision, error)


def browser_session() -> None:
    if not has_browser_session():
        raise Forbidden("A signed-in Client session is required.")


def client_release_message(reason: JsonValue, actor: JsonValue, *, decision_status: int | None = None) -> str:
    if not isinstance(reason, str) or not reason:
        return ""
    if decision_status == HTTPStatus.SERVICE_UNAVAILABLE or reason == RELEASE_UNAVAILABLE:
        if decision_status is not None:
            return "Your answer may not have gone through. Reload the page."
        return "Couldn't check the release. Try again in a minute."
    message = {
        RELEASE_HELD: "Releases are paused.",
        RELEASE_USE_CHANGED: "This review is out of date.",
        REVIEW_EXPIRED: REVIEW_EXPIRED,
        REVIEW_CLIENT_CHANGED: "This review is out of date.",
        REVIEW_REPLACED: "A newer release replaced this one.",
        RELEASE_SWITCHING: "Too late to reject. It's going live. If something is wrong, tell us.",
        RELEASE_STARTED: "Too late to reject. This release has started. This page shows how it goes. If it's wrong, tell us.",
        RELEASE_ROLLED_BACK: "We went back to an earlier version. This answer no longer counts.",
        RELEASE_REJECTED: "Already rejected.",
        RELEASE_ALREADY_DECIDED: "Already decided.",
        CANNOT_GO_LIVE: CANNOT_GO_LIVE,
        ASKED_AGAIN: ASKED_AGAIN,
        RELEASE_INPUT: f"Give a reason of up to {REVIEW_LIMIT:,} characters.",
        "Production changed. Check the current release and retry.": "Your site changed. Reload the page.",
        KEEPS_HOTFIX: "There is no earlier version to go back to.",
        "This temporary hotfix has already been reviewed or replaced.": "Already decided or replaced.",
    }.get(reason)
    if message:
        return message
    if reason == REQUEST_CONTAINS_PRIVATE_VALUE:
        return "Leave passwords and keys out of the reason."
    if decision_status == HTTPStatus.UNPROCESSABLE_ENTITY:
        return "We need to check this release first."
    recheck = "We're checking this release again."
    if isinstance(actor, str) and actor and actor != "Client":
        return {
            "Testing operator": recheck,
            "Release requester": recheck,
            "Lane worker": "Another update is finishing. Try again in a few minutes.",
            "Release window": "Another release is planned. Reload the page.",
            "Launchplane": "Still being checked.",
        }.get(actor, "Waiting for us.")
    if decision_status is not None:
        return "Your answer was not recorded. Open your site and try again."
    return "Couldn't check this release. Open your site and try again."


def linked_release_title(row: ReleaseReview) -> str:
    if not row.source_link:
        return ""
    try:
        source = RequestStore.description(row["product_id"]).publishing_source
        if source is not None:
            body = linked_change_body(source.repository, str(row.source_link))
            if body is not None:
                return note_title(client_note(body, keep_links=True))
    except GitHostError, ProductError:
        return ""
    return ""


@dataclass(frozen=True)
class ReleaseNote:
    title: str
    summary: str


def address_note(row: ReleaseReview) -> str:
    if not row["addresses"]:
        return ""
    addresses = ReleaseAddresses.model_validate(row["addresses"])
    host, alias = addresses.host, addresses.alias
    previous_names = (addresses.previous_host, addresses.previous_alias)
    notes: list[str] = []
    if host and host != addresses.previous_host:
        label = "Main address" if host in previous_names else "New address"
        notes.append(f"{label}: {addresses.url}")
    if alias and alias not in previous_names:
        notes.append(f"New address: https://{alias}")
    notes.extend(f"Removes address: {name}" for name in previous_names if name and name not in (host, alias))
    return "\n\n".join(notes)


def listed_changes(row: ReleaseReview) -> list[ReleaseChange]:
    return read_changes(f"{row.changes}\n{address_note(row)}")


def release_note(row: ReleaseReview) -> ReleaseNote:
    summary = without_form_words(str(row.changes or "").strip())
    title = ""
    if not row.temporary_hotfix:
        saved_title = note_title(summary)
        title = linked_release_title(row) or saved_title
        if title == saved_title:
            summary = summary.partition("\n")[2].strip()
    return ReleaseNote(title, f"{summary}\n\n{address_note(row)}".strip())


def bullets(changes: str) -> str:
    return "\n".join(f"• {change.text}" for change in read_changes(changes))


def replaces_a_version(review: ReleaseReview) -> bool:
    return bool(review["baseline_id"] or review.sudo()["adoption"])


def offline_line(review: ReleaseReview) -> str:
    product = review["product_id"]
    paused_before = review._last_release_pause()  # pyright: ignore[reportPrivateUsage]
    if not replaces_a_version(review) or not (paused_before or goes_offline(product)):
        return ""
    return f"The {site_or_bot(product)} is offline briefly."


# The old site of a move to this system reopens without clearing the recorded pause.
def closed_since(review: ReleaseReview, move: MoveRequest) -> str:
    at = move.release_pause_observed_at
    ended = move.stands not in (Stands.WAITING, Stands.WORKING)
    if not isinstance(at, datetime) or (ended and review.sudo()["adoption"]):
        return ""
    return f"The {site_or_bot(review['product_id'])} has been offline since {client_time(review['client_id'], at, compact=True)}."


def kept_the_old_version(review: ReleaseReview, move: MoveRequest) -> bool:
    returned = never_switched(move) or move.release_rollback_verified
    return bool(returned and replaces_a_version(review) and not move.release_pause_observed_at and not failed_to_reopen(move))


def is_serving_release(move: MoveRequest) -> bool:
    later = [("product_id", "=", move["product_id"].id), ("lane", "=", "production"), ("id", ">", move.ids[0])]
    unclear = [
        ("release_switch_sent", "=", True),
        ("release_rollback_verified", "=", False),
        ("release_verdict", "not in", [Verdict.ABANDONED, Verdict.NONE]),
    ]
    changed = ["|", "|", ("release_verdict", "=", Verdict.COMMITTED), ("stands", "=", Stands.WORKING), "&", "&", *unclear]
    return not move.search_count([*later, *changed], limit=1)


def finished_line(review: ReleaseReview, move: MoveRequest) -> str:
    since = client_time(review["client_id"], move.ended_at, compact=True) if isinstance(move.ended_at, datetime) else ""
    if review.decision == "reject":
        return f"Went back {since}."
    if review._superseded():  # pyright: ignore[reportPrivateUsage]
        return "We went back to an earlier version."
    return f"Released {since}." if is_serving_release(move) else ""


def waits_for_us(move: MoveRequest) -> bool:
    return bool(move.needs_operator or who_acts(move.next_actor))


def under_way_line(review: ReleaseReview, move: MoveRequest) -> str:
    from .release_state import waits_for_resume

    if was_set_aside(move):
        return f"{why_not_started(move)} The old version is still running. Pick a new time."
    if waits_for_resume(move):
        return "Waiting for us."
    if waits_for_release_window(move) and isinstance(move.retry_at, datetime):
        on_time = move.retry_at.replace(tzinfo=UTC) > datetime.now(UTC)
        return f"Goes live {client_time(review['client_id'], move.retry_at)}." if on_time else "Waiting for us."
    if move["blocked_by_id"]:
        return "Waiting its turn."
    if waits_for_other_backup(move):
        return OTHER_BACKUP
    now = "Waiting for us." if waits_for_us(move) else "Going back now." if review.decision == "reject" else "Going live now."
    return f"{now} {closed_since(review, move)}".strip()


def ended_line(review: ReleaseReview, move: MoveRequest) -> str:
    going_back = review.decision == "reject"
    answer: dict[str, JsonValue] = move.sudo()["saved_answer"] or {}
    if answer.get("outcome") == Outcome.BACKGROUND_SERVICE_FAILED:
        return f"{'Went back' if going_back else 'Released'}, but scheduled jobs are off. Waiting for us."
    running = "The urgent fix is still running." if going_back else "The old version is still running."
    kept = running if kept_the_old_version(review, move) else ""
    offline = closed_since(review, move)
    if move.stands == Stands.CANCELLED:
        return f"Cancelled. {kept or offline}".strip()
    return f"It failed. {kept or f'Waiting for us. {offline}'}".strip()


def release_outcome(review: ReleaseReview, move: MoveRequest) -> str:
    if rejected_hotfix_without_rollback(review, move):
        if review._is_current():  # pyright: ignore[reportPrivateUsage]
            return HOTFIX_WITHOUT_FALLBACK
        return "No earlier version was available."
    if not move or (review.decision == "reject" and not move["rollback_to_id"]):
        return ""
    if move.stands in (Stands.WAITING, Stands.WORKING):
        return under_way_line(review, move)
    if move.stands == Stands.DONE:
        return finished_line(review, move)
    return "Replaced by a newer one." if move.stands == Stands.REPLACED else ended_line(review, move)


def human_name(user: models.BaseModel) -> str:
    if not user or user.id == SUPERUSER_ID or is_seat(user.env(user=user, su=False)):
        return ""
    return str(user["name"] or "")


def hotfix_without_fallback(review: ReleaseReview) -> bool:
    try:
        return not RequestStore.rollback_target(review._request(), rejected_hotfix=True)  # pyright: ignore[reportPrivateUsage]
    except Refused:
        return False


def is_being_checked(review: ReleaseReview) -> bool:
    ours = fields.Domain([("product_id", "=", review["product_id"].id), ("lane", "=", "testing"), ("build", "=", review.build)])
    queued = fields.Domain([("saved_release_changes", "!=", False), ("retry_at", "!=", False)])
    running = fields.Domain([("work", "=", Work.CHECK), ("stands", "in", [Stands.WAITING, Stands.WORKING])])
    return bool(records(review.env(su=True), MoveRequest).search_count(ours & (queued | running), limit=1))


# What the signed-in Client can still say about one release, and why not.
@dataclass(frozen=True)
class OpenAnswers:
    accept: bool
    reject: bool
    alert: str


def open_answers(review: ReleaseReview) -> OpenAnswers:
    env = review.env(su=False)
    if review.decision == "reject" and not review.temporary_hotfix:
        accepts = can_accept_after_all(review, env.uid)
        if review.asks_again and accepts:
            return OpenAnswers(accepts, False, ASKED_AGAIN if is_being_checked(review) else CHECK_FAILED)
        return OpenAnswers(accepts, False, "" if accepts or review["reopened_review_id"] else CANNOT_GO_LIVE)
    if review.decision:
        takes_back = takes_back_acceptance(review, env.uid, "reject")
        refusal = decision_refusal(review, env.uid, "reject") if takes_back else None
        return OpenAnswers(False, takes_back and not refusal, client_release_message(refusal, None))
    # The answer itself reads the servers before it counts.
    waits = review_wait(review, env) or {}
    refusal = client_release_message(waits.get("error"), waits.get("next_actor"))
    reject_refusal = client_release_message(review._refusal(accepting=False), None)  # pyright: ignore[reportPrivateUsage]
    alert = "\n".join(dict.fromkeys(each for each in (refusal, reject_refusal) if each))
    return OpenAnswers(not refusal, not reject_refusal, alert)


def offline_note(review: ReleaseReview) -> str:
    adoption = review.sudo()["adoption"]
    if adoption and "pause_seconds" in adoption:
        seconds = round(Adoption.model_validate(adoption).pause_seconds, 1)
        return f" The site is offline for longer than {seconds} seconds, and the old system can't come back."
    if pause := review._last_release_pause():  # pyright: ignore[reportPrivateUsage]
        return f" Last time the {site_or_bot(review['product_id'])} was offline for {pause} {'second' if pause == 1 else 'seconds'}."
    offline = offline_line(review)
    return f" {offline}" if offline else ""


# Accepting sends this exact build to production, and this is where the Client is told.
def accepting_means(review: ReleaseReview) -> str:
    if review.temporary_hotfix:
        return ""
    return f"Exactly this version goes live. {replacing_line(review['product_id'])}".strip() + offline_note(review)


def rejecting_means(review: ReleaseReview) -> str:
    if not review.temporary_hotfix:
        return ""
    if hotfix_without_fallback(review):
        return "There's no earlier version, so this fix stays live."
    return "Starts going back to the earlier version."


def release_details(review: ReleaseReview) -> str:
    client, product = review["client_id"], review["product_id"]

    def at(moment: object) -> str:
        return client_time(client, moment, compact=True) if isinstance(moment, datetime) else ""

    refreshes = review["baseline_id"] and not review.temporary_hotfix and RequestStore.description(product.sudo()).cleans_copies
    lines = [
        ("Now", f"{release_outcome(review, decision_request(review))} {open_answers(review).alert}".strip()),
        ("Answered by", str(review["decided_by_id"]["name"] or "")),
        ("Asked for by", human_name(review["asked_by_id"])),
        ("Sent by", human_name(review["relayed_by_id"])),
        ("Sent", at((review["first_review_id"] or review)["create_date"])),
        ("Answered", at(review["decided_at"])),
        ("Tested on a copy of your data", at(checked_at(review)) if refreshes else ""),
        ("Release", str(review.ids[0])),
        ("Exact version", str(review.build)),
        ("Source", str(review.source or str(review.build).partition("@")[0])),
    ]
    told = "\n".join(f"{label}: {value}" for label, value in lines if value)
    adoption = review.sudo()["adoption"]
    if review.decision == "reject" or not adoption or "pause_seconds" not in adoption:
        return told
    seconds = round(Adoption.model_validate(adoption).pause_seconds, 1)
    return f"{told}\n\n{ADOPTION_DETAILS % seconds}"


ADOPTION_DETAILS = """In the rehearsal, loading and checking the copy took %s seconds. We also stop the old site, back up its data, start the new site and check its address.
If a check fails before the new site opens, we bring the old site back. After that we keep your new data and fix the new site. Visitors may see Back soon while we do.
Going back works from your next release on."""  # noqa: E501


def send_decision(env: api.Environment, values: dict[str, JsonValue]) -> Reply:
    try:
        return call_operation(env, "release_decision", values, seconds=45)
    except OperationsUnavailable:
        return Reply(status=HTTPStatus.SERVICE_UNAVAILABLE, body={"error": DECISION_UNAVAILABLE})


class ReleaseReviews(http.Controller):
    @http.route("/release-reviews/<int:number>/decision", type="http", auth="user", methods=["POST"], csrf=True)
    def decision(self, number: int, **values: JsonValue) -> http.Response:
        browser_session()
        reply = send_decision(current.env, values | {"number": number})
        body = reply.body if isinstance(reply.body, dict) else {}
        response = json_response(body, HTTPStatus(reply.status))
        if reply.location:
            response.headers["Location"] = reply.location
        return response
