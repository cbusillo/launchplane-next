import json
import logging
import re
import time
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, NamedTuple

from markdown_it import MarkdownIt
from markdown_it.token import Token
from odoo import api, fields, http, models
from odoo.exceptions import AccessError
from psycopg2 import IntegrityError, OperationalError
from pydantic import TypeAdapter

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import ContainerHostError
from launchplane.event_hint import WakeHint
from launchplane.git_host import (
    MERGER_UNAVAILABLE,
    Change,
    ChangedTarget,
    CheckedChange,
    Commit,
    GitHostError,
    GitHostUnresponsiveError,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    MovedBase,
    NoMergeKey,
    Publication,
    RepositoryIdentity,
    merge_host,
    repository_numbers,
    review_host,
)
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import REQUEST_CONTAINS_PRIVATE_VALUE, SITE_ARCHIVED, Asked, CarriesASecret, Gate, Refused, Stands
from launchplane.secret_boundary import JsonValue
from launchplane.workflow import Publisher

from . import hosts, inventory
from .boundary import process_secrets
from .controllers import current, json_response, open_question
from .event_intake import keep_wake, wake_reason
from .operations import OperationsUnavailable, Reply, call_operation
from .people import can_work_on, has_group, is_director_client, is_seat, visible_products
from .preview_idle import PreviewReading, describe_preview, is_idle_pause, pending_idle_pause, queue_wake
from .reports import PRELAUNCH, Product
from .requests import MoveRequest, records
from .store import (
    ROOM_WAIT,
    RequestStore,
    gave_up_on,
    last_lane_request,
    last_start,
    preview_update_failed,
    starts_build,
    waits_for_room,
)

if TYPE_CHECKING:
    from .pressed_merges import PressedMerge

_logger = logging.getLogger(__name__)
MERGE_SETTLE_WAIT = timedelta(seconds=30)
MERGEABILITY_RECHECK_DELAY = 1.0
# In place of a head: whichever version the approval covers.
APPROVED_HEAD = "approved"
REASON_LIMIT = 2000
NO_SERVER = "no_server"
NEEDS_REASON = f"Give a reason of up to {REASON_LIMIT:,} characters."


class MergeReceipt(models.Model):
    _name = "launchplane.merge.receipt"
    _description = "Merge receipt"

    repository = fields.Char(required=True)
    change = fields.Integer(required=True)
    target = fields.Char(required=True)
    head = fields.Char(required=True)
    base = fields.Char(required=True)
    tree = fields.Char()
    reason = fields.Text(required=True)
    actor_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    finished = fields.Boolean(required=True)
    landed = fields.Char()
    unmerged_at = fields.Datetime()
    unmerged_state = fields.Char()
    product_id = fields.Many2one("launchplane.product", ondelete="restrict")
    client_id = fields.Many2one("res.partner", ondelete="restrict")
    preview_build = fields.Char()
    title = fields.Char()
    approved_by_id = fields.Many2one("res.users", ondelete="restrict")
    approved_at = fields.Datetime()
    declined_by_id = fields.Many2one("res.users", ondelete="restrict")
    declined_because = fields.Text()
    withdrawn = fields.Boolean()
    review_id = fields.Many2one("launchplane.merge.receipt", ondelete="restrict")
    # Why an approved change has not merged yet, from the worker's last look.
    merge_wait = fields.Char()
    merge_next_actor = fields.Char()
    _one_in_flight = models.UniqueIndex("(repository) WHERE finished IS NOT TRUE AND tree IS NOT NULL")


CLIENT_DECLINED = "The Client said this isn't right."
ALREADY_MERGING = "This change is already being merged."
REVIEW_CHANGED = "The review changed. Open the current review."
REVIEW_ENDED = "This review has ended. Open the current review."
DECLINE_ENDED = "This change closed or changed. Your answer stays."
STALE_PREVIEW_TAB = "The preview in this tab changed. Open the current review."
PREVIEW_NOT_READY = "Try again when the preview is ready."
PREVIEW_WAKING = "The preview is starting. Try again in a minute."
PREVIEW_CHECKING = "Checking the change."
PREVIEW_STARTING = "Getting the preview ready."
PREVIEW_CANCELLED = "The preview's start was cancelled."
PREVIEW_FAILED = "The preview couldn't start."
CHANGED_PREVIEW = "The preview changed. Prepare the current preview again."


@dataclass(frozen=True)
class Result:
    outcome: str
    reason: str
    next_actor: str = ""
    head: str = ""
    title: str = ""
    landed: str = ""
    status: HTTPStatus = HTTPStatus.CONFLICT
    review: int | None = None

    @property
    def can_retry(self) -> bool:
        return self.status == HTTPStatus.SERVICE_UNAVAILABLE


# An ask the worker finishes: its version, the preview start that had already ended by then, and whether a new one was requested.
@dataclass(frozen=True)
class Pending:
    head: str
    ended: int
    started: bool


RESULT = TypeAdapter(Result)
CHECKS_WAIT = "A required check hasn't passed, or another check is pending or failing."
CHECKS_PENDING = "Checks are pending or failing."
CONFLICTS = "The change has conflicts."
BEHIND = "The change is behind the default branch."
REVIEW_WAIT = "Waiting for a requested or required review on the git host."
HOST_CHECKING = "The git host is still checking mergeability."
BUILD_WAIT = "Waiting for a verified build of this change."
NEEDS_SERVER = "This change's preview has no server."
NEWER_VERSION = "The change got a newer version."
PRODUCT_CHANGED = "The product or its Client changed. Prepare the preview again."
QUESTION_CHANGED = "The review changed. Refresh the change before asking again."
NOT_OPEN = "The change must be open, ready and sourced from this repository."
NO_KEY = "Launchplane has no merge key here, so it can't read this change's checks. If it is only behind, update it instead."
NEWER_HEAD = "Changed head. Open the current change before merging."


ASK_FIRST = "Prepare this change for Client review."
NOT_ASKED = "The change's notes say there is nothing for the Client to test."
ASK_REFUSED = Result(
    "refused", "Only an administrator or the seat that holds this product can ask its Client.", status=HTTPStatus.FORBIDDEN
)


def waiting(reason: str, actor: str = "Administrator") -> Result:
    return Result("waiting", reason, actor)


def behind(reason: str = BEHIND) -> Result:
    return Result("behind", reason, "Change author")


def unknown(reason: str) -> Result:
    return Result("waiting", reason, "Administrator", status=HTTPStatus.SERVICE_UNAVAILABLE)


def succeeded(commit: Commit, *, already: bool) -> Result:
    return Result(
        "already_merged" if already else "merged",
        "Already merged" if already else "Merged",
        head=commit.parents[1],
        landed=commit.revision,
        status=HTTPStatus.OK,
    )


def manages_changes(env: api.Environment) -> bool:
    return not env.su and env.is_system() and not has_group(env, "launchplane.group_client")


def can_ask_client(env: api.Environment, product: str) -> bool:
    may_ask = manages_changes(env) or (not env.su and is_seat(env) and can_work_on(env, product))
    return bool(env.user["active"]) and may_ask


def admin_session(env: api.Environment) -> bool:
    return bool(
        http.request
        and current.session.uid == env.uid
        and "Authorization" not in current.httprequest.headers
        and manages_changes(env)
    )


def change_source(env: api.Environment, product: str, *, internal: bool) -> tuple[Product, Publisher]:
    row = RequestStore.registration(env, product)
    description = RequestStore.description(row)
    source = description.publishing_source
    if not row["active"]:
        raise MergeRefused(SITE_ARCHIVED)
    if product == CONTROL_PRODUCT:
        raise MergeRefused("Launchplane doesn't merge its own changes.")
    if source is None:
        raise MergeRefused("The product's description needs a publisher before its changes can be reviewed or merged.")
    if description.single_instance and not internal:
        raise MergeRefused("A bot has no preview for a Client to review. Ask the Director how this bot's Client sees changes.")
    # A seat may ask, but may not read the stage itself.
    if row.sudo().production_use == PRELAUNCH:
        if not internal:
            raise MergeRefused("Prelaunch uses standing acceptance. Merge the checked change without a Client review.")
        return row, source
    if is_director_client(row["client_id"]) != internal:
        raise MergeRefused("This product has no separate Client to ask.")
    return row, source


# A seat may not read the stage itself.
def merges_without_client(product: Product) -> bool:
    return product.sudo().production_use == PRELAUNCH or is_director_client(product["client_id"])


@dataclass(frozen=True)
class RepositoryOwners:
    names: dict[int, str]
    numbers: dict[str, int]

    def refuse(self, product: Product, repository: int) -> Result | None:
        owners = [owner for owner, name in self.names.items() if self.numbers[name] == repository]
        return None if owners == product.ids else waiting("Only a repository that belongs to one product can be reviewed or merged.")


def published_repositories(env: api.Environment) -> dict[int, str]:
    products = records(env(su=True), Product).search([])
    sources = {product.ids[0]: RequestStore.description(product).publishing_source for product in products}
    return {product: source.repository for product, source in sources.items() if source}


def read_owners(env: api.Environment) -> RepositoryOwners:
    names = published_repositories(env)
    return RepositoryOwners(names, repository_numbers(names.values()))


def lock_owner(env: api.Environment, owners: RepositoryOwners, product: Product, repository: int) -> Result | None:
    changed = waiting("A product's record is changing. Check the change again.", "Launchplane")
    try:
        with env.cr.savepoint(flush=False):
            # PostgreSQL cancels its own cleanup of the table after one second of this wait.
            env.cr.execute("SET LOCAL lock_timeout = '2s'")  # pyright: ignore[reportUnknownMemberType]
            env.cr.execute("LOCK TABLE launchplane_product IN SHARE MODE", log_exceptions=False)  # pyright: ignore[reportUnknownMemberType]
            env.cr.execute("SET LOCAL lock_timeout TO DEFAULT")  # pyright: ignore[reportUnknownMemberType]
    except OperationalError:
        return changed
    return changed if published_repositories(env) != owners.names else owners.refuse(product, repository)


def merge_receipts(env: api.Environment) -> MergeReceipt:
    # noinspection PyTypeChecker
    return records(env(su=True), MergeReceipt)


def in_flight(receipts: MergeReceipt, identity: RepositoryIdentity) -> MergeReceipt:
    return receipts.search(
        [("repository", "=", str(identity.repository_id)), ("finished", "=", False), ("tree", "!=", False)], limit=1
    )


# GitHub answers or times out within the wait, so even a lost reply never holds a question for longer.
def is_being_merged(env: api.Environment, repository: int, number: int) -> bool:
    sent = env.cr.now() - MERGE_SETTLE_WAIT
    scope = fields.Domain([("repository", "=", str(repository)), ("change", "=", number)])
    return bool(merge_receipts(env).search_count(scope & fields.Domain([("tree", "!=", False), ("create_date", ">", sent)])))


# Any Client, so one who follows another still gets a change that was once asked about.
def was_ever_asked(env: api.Environment, repository: int, number: int) -> bool:
    scope = fields.Domain([("repository", "=", str(repository)), ("change", "=", number), ("tree", "=", False)])
    return bool(merge_receipts(env).search_count(scope, limit=1))


# What this product's own Client was last asked or said. Another Client's answer is not theirs.
def current_review(env: api.Environment, product: Product, number: int, repository: str | int = "") -> MergeReceipt:
    own = [("product_id", "=", product.id), ("client_id", "=", product["client_id"].id)]
    scope = fields.Domain([*own, ("change", "=", number), ("tree", "=", False)])
    if repository:
        scope &= fields.Domain("repository", "=", str(repository))
    return merge_receipts(env).search(scope, order="id desc", limit=1)


class Said(StrEnum):
    NOTHING = ""
    ASKED = "Asked"
    APPROVED = "Approved"
    DECLINED = "Declined"


# The one reading of a Client's answer. "Not right" counts over the "Looks right" it took back.
def client_says(review: MergeReceipt) -> Said:
    if not review or review.withdrawn:
        return Said.NOTHING
    if review["declined_by_id"]:
        return Said.DECLINED
    if review["approved_by_id"]:
        return Said.APPROVED
    return Said.NOTHING if review.finished else Said.ASKED


def lock_repository(env: api.Environment, repository: int | str) -> bool:
    env.cr.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"merge/{repository}"])  # pyright: ignore[reportUnknownMemberType]
    return env.cr.fetchone() == (True,)


# Held only while records are saved, never during a call to GitHub, so waiting for it is short.
def lock_answers(env: api.Environment, repository: str) -> None:
    env.cr.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"merge/{repository}"])  # pyright: ignore[reportUnknownMemberType]


def waiting_on_review(review: MergeReceipt) -> Result:
    return Result(
        "client_review",
        f"Change {review.change} is waiting for the Client to review its preview.",
        "Client",
        review=review.ids[0],
    )


def approved(review: MergeReceipt) -> Result:
    return Result("approved", "The Client approved this change.", "Launchplane", status=HTTPStatus.OK, review=review.ids[0])


def changed_since_approval() -> Result:
    return Result("changed", "The approved change differs or could not be compared. Ask the Client again.", "Change author")


# With `strict`, a comparison that can't be made is an error instead of a difference.
def matches_review(host: MergeHost, review: MergeReceipt | PressedMerge, change: Change, base: str, *, strict: bool = False) -> bool:
    versions = str(review.base), str(review.head), base, change.head
    return review.target == change.target and host.same_change(*versions, strict=strict)


# "Not right" stands until this Client takes it back or the change's own content changes, whoever asks and however.
def standing_decline(env: api.Environment, host: MergeHost, product: Product, change: Change) -> Result | None:
    review = current_review(env, product, change.number, host.identity.repository_id)
    if client_says(review) != Said.DECLINED or not matches_review(host, review, change, host.merge_base(change), strict=True):
        return None
    return waiting(CLIENT_DECLINED, "Change author")


def read_preview(env: api.Environment, product: Product, number: int) -> PreviewReading:
    lane = str(product.name), f"preview-{number}"
    try:
        target = hosts.lane_host(env, *lane)
        if target is None:
            return PreviewReading(None, has_server=False)
        read = inventory.read_from_host if http.request else inventory.read_inventory
        snapshot = read(env, visible_products(env), target)
    except ContainerHostError, inventory.InventoryUnavailable:
        return PreviewReading(None)
    return describe_preview(env, product, lane[1], snapshot)


def record_client_review(
    env: api.Environment,
    repository: int,
    owners: RepositoryOwners,
    product: Product,
    source: Publisher,
    change: Change,
    base: str,
    existing: MergeReceipt,
    was_open: bool,
    unchanged: bool,
    build: str,
    title: str,
) -> Result:
    if wait := lock_owner(env, owners, product, repository):
        return wait
    row, current_source = change_source(env, str(product.name), internal=False)
    if (row.id, row["client_id"].id, current_source) != (product.id, product["client_id"].id, source):
        return waiting(PRODUCT_CHANGED)
    if is_being_merged(env, repository, change.number):
        return waiting("This change is being merged.", "Launchplane")
    review = current_review(env, row, change.number, repository)
    if review != existing or (review.finished and was_open):
        return waiting(QUESTION_CHANGED)
    if unchanged:
        if client_says(review) == Said.APPROVED:
            return approved(review)
        if (review.head, review.preview_build) == (change.head, build):
            return waiting_on_review(review)
    review = keep_client_review(env, row, repository, change, base, build, title, "Review the tested preview before merging.")
    return waiting_on_review(review)


def keep_client_review(
    env: api.Environment, product: Product, repository: int, change: Change, base: str, build: str, title: str, reason: str
) -> MergeReceipt:
    receipts = merge_receipts(env)
    # Only the newest question can be answered, whoever was asked before.
    earlier = [("product_id", "=", product.id), ("repository", "=", str(repository)), ("change", "=", change.number)]
    receipts.search([*earlier, ("tree", "=", False), ("finished", "=", False)]).write({"finished": True})
    return receipts.create(
        {
            "repository": str(repository),
            "product_id": product.id,
            "client_id": product["client_id"].id,
            "change": change.number,
            "target": change.target,
            "head": change.head,
            "base": base,
            "preview_build": build,
            "title": title,
            "reason": reason,
            "actor_id": env.uid,
            "finished": False,
        }
    )


def restart_preview(env: api.Environment, product: Product, publication: Publication, ended: MoveRequest) -> Result:
    from .moves import admit_request

    asked = Asked(product=str(product.name), lane=str(ended.lane), work=Work.MOVE, run=publication.run)
    reply = admit_request(env, asked, f"restart-preview:{ended.id}")
    if reply.status_code != HTTPStatus.ACCEPTED:  # pyright: ignore[reportUnknownMemberType]
        return waiting(json.loads(reply.get_data())["error"])  # pyright: ignore[reportUnknownMemberType]
    return waiting(PREVIEW_STARTING, "Preview worker")


def request_preview(
    env: api.Environment,
    row: Product,
    source: Publisher,
    repository: int,
    number: int,
    publication: Publication,
    pending: Pending | None,
    *,
    paused: bool,
) -> Result:
    lane = f"preview-{number}"
    if pending_idle_pause(env, row.ids[0], lane):
        return waiting("The preview is finishing its pause.", "Preview worker")
    last, start = last_lane_request(env, row.ids[0], lane), last_start(env, row.ids[0], lane)
    if gave_up_on(start, publication):
        if pending and start.ids[0] > pending.ended:
            return why_it_ended(start)
        if not pending and not paused:
            return restart_preview(env, row, publication, start)
    # A preview that fell asleep while the Client waited to be asked has to be woken again.
    if pending and pending.started and not (paused and is_idle_pause(last)):
        return follow_start(env, source, publication, pending, last, lane)
    if paused:
        queue_wake(env, row, lane)
    env = env(su=True)
    if not keep_wake(env, WakeHint(source.repository, repository, source.workflow)):
        return waiting("Check that the preview repository has one registered product.")
    return waiting(PREVIEW_STARTING, "Preview worker")


def why_it_ended(start: MoveRequest) -> Result:
    return waiting(PREVIEW_CANCELLED) if start.stands == Stands.CANCELLED else waiting(PREVIEW_FAILED, "Change author")


def follow_start(
    env: api.Environment, source: Publisher, publication: Publication, pending: Pending, last: MoveRequest, lane: str
) -> Result:
    ours = last.work == Work.END_MAINTENANCE or starts_build(last, publication)
    if ours and last.ids[0] != pending.ended:
        if last.stands in (Stands.CANCELLED, Stands.FAILED):
            return why_it_ended(last)
        return waiting(ROOM_WAIT if waits_for_room(last) else PREVIEW_STARTING, "Preview worker")
    held = wake_reason(env, source.repository)
    if held == f"Waiting for a readable host for {lane}.":
        return waiting("The preview's server isn't answering.", "Preview worker")
    # The other waits are Launchplane's own steps, and may be about another preview.
    return waiting(PREVIEW_STARTING if held.startswith("Waiting") else held or PREVIEW_STARTING, "Preview worker")


def prepare_client_review(env: api.Environment, product: str, number: int) -> Result:
    return prepare_review(env, product, number) if admin_session(env) else ASK_REFUSED


# With `pending`, the worker finishes what an administrator's session asked for.
def prepare_review(env: api.Environment, product: str, number: int, pending: Pending | None = None) -> Result:
    if not can_ask_client(env, product):
        return ASK_REFUSED
    try:
        row, source = change_source(env, product, internal=False)
        with review_host(source.repository) as host:
            repository = host.identity.repository_id
            change = host.change(number)
            if wait := check_before_asking(env, host, product, change, pending) or standing_decline(env, host, row, change):
                return wait
            publication = host.preview(source, change)
            if not publication:
                return waiting(BUILD_WAIT, "CI")
            base = host.merge_base(change)
            existing = current_review(env, row, number, repository)
            was_open = bool(existing and not existing.finished)
            unchanged = was_open and matches_review(host, existing, change, base)
            title = read_title(host, change)
        preview = read_preview(env, row, number)
        serving = preview.build
        if serving is None:
            silent = waiting("The preview host did not answer. Retry when it responds.", "Launchplane")
            return silent if preview.has_server else Result(NO_SERVER, NEEDS_SERVER, "Administrator")
        if serving != publication.build:
            started = request_preview(env, row, source, repository, number, publication, pending, paused=preview.paused)
            return replace(started, head=change.head)
        owners = read_owners(env)
        with env.registry.cursor() as guard:
            if not lock_repository(env(cr=guard), repository):
                return waiting("Another change is being prepared. Retry the preview.", "Launchplane")
            with env.registry.cursor() as cursor:
                return record_client_review(
                    env(cr=cursor),
                    repository,
                    owners,
                    row,
                    source,
                    change,
                    base,
                    existing,
                    was_open,
                    unchanged,
                    publication.build,
                    title,
                )
    except (MergeRefused, ProductError, Refused) as error:
        return waiting(str(error))
    except ContainerHostError:
        return unknown(PREVIEW_NOT_READY)
    except (GitHostError, inventory.InventoryUnavailable, OperationalError) as error:
        return unknown(str(error))


def client_review(env: api.Environment, number: int | None = None, *, preview: tuple[int, int] | None = None) -> MergeReceipt:
    receipts = merge_receipts(env)
    if env.su or current.session.uid != env.uid or "Authorization" in current.httprequest.headers:
        return receipts.browse()
    if not env.user["active"] or not has_group(env, "launchplane.group_client") or has_group(env, "launchplane.group_agent"):
        return receipts.browse()
    partner = env.user["partner_id"].id
    scope: list[tuple[str, str, str | int | bool]] = [
        ("tree", "=", False),
        ("client_id", "=", partner),
        ("product_id.client_id", "=", partner),
        ("product_id.active", "=", True),
        ("product_id.production_use", "!=", PRELAUNCH),
    ]
    if number is not None:
        scope.append(("id", "=", number))
    if preview is not None:
        product, change = preview
        scope.extend([("product_id", "=", product), ("change", "=", change)])
    return receipts.search(fields.Domain(scope), order="id desc")


def check_before_asking(
    env: api.Environment, host: MergeHost, product: str, change: Change, pending: Pending | None
) -> Result | None:
    if pending and change.head != pending.head:
        return waiting(NEWER_VERSION)
    if wait := check_readiness(host, change, preview=True):
        return wait
    if change.readiness == MergeReadiness.READY:
        return None
    if http.request:
        checks = ask_worker(env, product, change.number, change.head, checks=True)
    else:
        checks = read_checks(env, product, change.number, change.head)
    return None if checks.outcome == "passed" else checks


def check_readiness(host: MergeHost, change: Change, *, preview: bool) -> Result | None:
    if change.target != change.default_branch or (not preview and change.target != host.target):
        return waiting(str(ChangedTarget()), "Change author")
    if change.state != "open":
        return waiting(NOT_OPEN, "Change author")
    if change.readiness == MergeReadiness.CONFLICT:
        return waiting(CONFLICTS, "Change author")
    if change.readiness == MergeReadiness.BEHIND:
        return None if preview else behind()
    if change.readiness == MergeReadiness.REQUIREMENTS:
        if host.waiting_for_review(change):
            return waiting(REVIEW_WAIT, "Reviewer")
        if not preview and not host.checks_passed(change):
            return waiting(CHECKS_WAIT, "CI or change author")
    if change.readiness == MergeReadiness.CHECKS:
        return waiting(CHECKS_PENDING, "CI or change author")
    if change.readiness not in (MergeReadiness.READY, MergeReadiness.REQUIREMENTS) or (not preview and not change.candidate):
        return waiting(HOST_CHECKING, "Git host")
    return None


def ready_change(host: MergeHost, source: Publisher, change: Change) -> CheckedChange | Result:
    if wait := check_readiness(host, change, preview=False):
        running = wait.next_actor == "CI or change author" and host.checks_running(change)
        return replace(wait, outcome="running", next_actor="CI") if running else wait
    if host.merge_base(change) != change.base:
        return behind()
    try:
        host.rules(change.base)
    except MovedBase:  # Another change landed while this one was checked.
        return behind()
    candidate = host.commit(change.candidate)
    if candidate.parents != (change.base, change.head):
        return waiting("Waiting for a test merge of the current base and head.", "Git host")
    if host.commit(change.head).tree != candidate.tree:
        return waiting("Merging would change this change's files. Update it from the default branch.", "Change author")
    publication = host.preview(source, change)
    return CheckedChange(candidate, publication) if publication else waiting(BUILD_WAIT, "CI")


def landed_change(host: MergeHost, change: Change, head: str, receipt: MergeReceipt | None = None) -> Commit | Result:
    if not change.merged:
        return unknown(f"Merge outcome unknown for Change {change.number}. Read the change again.")
    if change.target != change.default_branch or (receipt and change.target != receipt.target):
        return Result("landed_elsewhere", f"Landed on {change.target}, not the default branch.", "Owner", landed=change.candidate)
    landed = host.landed(change)
    if not landed or len(landed.parents) != 2:
        return unknown("Could not verify the merged head on the default branch.")
    if head and landed.parents[1] != head:
        return waiting("Changed head. The requested head did not land.", "Change author")
    if receipt and (landed.parents[0], landed.tree) != (receipt.base, receipt.tree):
        return waiting("The landed change differs from the recorded base or tested tree.")
    return landed


def finish(receipt: MergeReceipt, landed: str = "") -> None:
    receipt.write({"finished": True, "landed": landed})
    receipt.env.cr.commit()  # pyright: ignore[reportUnknownMemberType]


def unmerged_state(change: Change) -> str:
    return json.dumps((change.state, change.target, change.default_branch, change.base, change.head, change.candidate))


def settle_unmerged(receipt: MergeReceipt, change: Change) -> None:
    state = unmerged_state(change)
    now = datetime.now(UTC).replace(tzinfo=None)
    seen = receipt.unmerged_at
    if not seen or receipt.unmerged_state != state:
        receipt.write({"unmerged_at": now, "unmerged_state": state})
    elif now - seen >= MERGE_SETTLE_WAIT:
        finish(receipt)


def run_merge(
    env: api.Environment,
    host: MergeHost,
    product: Product,
    source: Publisher,
    number: int,
    head: str,
    reason: str,
    review: MergeReceipt,
    press: PressedMerge | None = None,
) -> Result:
    receipts = merge_receipts(env)
    repository = [("repository", "=", str(host.identity.repository_id))]
    pending = in_flight(receipts, host.identity)
    change = host.change(pending.change if pending else number)
    if pending:
        if not change.merged:
            settle_unmerged(pending, change)
        elif pending.change != number:
            reconcile(host, change, "", pending)
        if not pending.finished and (not change.merged or pending.change != number):
            return unknown(f"Merge outcome unknown for Change {pending.change}. Read the change again.")
        if pending.change != number:
            change = host.change(number)
            pending = receipts.browse()
    if (
        not (pending and not pending.finished)
        and not change.merged
        and change.state == "open"
        and change.target == change.default_branch == host.target
        and change.readiness == MergeReadiness.UNKNOWN
    ):
        time.sleep(MERGEABILITY_RECHECK_DELAY)
        change = host.change(number)
    head = change.head if head == APPROVED_HEAD else head
    if change.merged:
        if not pending and change.candidate:
            pending = receipts.search([*repository, ("change", "=", number), ("tree", "!=", False)], order="id desc", limit=1)
        if review and not pending:
            return waiting("The change merged without a recorded test tree. Check the landing.")
        result = reconcile(host, change, head, pending)
    else:
        result = evaluate_attempt(receipts, host, product, source, change, head, reason, review, press)
    return replace(result, head=result.head or change.head, title=change.title)


def reconcile(host: MergeHost, change: Change, head: str, receipt: MergeReceipt, *, already: bool = True) -> Result:
    expected = str(receipt.head) if receipt else head
    try:
        landed = landed_change(host, change, expected, receipt)
    except GitHostError as error:
        landed = unknown(MERGER_UNAVAILABLE if isinstance(error, GitHostUnresponsiveError) else str(error))
    if isinstance(landed, Result):
        if receipt and not receipt.finished and change.merged:
            if landed.status == HTTPStatus.SERVICE_UNAVAILABLE:
                _logger.warning(
                    "The git host reports change %s in %s merged, but its landing could not be verified.",
                    change.number,
                    host.identity.repository,
                )
            finish(receipt, landed.landed)
        return landed
    result = succeeded(landed, already=already)
    if receipt and not receipt.landed:
        if receipt["review_id"]:
            receipt["review_id"].write({"finished": True, "landed": landed.revision})
        finish(receipt, landed.revision)
        try:
            with merge_host(host.identity.repository) as writer:
                if writer.identity != host.identity:
                    raise MergeRefused("The repository's name now belongs to another repository.")
                writer.delete_branch(change, landed.parents[1])
        except GitHostError:
            _logger.warning(
                "Check the source branch for merged change %s in %s. Cleanup was not confirmed.",
                change.number,
                host.identity.repository,
            )
            result = replace(
                result,
                reason="Merged. Check the source branch because cleanup could not be confirmed.",
                next_actor="Administrator",
            )
    return result if not head or head == landed.parents[1] else waiting("Changed head.", "Change author")


def reserve_merge(
    env: api.Environment,
    identity: RepositoryIdentity,
    owners: RepositoryOwners,
    product: Product,
    change: Change,
    tree: str,
    reason: str,
    review: MergeReceipt,
    source: Publisher,
) -> int | Result:
    internal = merges_without_client(product)
    with env.registry.cursor() as guard:
        if not lock_repository(env(cr=guard), identity.repository_id):
            return waiting("Another merge is in progress for this repository.", "Launchplane")
        with env.registry.cursor() as cursor:
            journal = env(cr=cursor)
            if wait := lock_owner(journal, owners, product, identity.repository_id):
                return wait
            receipts = merge_receipts(journal)
            if in_flight(receipts, identity):
                return waiting("Another merge is in progress for this repository.", "Launchplane")
            name = str(product.with_env(journal).name)
            product, current_source = change_source(journal, name, internal=internal)
            if current_source != source:
                return waiting("The publisher changed. Check the change again.")
            # Read here, because the Client can take their answer back until this reservation is saved.
            standing = current_review(journal, product, change.number, identity.repository_id)
            if review and (standing != review or standing.finished or check_approval(product, standing)):
                return waiting("The preview review changed. Check the change again.")
            if not (review or internal) and was_ever_asked(journal, identity.repository_id, change.number):
                return waiting("The preview review changed. Check the change again.")
            if review and (product.id, product["client_id"].id) != (review["product_id"].id, review["client_id"].id):
                return waiting("The Client changed. Prepare the current preview again.")
            receipt = receipts.create(
                {
                    "repository": str(identity.repository_id),
                    "change": change.number,
                    "target": change.target,
                    "head": change.head,
                    "base": change.base,
                    "tree": tree,
                    "review_id": review.id,
                    "product_id": review["product_id"].id if review else False,
                    "reason": reason,
                    "actor_id": env.uid,
                    "finished": False,
                }
            )
            return receipt.ids[0]


def check_unasked(host: MergeHost, product: Product, change: Change, review: MergeReceipt) -> Result | None:
    if review or merges_without_client(product):
        return None
    unasked = says_nothing_to_test(change) and not was_ever_asked(product.env, host.identity.repository_id, change.number)
    return None if unasked else waiting(ASK_FIRST)


def check_change(
    env: api.Environment,
    host: MergeHost,
    product: Product,
    source: Publisher,
    change: Change,
    review: MergeReceipt,
    press: PressedMerge | None = None,
) -> CheckedChange | Result:
    if press and change.state == "open":
        # Anyone's push ends it, even one with the same content. Only Launchplane's own update from the default branch doesn't.
        updated = host.was_only_updated(str(press.head), change.head, change.target)
        if not (updated and matches_review(host, press, change, host.merge_base(change), strict=True)):
            return Result("changed", NEWER_HEAD, "Change author")
    checked = ready_change(host, source, change)
    if isinstance(checked, Result):
        return checked
    if preview_update_failed(env, product.ids[0], change.number, checked.publication.build):
        return waiting(
            "The preview's module update failed. Check the preview request and retry the preview once the cause is fixed.",
            "Change author or administrator",
        )
    if review and not matches_review(host, review, change, change.base):
        return changed_since_approval()
    return check_unasked(host, product, change, review) or checked


def evaluate_attempt(
    receipts: MergeReceipt,
    host: MergeHost,
    product: Product,
    source: Publisher,
    change: Change,
    head: str,
    reason: str,
    review: MergeReceipt,
    press: PressedMerge | None = None,
) -> Result:
    if head and head != change.head:
        return waiting(NEWER_HEAD, "Change author")
    env = receipts.env
    checked = check_change(env, host, product, source, change, review, press)
    if isinstance(checked, Result):
        return checked
    if not merges_without_client(product):
        reason = "The Client approved this change." if review else NOT_ASKED
    if not head:
        return Result("ready", "Ready to merge", "Administrator", status=HTTPStatus.OK, review=review.ids[0] if review else None)
    owners = read_owners(env)
    try:
        confirmed = host.confirm_change(change)
    except MovedBase:
        return behind()
    if wait := check_unasked(host, product, confirmed, review):
        return wait
    reserved = reserve_merge(env, host.identity, owners, product, change, checked.commit.tree, reason, review, source)
    if isinstance(reserved, Result):
        return reserved
    try:
        host.submit_merge(change)
    except MergeRefused as error:
        with env.registry.cursor() as cursor:
            finish(merge_receipts(env(cr=cursor)).browse(reserved))
        return Result("refused", str(error), "Administrator")
    observed = host.change(change.number)
    with env.registry.cursor() as cursor:
        receipt = merge_receipts(env(cr=cursor)).browse(reserved)
        if not observed.merged:
            settle_unmerged(receipt, observed)
        return reconcile(host, observed, head, receipt, already=False)


def check_approval(product: Product, review: MergeReceipt) -> Result | None:
    said = client_says(review) if review["client_id"] == product["client_id"] else Said.NOTHING
    if said == Said.DECLINED:
        return waiting(CLIENT_DECLINED, "Change author")
    if said == Said.NOTHING or (review.finished and not review.landed):
        return waiting(ASK_FIRST)
    return None if said == Said.APPROVED else waiting_on_review(review)


def merge_with_host(
    env: api.Environment,
    product: Product,
    source: Publisher,
    number: int,
    head: str,
    reason: str,
    review: MergeReceipt,
    press: PressedMerge | None,
) -> Result:
    try:
        with env.registry.cursor() as journal, merge_host(source.repository, "merge" if head else "inspect") as host:
            if not head and (wait := read_owners(env).refuse(product, host.identity.repository_id)):
                return wait
            if review and review.repository != str(host.identity.repository_id):
                return waiting("The product's repository changed. Prepare this change for Client review.")
            if press and press.repository != str(host.identity.repository_id):
                return Result("changed", NEWER_HEAD, "Administrator")
            return run_merge(env(cr=journal), host, product, source, number, head, reason, review, press)
    except NoMergeKey as error:
        return waiting(f"The Client approved version {str(review.head)[:12]}. {error}" if review else str(error))


def run(env: api.Environment, product: str, number: int, head: str = "", reason: str = "") -> Result:
    if not manages_changes(env):
        return Result("refused", "Only a signed-in administrator can merge a change.", status=HTTPStatus.FORBIDDEN)
    result = merge_change(env, product, number, head, reason)
    # GitHub works out again whether a change can merge each time another one lands.
    if head and (result.outcome == "behind" or result.reason == HOST_CHECKING):
        from .pressed_merges import keep_press

        return keep_press(env, product, number, head, reason)
    return result


# The caller has checked who may merge.
def merge_change(
    env: api.Environment, product: str, number: int, head: str = "", reason: str = "", press: PressedMerge | None = None
) -> Result:
    try:
        row = RequestStore.registration(env, product)
        internal = merges_without_client(row)
        row, source = change_source(env, product, internal=internal)
        review = merge_receipts(env)
        if internal and head and not reason:
            return waiting("Give the reason this change is internal.")
        if not internal:
            review = current_review(env, row, number)
            if review and (wait := check_approval(row, review)):
                return wait
        return merge_with_host(env, row, source, number, head, reason, review, press)
    except MergeRefused as error:
        return waiting(str(error))
    except ProductError as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(MERGER_UNAVAILABLE if isinstance(error, GitHostUnresponsiveError) else str(error))
    except OperationalError:
        return unknown("Could not verify the merge receipt in Launchplane's database.")


def unread_checks(refusal: MergeRefused) -> Result:
    if isinstance(refusal, NoMergeKey):
        return waiting(NO_KEY)
    return waiting(str(refusal))


def read_checks(env: api.Environment, product: str, number: int, head: str) -> Result:
    if not can_ask_client(env, product):
        return Result("refused", "Only a signed-in administrator can read a change.", status=HTTPStatus.FORBIDDEN)
    try:
        _, source = change_source(env, product, internal=False)
        with merge_host(source.repository, "inspect") as host:
            change = host.change(number)
            if change.head != head:
                return waiting("Changed head. Ask again about the current change.", "Administrator")
            if wait := check_readiness(host, change, preview=True):
                return wait
            if not host.checks_passed(change):
                return waiting(CHECKS_WAIT, "CI or change author")
        return Result("passed", "", status=HTTPStatus.OK)
    except MergeRefused as error:
        return unread_checks(error)
    except ProductError as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(str(error))


def change_operation(env: api.Environment, arguments: dict[str, JsonValue]) -> Reply:
    product, number, head, reason = (arguments[name] for name in ("product", "change", "head", "reason"))
    if not (isinstance(product, str) and type(number) is int and isinstance(head, str) and isinstance(reason, str)):
        raise ValueError("The operation needs a product, a change and its head.")
    checks = arguments.get("checks") is True
    result = read_checks(env, product, number, head) if checks else run(env, product, number, head, reason)
    return Reply(status=HTTPStatus.OK, body=RESULT.dump_python(result, mode="json"))


def ask_worker(env: api.Environment, product: str, number: int, head: str = "", reason: str = "", *, checks: bool = False) -> Result:
    if not admin_session(env):
        return Result("refused", "Only a signed-in administrator can merge a change.", status=HTTPStatus.FORBIDDEN)
    arguments: dict[str, JsonValue] = {"product": product, "change": number, "head": head, "reason": reason, "checks": checks}
    try:
        reply = call_operation(env, "change", arguments, seconds=125)
    except OperationsUnavailable:
        return unknown("Launchplane's worker did not answer. Open the change again before retrying.")
    if reply.status != HTTPStatus.OK:
        return unknown("Launchplane's worker could not check this change. Open it again before retrying.")
    return RESULT.validate_python(reply.body)


def is_merge_sent(review: MergeReceipt) -> bool:
    return bool(merge_receipts(review.env).search_count([("review_id", "=", review.ids[0]), ("finished", "=", False)]))


# Apart from the answer, so it never costs the Client theirs. Without it, the worker's next look still finds the approval.
def wake_merge(env: api.Environment, product: int, repository: int) -> None:
    try:
        with env.registry.cursor() as cursor:
            env = env(cr=cursor, su=True)
            source = RequestStore.description(records(env, Product).browse(product)).publishing_source
            if source:
                keep_wake(env, WakeHint(source.repository, repository, None))
    except IntegrityError, OperationalError, ProductError:
        _logger.warning("Could not wake the merges of product %s. The worker looks again by itself.", product)


def record_decision(env: api.Environment, number: int, reason: str, *, approve: bool) -> Result:
    review = client_review(env, number)
    if not review or not review.try_lock_for_update(allow_referencing=True):
        return waiting(REVIEW_CHANGED, "Client")
    newest = current_review(review.env, review["product_id"], review.change, str(review.repository))
    if review.finished or review != newest:
        return waiting(REVIEW_ENDED, "Client")
    if approve:
        if client_says(review) != Said.APPROVED:
            review.write({"approved_by_id": env.uid, "approved_at": datetime.now(UTC).replace(tzinfo=None)})
        return approved(review)
    if is_merge_sent(review):
        return waiting(ALREADY_MERGING, "Launchplane")
    review.write({"declined_by_id": env.uid, "declined_because": reason, "finished": True})
    return Result("declined", "The Client declined this preview.", "Change author", status=HTTPStatus.OK)


def wait_for_preview(env: api.Environment, product: Product, number: int, *, paused: bool) -> Result:
    try:
        if paused and queue_wake(env, product, f"preview-{number}"):
            return waiting(PREVIEW_WAKING, "Preview worker")
    except ContainerHostError:
        return unknown(PREVIEW_NOT_READY)
    return waiting(PREVIEW_NOT_READY, "Client")


def approval_wait(env: api.Environment, review: MergeReceipt) -> Result | None:
    product = review["product_id"].with_env(env)
    observed = read_preview(env, product, review.change)
    if not observed.build:
        return wait_for_preview(env, product, review.change, paused=observed.paused)
    return waiting(CHANGED_PREVIEW) if observed.build != review.preview_build else None


# Asks GitHub, because a landing Launchplane could not verify leaves no record. If GitHub is silent, the Client's word counts.
def has_landed(review: MergeReceipt) -> bool:
    try:
        with reviewed_host(review) as host:
            return host.change(review.change).merged
    except GitHostError, ProductError:
        return False


def take_back_wait(review: MergeReceipt) -> Result | None:
    if client_says(review) != Said.APPROVED or not has_landed(review):
        return None
    return waiting(ALREADY_MERGING, "Launchplane")


def decide_review(env: api.Environment, number: int, head: str, build: str, reason: str = "", *, approve: bool) -> Result:
    review = client_review(env, number)
    if not review:
        return Result("refused", "Review unavailable.", status=HTTPStatus.NOT_FOUND)
    if (head, build) != (review.head, review.preview_build):
        return waiting(STALE_PREVIEW_TAB, "Client")
    if len(reason) > REASON_LIMIT:
        return Result("refused", NEEDS_REASON, "Client", status=HTTPStatus.UNPROCESSABLE_ENTITY)
    try:
        if review.finished:
            return waiting(REVIEW_ENDED, "Client")
        if wait := approval_wait(env, review) if approve else take_back_wait(review):
            return wait
        Gate(process_secrets).refuse(reason)
        # A merge reserves under the same lock, so an answer is either in time or too late.
        with env.registry.cursor() as guard:
            lock_answers(env(cr=guard), str(review.repository))
            with env.registry.cursor() as cursor:
                result = record_decision(env(cr=cursor), number, reason, approve=approve)
        if approve and result.outcome == "approved":
            wake_merge(env, review["product_id"].id, int(str(review.repository)))
        return result
    except (CarriesASecret, ProductError, Refused) as error:
        return waiting(str(error))
    except AccessError:
        return waiting("The serving preview could not be read for this Client.")
    except (inventory.InventoryUnavailable, OperationalError) as error:
        return unknown(str(error))


def is_current_decline(review: MergeReceipt) -> bool:
    return bool(
        client_says(review) == Said.DECLINED
        and not review.landed
        and review.ids == current_review(review.env, review["product_id"], review.change, str(review.repository)).ids
    )


# "Looks right" can be taken back until its merge is sent, and "Not right" until the change closes.
def can_undo_answer(review: MergeReceipt, actor: int) -> bool:
    if client_says(review) != Said.APPROVED:
        return review["declined_by_id"].id == actor and is_current_decline(review)
    newest = current_review(review.env, review["product_id"], review.change, str(review.repository))
    still_open = review.ids == newest.ids and not review.finished and not is_merge_sent(review)
    return bool(review["approved_by_id"].id == actor and still_open)


def reopen_review(env: api.Environment, number: int, repository: int, change: Change, base: str, undone: Said) -> Result:
    review = client_review(env, number)
    if not review or not review.try_lock_for_update(allow_referencing=True) or not can_undo_answer(review, env.uid):
        return waiting(ALREADY_MERGING if review and is_merge_sent(review) else REVIEW_ENDED, "Client")
    # Another tab may have answered since. Only the answer they saw is taken back.
    if client_says(review) != undone:
        return waiting(REVIEW_ENDED, "Client")
    review.write({"withdrawn": True, "finished": True})
    if change.head != review.head:
        from .client_asks import ask_again

        # The preview they saw is gone, so the worker asks once the updated one is ready.
        ask_again(review, change.head)
        return Result("review_reopened", "The Client is asked again about the updated change.", "Launchplane", status=HTTPStatus.OK)
    reopened = keep_client_review(
        env,
        review["product_id"],
        repository,
        change,
        base,
        str(review.preview_build),
        str(review.title or ""),
        "The Client took their answer back.",
    )
    return Result(
        "review_reopened", "The change is waiting for your answer.", "Client", status=HTTPStatus.OK, review=reopened.ids[0]
    )


def reviewed_host(review: MergeReceipt) -> AbstractContextManager[MergeHost]:
    source = RequestStore.description(review["product_id"]).publishing_source
    if source is None:
        raise MergeRefused("The product's description no longer names its publisher.")
    return review_host(source.repository, int(str(review.repository)))


def undo_answer(env: api.Environment, number: int) -> Result:
    review = client_review(env, number)
    if not review:
        return Result("refused", "Review unavailable.", status=HTTPStatus.NOT_FOUND)
    if not can_undo_answer(review, env.uid):
        return waiting(REVIEW_ENDED, "Client")
    undone = client_says(review)
    try:
        with reviewed_host(review) as host:
            repository = host.identity.repository_id
            change = host.change(review.change)
            base = host.merge_base(change) if change.state == "open" else ""
            same = bool(base) and matches_review(host, review, change, base, strict=True)
        if change.merged and undone == Said.APPROVED:
            return waiting(ALREADY_MERGING, "Launchplane")
        if not same or change.merged:
            return waiting(DECLINE_ENDED, "Client")
        with env.registry.cursor() as guard:
            lock_answers(env(cr=guard), str(review.repository))
            with env.registry.cursor() as cursor:
                return reopen_review(env(cr=cursor), number, repository, change, base, undone)
    except GitHostError, ProductError, OperationalError:
        return unknown("Could not confirm that the change is still waiting.")


LIST_MARKER = re.compile(r"^\s*[-*•]\s+")
# A Markdown link to a page on the product's own site.
SITE_LINK = re.compile(r"\[([^\[\]]+)]\((/(?![/\\])[^\s()\\]*)\)")


class ReleaseChange(NamedTuple):
    text: str
    path: str | None


def read_change(line: str) -> ReleaseChange:
    link = SITE_LINK.search(line)
    return ReleaseChange(SITE_LINK.sub(r"\1", line), link[2] if link else None)


def read_changes(text: str) -> list[ReleaseChange]:
    lines = (LIST_MARKER.sub("", line).strip() for line in without_form_words(text).splitlines())
    return [read_change(line) for line in lines if line]


def note_line(parts: list[Token], *, keep_links: bool = False) -> str:
    text: list[str] = []
    destination, words = None, 0
    for part in parts:
        if part.type in ("text", "code_inline"):
            text.append(part.content)
        elif part.type in ("softbreak", "hardbreak"):
            text.append("\n")
        elif part.type == "link_open":
            destination, words = None if part.markup or "label" in part.meta else part.attrGet("href"), len(text)
        elif part.type == "link_close" and destination:
            link = f"[{''.join(text[words:])}]({destination})"
            if keep_links and SITE_LINK.fullmatch(link):
                text[words:] = [link]
            else:
                text.append(f" ({destination})")
    return "".join(text)


CLIENT_CHANGE = re.compile(r"(?im)^(?:[-*+] )?client change:\s*(?=\S)")
# An agent's session, which some tools add to the end of a pull request.
SESSION_LINK = re.compile(r"(?m)^\s*https://claude\.ai/\S+\s*$")


NOTHING_TO_TEST = "nothing for the client to test"
# The whole section, as written: the statement with its reason on one line, then nothing but bare links.
NOTHING_TO_TEST_SECTION = re.compile(
    rf"(?im)^## client test notes[ \t]*\n\s*{NOTHING_TO_TEST}:.*\w.*(?:\s+https://\S+)*\s*(?=^##? |\Z)"
)
HIDDEN = re.compile(r"(?s)<!--.*?(?:-->|\Z)")
RENOVATE = "renovate[bot]"


# Renovate writes the same words on every update before anyone has read it, so from Renovate they say nothing.
def says_nothing_to_test(change: Change) -> bool:
    body = change.body.replace("\r\n", "\n")
    words = " ".join(body.casefold().split())
    if change.author == RENOVATE or "client change" in words or words.count("client test notes") != 1:
        return False
    # Notes inside a comment are not shown, so they count for nothing.
    return all(NOTHING_TO_TEST_SECTION.search(text) for text in (body, HIDDEN.sub("", body)))


def without_form_words(text: str) -> str:
    return CLIENT_CHANGE.sub("", text)


def client_note(body: str, *, keep_links: bool = False) -> str:
    blocks = iter(MarkdownIt("commonmark", {"store_labels": True}).parse(body))
    reading = False
    text: list[str] = []
    for block in blocks:
        if block.type == "heading_open" and block.level == 0 and block.tag in ("h1", "h2"):
            if reading:
                break
            reading = block.tag == "h2" and next(blocks).content.casefold() == "client test notes"
        elif reading and block.type == "list_item_open":
            text.append(f"{block.info}{block.markup} ")
        elif reading and block.type == "inline":
            text.append(note_line(block.children or [], keep_links=keep_links) + "\n")
        elif reading and block.type in ("code_block", "fence"):
            text.append(block.content + "\n")
    return without_form_words(SESSION_LINK.sub("", "".join(text)).strip())


def review_note(review: MergeReceipt) -> str | None:
    try:
        with reviewed_host(review) as host:
            return client_note(host.review_body(review.change, str(review.head)))
    except GitHostError, ProductError:
        return None


# The first page the change's notes link to. A look still opens the front page when GitHub can't say.
def page_to_look_at(product: Product, number: int) -> str:
    try:
        source = RequestStore.description(product).publishing_source
        if source is None:
            return "/"
        with review_host(source.repository) as host:
            note = client_note(host.change(number).body, keep_links=True)
    except GitHostError, ProductError:
        return "/"
    return next(filter(None, (change.path for change in read_changes(note))), "/")


def first_line(note: str) -> str:
    return without_form_words(note.strip()).partition("\n")[0].strip()


# The question goes out without its name rather than not at all.
def read_title(host: MergeHost, change: Change) -> str:
    try:
        return note_title(client_note(host.review_body(change.number, change.head)))
    except GitHostError:
        return ""


def note_title(note: str | None) -> str:
    return read_change(LIST_MARKER.sub("", first_line(note or ""))).text


def change_label(review: MergeReceipt) -> str:
    said = client_says(review)
    if said == Said.APPROVED and (review.landed or is_merge_sent(review)):
        return "Added" if review.landed else "Adding"
    return "" if said == Said.ASKED else str(said)


REPLACED = "This changed. Reload the page."


def client_answer(result: Result) -> str:
    return {
        REVIEW_CHANGED: REPLACED,
        REVIEW_ENDED: REPLACED,
        DECLINE_ENDED: DECLINE_ENDED,
        ALREADY_MERGING: "Too late. This change is already going in.",
        STALE_PREVIEW_TAB: REPLACED,
        PREVIEW_NOT_READY: "The preview isn't ready yet.",
        PREVIEW_WAKING: PREVIEW_WAKING,
        CHANGED_PREVIEW: "The preview changed. We need to prepare it again.",
        REQUEST_CONTAINS_PRIVATE_VALUE: "Leave passwords and keys out of the reason.",
        NEEDS_REASON: NEEDS_REASON,
    }.get(result.reason, "Something went wrong. Try again.")


class Changes(http.Controller):
    @http.route("/products/<product>/changes/<int:change>/review", type="http", auth="user", methods=["POST"], csrf=True)
    def ask_client(self, product: str, change: int, **_other: str) -> http.Response:
        if not 0 < change < 10**9:
            return json_response({"error": "Name a change to review."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        result = prepare_client_review(current.env, product, change)
        return json_response(asdict(result), result.status)

    @http.route(
        ["/change-reviews/<int:number>", "/change-reviews/<int:number>/<any(approve, decline):_answer>"],
        type="http",
        auth="user",
        methods=["GET"],
    )
    def review(self, number: int, _answer: str = "") -> http.Response:
        return open_question(2 * number)

    @http.route("/change-reviews/<int:number>/approve", type="http", auth="user", methods=["POST"], csrf=True)
    def approve(self, number: int, head: str = "", build: str = "", **_other: str) -> http.Response:
        result = decide_review(current.env, number, head, build, approve=True)
        return json_response(asdict(result), result.status)

    @http.route("/change-reviews/<int:number>/decline", type="http", auth="user", methods=["POST"], csrf=True)
    def decline(self, number: int, head: str = "", build: str = "", reason: str = "", **_other: str) -> http.Response:
        result = decide_review(current.env, number, head, build, reason.strip(), approve=False)
        return json_response(asdict(result), result.status)

    @http.route("/change-reviews/<int:number>/undo-decline", type="http", auth="user", methods=["POST"], csrf=True)
    def undo(self, number: int, **_other: str) -> http.Response:
        result = undo_answer(current.env, number)
        return json_response(asdict(result), result.status)

    @http.route("/products/<product>/changes/<int:change>/merge", type="http", auth="user", methods=["POST"], csrf=True)
    def merge(self, product: str, change: int, head: str = "", reason: str = "", **_other: str) -> http.Response:
        if not re.fullmatch(r"[0-9a-f]{40}", head) or len(reason.strip()) > REASON_LIMIT or not 0 < change < 10**9:
            return json_response(
                {"error": "Name a change and its exact head. Keep the reason within 2,000 characters."},
                HTTPStatus.UNPROCESSABLE_ENTITY,
            )
        result = ask_worker(current.env, product, change, head, reason.strip())
        return json_response(asdict(result), result.status)
