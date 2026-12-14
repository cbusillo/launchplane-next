import json
import logging
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from uuid import uuid4

from odoo import api, fields, http, models
from odoo.exceptions import AccessError
from psycopg2 import OperationalError

from launchplane.git_host import (
    Change,
    ChangedCandidate,
    ChangedTarget,
    CheckedChange,
    Commit,
    GitHostError,
    MergeFixture,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    fixture_host,
    merge_fixture,
)
from launchplane.instance import web_address_of
from launchplane.product import ProductError
from launchplane.proxy import public_lane_url
from launchplane.record import Refused
from launchplane.workflow import Publisher

from . import inventory
from .controllers import current, json_response
from .event_intake import admit_event
from .people import has_group, is_director_client
from .preview_idle import CLIENT_CHANGE, preview_link
from .reports import PRELAUNCH, Product
from .requests import LaneRegistration, records
from .store import EventUnchanged, PreviewPaused, RequestStore

_logger = logging.getLogger(__name__)
MERGE_SETTLE_WAIT = timedelta(seconds=30)
CLIENT_REVIEW_WINDOW = timedelta(minutes=20)
CLEAR_MERGE_ATTEMPT: dict[str, object] = {"merge_attempt": False, "unmerged_at": False, "unmerged_state": False}
OPEN_PREVIEW = "Open the preview from Home before asking the Client to review."


class MergeReceipt(models.Model):
    _name = "launchplane.merge.receipt"
    _description = "Merge receipt"

    repository = fields.Char(required=True)
    change = fields.Integer(required=True)
    target = fields.Char(required=True)
    head = fields.Char(required=True)
    base = fields.Char(required=True)
    tree = fields.Char(required=True)
    reason = fields.Text(required=True)
    actor_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    finished = fields.Boolean(required=True)
    landed = fields.Char()
    unmerged_at = fields.Datetime()
    unmerged_state = fields.Char()
    product_id = fields.Many2one("launchplane.product", ondelete="restrict")
    client_id = fields.Many2one("res.partner", ondelete="restrict")
    candidate = fields.Char()
    preview_build = fields.Char()
    review_until = fields.Datetime()
    review_ended = fields.Datetime()
    approval_requested_by_id = fields.Many2one("res.users", ondelete="restrict")
    declined_by_id = fields.Many2one("res.users", ondelete="restrict")
    merge_attempt = fields.Char()
    _one_in_flight = models.UniqueIndex(
        "(repository) WHERE finished IS NOT TRUE AND (review_until IS NULL OR merge_attempt IS NOT NULL)"
    )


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


def waiting(reason: str, actor: str = "Administrator") -> Result:
    return Result("waiting", reason, actor)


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


def admin_session(env: api.Environment) -> bool:
    return bool(
        http.request
        and not env.su
        and current.session.uid == env.uid
        and "Authorization" not in current.httprequest.headers
        and env.is_system()
        and not has_group(env, "launchplane.group_client")
    )


def fixture_source(env: api.Environment, fixture: MergeFixture, product: str, *, internal: bool) -> tuple[Product, Publisher]:
    if product != fixture.product:
        raise MergeRefused("Only the bed fixture can be merged here.")
    row = RequestStore.registration(env, product)
    description = RequestStore.description(row)
    source = description.publishing_source
    if source is None or source.repository.casefold() != fixture.repository.casefold():
        raise MergeRefused("This bed workflow needs the registered fixture's publisher.")
    if row.production_use == PRELAUNCH:
        if not internal:
            raise MergeRefused("Prelaunch uses standing acceptance. Merge the checked change without a Client review.")
        return row, source
    if is_director_client(row["client_id"]) != internal or (internal and description.odoo):
        raise MergeRefused("This bed workflow needs the registered fixture and its recorded Client.")
    if internal and (
        row.public_address
        or records(row.env, LaneRegistration)
        .sudo()
        .search_count([("product_id", "=", row.id), ("name", "=", "production")], limit=1)
    ):
        raise MergeRefused("Direct merges on the bed require a preview-only product.")
    return row, source


def held_review(env: api.Environment, fixture: MergeFixture) -> MergeReceipt:
    now = datetime.now(UTC).replace(tzinfo=None)
    return (
        records(env, MergeReceipt)
        .sudo()
        .search(
            [
                ("repository", "=", str(fixture.repository_id)),
                CLIENT_CHANGE,
                ("review_until", ">", now),
                ("approval_requested_by_id", "=", False),
                ("review_ended", "=", False),
                ("finished", "=", False),
            ],
            limit=1,
        )
    )


def in_flight(receipts: MergeReceipt, fixture: MergeFixture) -> MergeReceipt:
    return receipts.search(
        [
            ("repository", "=", str(fixture.repository_id)),
            ("finished", "=", False),
            "|",
            "|",
            ("review_until", "=", False),
            ("merge_attempt", "!=", False),
            "&",
            "&",
            ("approval_requested_by_id", "!=", False),
            ("review_ended", "=", False),
            ("review_until", ">", datetime.now(UTC).replace(tzinfo=None)),
        ],
        limit=1,
    )


def waiting_for_approved_merge(receipt: MergeReceipt) -> Result | None:
    if receipt and receipt.review_until and not receipt.merge_attempt:
        return waiting(f"Retry the approval of Change {receipt.change} when the preview and git host answer.", "Client")
    return None


def lock_repository(env: api.Environment, repository: int | str) -> bool:
    env.cr.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"merge/{repository}"])  # pyright: ignore[reportUnknownMemberType]
    return env.cr.fetchone() == (True,)


def waiting_on_review(review: MergeReceipt) -> Result:
    return Result(
        "client_review",
        f"Change {review.change} is waiting for the Client to review its preview.",
        "Client",
        review=review.ids[0],
    )


def ended_reviews(env: api.Environment, fixture: MergeFixture) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    expired = (
        records(env, MergeReceipt)
        .sudo()
        .search(
            [
                ("repository", "=", str(fixture.repository_id)),
                ("review_until", "<=", now),
                ("approval_requested_by_id", "=", False),
                ("review_ended", "=", False),
                ("finished", "=", False),
            ]
        )
    )
    for review in expired:
        review.write({"finished": True, "review_ended": review.review_until})


def preview_build(env: api.Environment, product: Product, number: int) -> str:
    snapshot = inventory.read_snapshot(env)
    lane = str(product.name), f"preview-{number}"
    return snapshot.serving_builds.get(lane, "") if snapshot.lanes.get(lane) == product.id else ""


def record_client_review(
    env: api.Environment, fixture: MergeFixture, product: Product, source: Publisher, change: Change, checked: CheckedChange
) -> Result:
    if not lock_repository(env, fixture.repository_id):
        return waiting("Another change is being prepared for this repository.", "Launchplane")
    if review := held_review(env, fixture):
        return waiting_on_review(review)
    receipts = records(env, MergeReceipt).sudo()
    if in_flight(receipts, fixture):
        return waiting("Another merge is in progress for this repository.", "Launchplane")
    row, current_source = fixture_source(env, fixture, str(product.name), internal=False)
    if (row.id, row["client_id"].id, current_source) != (product.id, product["client_id"].id, source):
        return waiting("The product or its Client changed. Prepare the preview again.", "Administrator")
    from .preview_idle import is_idle_pause, latest_preview_move, pending_idle_pause

    lane = f"preview-{change.number}"
    if pending_idle_pause(env, row.ids[0], lane) or is_idle_pause(latest_preview_move(env, row.ids[0], lane)):
        return waiting(OPEN_PREVIEW, "Administrator")
    ended_reviews(env, fixture)
    review = receipts.create(
        {
            "repository": str(fixture.repository_id),
            "product_id": row.id,
            "client_id": row["client_id"].id,
            "change": change.number,
            "target": change.target,
            "head": change.head,
            "base": change.base,
            "tree": checked.commit.tree,
            "candidate": checked.commit.revision,
            "preview_build": checked.publication.build,
            "reason": "Review the tested preview before merging.",
            "actor_id": env.uid,
            "review_until": datetime.now(UTC).replace(tzinfo=None) + CLIENT_REVIEW_WINDOW,
            "finished": False,
        }
    )
    return waiting_on_review(review)


def prepare_client_review(env: api.Environment, product: str, number: int) -> Result:
    if not admin_session(env):
        return Result("refused", "Only a signed-in administrator can ask for final preview review.", status=HTTPStatus.FORBIDDEN)
    try:
        fixture = merge_fixture()
        row, source = fixture_source(env, fixture, product, internal=False)
        if review := held_review(env, fixture):
            return waiting_on_review(review)
        with env.registry.cursor() as journal, fixture_host(fixture, check_scope=False) as host:
            if pending := settle_prior_review_merge(env(cr=journal), host):
                return pending
            change = host.change(number)
            host.target = change.default_branch
            checked = ready_change(host, source, change, preview=True)
        if isinstance(checked, Result):
            return checked
        publication = checked.publication
        if preview_build(env, row, number) != publication.build:
            admit_event(env.registry, product, row.ids[0], source, f"preview-{number}", publication)
            return waiting("Waiting for the preview to serve the tested candidate.", "Preview worker")
        from .preview_idle import preview_journal

        with preview_journal(env, product, f"preview-{number}") as journal:
            return record_client_review(journal, fixture, row, source, change, checked)
    except PreviewPaused:
        return waiting(OPEN_PREVIEW, "Administrator")
    except EventUnchanged:
        return waiting("Waiting for the preview to serve the tested candidate.", "Preview worker")
    except (MergeRefused, ProductError, Refused) as error:
        return waiting(str(error))
    except (GitHostError, inventory.InventoryUnavailable, OperationalError) as error:
        return unknown(str(error))


def client_review(env: api.Environment, number: int | None = None) -> MergeReceipt:
    receipts = records(env, MergeReceipt).sudo()
    if env.su or current.session.uid != env.uid or "Authorization" in current.httprequest.headers:
        return receipts.browse()
    if not env.user["active"] or not has_group(env, "launchplane.group_client") or has_group(env, "launchplane.group_agent"):
        return receipts.browse()
    partner = env.user["partner_id"].id
    scope = fields.Domain(
        [
            ("review_until", "!=", False),
            ("client_id", "=", partner),
            ("product_id.client_id", "=", partner),
            CLIENT_CHANGE,
        ]
    )
    if number is not None:
        scope &= fields.Domain("id", "=", number)
    return receipts.search(scope, order="id desc")


def authorize_review(env: api.Environment, fixture: MergeFixture, review: MergeReceipt, candidate: str, build: str) -> Result | None:
    if (candidate, build) != (review.candidate, review.preview_build):
        return waiting("The preview in this tab changed. Open the current review.", "Client")
    if not lock_repository(env, fixture.repository_id):
        return waiting("Another change is being handled for this repository.", "Launchplane")
    review.invalidate_recordset()
    if review.finished:
        if review.landed:
            return Result("already_merged", "Already merged", head=str(review.head), landed=review.landed, status=HTTPStatus.OK)
        return waiting("This review ended. Prepare the current preview again.", "Administrator")
    if not review["approval_requested_by_id"]:
        if held_review(env, fixture) != review:
            return waiting("The review time ended. Prepare the current preview again.", "Administrator")
        review.write({"approval_requested_by_id": env.uid})
    env.cr.commit()  # pyright: ignore[reportUnknownMemberType]
    return None


def update_change_base(host: MergeHost, change: Change, *, preview: bool) -> Result:
    if not preview:
        return waiting("The change is behind the default branch.", "Change author")
    host.require_fixture_scope()
    host.update_branch(change)
    return waiting("The change is being updated with the default branch. The new candidate must pass its checks.", "CI")


def ready_change(host: MergeHost, source: Publisher, change: Change, *, preview: bool = False) -> CheckedChange | Result:
    if change.target != host.target:
        return waiting(str(ChangedTarget()), "Change author")
    if change.state != "open":
        return waiting("The change must be open, ready and sourced from this repository.", "Change author")
    if change.readiness == MergeReadiness.CONFLICT:
        return waiting("The change has conflicts.", "Change author")
    if change.readiness == MergeReadiness.BEHIND or not host.includes_base(change):
        return update_change_base(host, change, preview=preview)
    if not preview:
        host.rules(change.base)
    if change.readiness == MergeReadiness.REQUIREMENTS:
        if host.waiting_for_review(change):
            return waiting("Waiting for required host review.", "Required reviewer")
        return waiting("Required checks have not passed.", "CI or change author")
    if change.readiness == MergeReadiness.CHECKS:
        return waiting("Checks are pending or failing on this head.", "CI or change author")
    if change.readiness != MergeReadiness.READY or not change.candidate:
        return waiting("The git host is still checking mergeability.", "Git host")
    return candidate_publication(host, source, change, preview=preview)


def candidate_publication(host: MergeHost, source: Publisher, change: Change, *, preview: bool) -> CheckedChange | Result:
    candidate = host.commit(change.candidate)
    if candidate.parents != (change.base, change.head):
        return waiting("Waiting for a test merge of the current base and head.", "Git host")
    checked = host.candidate_publication(source, change, candidate, preview=preview)
    return checked or waiting("Waiting for a build manifest for this test merge.", "CI")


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


def run_internal_merge(env: api.Environment, host: MergeHost, source: Publisher, number: int, head: str, reason: str) -> Result:
    receipts = records(env, MergeReceipt).sudo()
    repository = [("repository", "=", str(host.fixture.repository_id))]
    pending = in_flight(receipts, host.fixture)
    if waiting_for_client := waiting_for_approved_merge(pending):
        return waiting_for_client
    change = host.change(pending.change if pending else number)
    if pending:
        if not change.merged:
            if pending.review_until:
                settle_review_attempt(pending, host.fixture, change)
                return unknown(f"Launchplane is checking the merge outcome for Change {pending.change}.")
            settle_unmerged(pending, change)
        elif pending.change != number:
            reconcile(host, change, "", pending)
        if not pending.finished and (not change.merged or pending.change != number):
            return unknown(f"Merge outcome unknown for Change {pending.change}. Read the change again.")
        if pending.change != number:
            change = host.change(number)
            pending = receipts.browse()
    if change.merged:
        if not pending and change.candidate:
            pending = receipts.search([*repository, ("change", "=", number), ("landed", "=", change.candidate)], limit=1)
        result = reconcile(host, change, head, pending)
    else:
        result = evaluate_attempt(receipts, host, source, change, head, reason)
    return replace(result, head=result.head or change.head, title=change.title)


def reconcile(host: MergeHost, change: Change, head: str, receipt: MergeReceipt, *, already: bool = True) -> Result:
    expected = str(receipt.head) if receipt else head
    landed = landed_change(host, change, expected, receipt)
    if isinstance(landed, Result):
        if receipt and not receipt.finished and landed.status == HTTPStatus.CONFLICT:
            finish(receipt, landed.landed)
        return landed
    result = succeeded(landed, already=already)
    if receipt and not receipt.finished:
        attempted = not receipt.review_until or bool(receipt.merge_attempt)
        finish(receipt, landed.revision)
        if attempted:
            try:
                host.delete_branch(change, landed.parents[1])
            except GitHostError:
                _logger.warning(
                    "Check the source branch for merged change %s in %s. Cleanup was not confirmed.",
                    change.number,
                    host.fixture.repository,
                )
                result = replace(
                    result,
                    reason="Merged. Check the source branch because cleanup could not be confirmed.",
                    next_actor="Administrator",
                )
    return result if not head or head == landed.parents[1] else waiting("Changed head.", "Change author")


def reserve_internal_merge(env: api.Environment, fixture: MergeFixture, change: Change, tree: str, reason: str) -> int | Result:
    with env.registry.cursor() as guard:
        if not lock_repository(env(cr=guard), fixture.repository_id):
            return waiting("Another merge is in progress for this repository.", "Launchplane")
        with env.registry.cursor() as cursor:
            journal = env(cr=cursor)
            if review := held_review(journal, fixture):
                return waiting_on_review(review)
            receipts = records(journal, MergeReceipt).sudo()
            if in_flight(receipts, fixture):
                return waiting("Another merge is in progress for this repository.", "Launchplane")
            product, _ = fixture_source(journal, fixture, fixture.product, internal=True)
            if not product.try_lock_for_update(allow_referencing=True):
                return waiting("The product is changing. Check the change again.")
            receipt = receipts.create(
                {
                    "repository": str(fixture.repository_id),
                    "change": change.number,
                    "target": change.target,
                    "head": change.head,
                    "base": change.base,
                    "tree": tree,
                    "reason": reason,
                    "actor_id": env.uid,
                    "finished": False,
                }
            )
            return receipt.ids[0]


def evaluate_attempt(receipts: MergeReceipt, host: MergeHost, source: Publisher, change: Change, head: str, reason: str) -> Result:
    if head and head != change.head:
        return waiting("Changed head. Open the current change before merging.", "Change author")
    checked = ready_change(host, source, change)
    if isinstance(checked, Result):
        return checked
    if not head:
        return Result("ready", "Ready", "Administrator", status=HTTPStatus.OK)
    env = receipts.env
    reserved = reserve_internal_merge(env, host.fixture, change, checked.commit.tree, reason)
    if isinstance(reserved, Result):
        return reserved
    try:
        host.merge(change)
    except MergeRefused as error:
        with env.registry.cursor() as cursor:
            finish(records(env(cr=cursor), MergeReceipt).sudo().browse(reserved))
        return waiting(str(error))
    observed = host.change(change.number)
    with env.registry.cursor() as cursor:
        receipt = records(env(cr=cursor), MergeReceipt).sudo().browse(reserved)
        if not observed.merged:
            settle_unmerged(receipt, observed)
        return reconcile(host, observed, head, receipt, already=False)


def run(env: api.Environment, product: str, number: int, head: str = "", reason: str = "") -> Result:
    if not admin_session(env):
        return Result("refused", "Only a signed-in administrator can merge a change.", status=HTTPStatus.FORBIDDEN)
    try:
        fixture = merge_fixture()
        _, source = fixture_source(env, fixture, product, internal=True)
        if review := held_review(env, fixture):
            return waiting_on_review(review)
        with env.registry.cursor() as journal, fixture_host(fixture) as host:
            return run_internal_merge(env(cr=journal), host, source, number, head, reason)
    except MergeRefused as error:
        return waiting(str(error))
    except ProductError as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(str(error))
    except OperationalError:
        return unknown("Could not verify the merge receipt in Launchplane's database.")


def approved_change(review: MergeReceipt) -> Change:
    return Change(
        int(review.change),
        "",
        str(review.target),
        str(review.base),
        str(review.head),
        "open",
        MergeReadiness.READY,
        str(review.candidate),
        False,
        str(review.target),
    )


def write_review_attempt(review: MergeReceipt, fixture: MergeFixture, expected: str, values: dict[str, object]) -> bool:
    with review.env.registry.cursor() as cursor:
        env = review.env(cr=cursor)
        if not lock_repository(env, fixture.repository_id):
            return False
        receipt = records(env, MergeReceipt).sudo().browse(review.ids[0])
        if receipt.finished or (receipt.merge_attempt or "") != expected:
            return False
        if values.get("merge_attempt"):
            pending = in_flight(receipt, fixture)
            if held_review(env, fixture) or (pending and pending != receipt):
                return False
        if not receipt.review_ended and (values.get("merge_attempt") or values.get("finished")):
            values = {**values, "review_ended": datetime.now(UTC).replace(tzinfo=None)}
        receipt.write(values)
        return True


def settle_review_attempt(review: MergeReceipt, fixture: MergeFixture, change: Change) -> bool:
    attempt = str(review.merge_attempt)
    state = unmerged_state(change)
    now = datetime.now(UTC).replace(tzinfo=None)
    since = review.unmerged_at
    if not since or review.unmerged_state != state:
        write_review_attempt(review, fixture, attempt, {"unmerged_at": now, "unmerged_state": state})
        return False
    return now - since >= MERGE_SETTLE_WAIT and write_review_attempt(review, fixture, attempt, CLEAR_MERGE_ATTEMPT)


def settle_prior_review_merge(env: api.Environment, host: MergeHost) -> Result | None:
    receipt = in_flight(records(env, MergeReceipt).sudo(), host.fixture)
    if not receipt:
        return None
    if waiting_for_client := waiting_for_approved_merge(receipt):
        return waiting_for_client
    observed = host.change(receipt.change)
    if observed.merged:
        result = reconcile(host, observed, str(receipt.head), receipt)
        return None if receipt.finished else result
    if not receipt.review_until:
        settle_unmerged(receipt, observed)
        if receipt.finished:
            return None
    elif settle_review_attempt(receipt, host.fixture, observed):
        return None
    return unknown(f"Launchplane is checking the merge outcome for Change {receipt.change}. Try preparing the next review again.")


def end_stale_review(review: MergeReceipt, fixture: MergeFixture, reason: str, *, attempt: str = "") -> Result:
    if not write_review_attempt(review, fixture, attempt, {"finished": True}):
        return unknown(f"Launchplane is checking the merge outcome for Change {review.change}.")
    return waiting(reason, "Administrator")


def send_approved_merge(env: api.Environment, fixture: MergeFixture, product: Product, review: MergeReceipt) -> Result:
    change = approved_change(review)
    with fixture_host(fixture) as host:
        observed = host.change(change.number)
        if observed.merged:
            return reconcile(host, observed, change.head, review)
        if review.merge_attempt and not settle_review_attempt(review, fixture, observed):
            return unknown(f"Merge outcome unknown for Change {change.number}. Read the change again.")
        env.cr.rollback()
        review.invalidate_recordset()
        serving = preview_build(env, product, change.number)
        if not serving:
            return waiting("The serving preview could not be confirmed. Retry this approval when it answers.", "Launchplane")
        if serving != review.preview_build:
            return end_stale_review(review, fixture, "This preview serves a different build. Prepare it for a new review.")
        try:
            host.check_change(change, observed)
            host.rules(change.base)
        except ChangedCandidate as error:
            return end_stale_review(review, fixture, str(error))
        except MergeRefused as error:
            return waiting(str(error), "Git host")
        return submit_approved_merge(host, change, review)


def submit_approved_merge(host: MergeHost, change: Change, review: MergeReceipt) -> Result:
    attempt = uuid4().hex
    if not write_review_attempt(review, host.fixture, "", CLEAR_MERGE_ATTEMPT | {"merge_attempt": attempt}):
        return waiting("Another change is currently ahead of this approved merge.", "Launchplane")
    review.env.cr.rollback()
    review.invalidate_recordset()
    try:
        host.submit_merge(change)
    except ChangedCandidate as error:
        return end_stale_review(review, host.fixture, str(error), attempt=attempt)
    except MergeRefused as error:
        observed = host.change(change.number)
        if observed.merged:
            return reconcile(host, observed, change.head, review)
        if not write_review_attempt(review, host.fixture, attempt, CLEAR_MERGE_ATTEMPT | {"review_ended": False}):
            return unknown(f"Launchplane is checking the merge outcome for Change {change.number}.")
        return waiting(str(error), "Git host")
    observed = host.change(change.number)
    if not observed.merged:
        settle_review_attempt(review, host.fixture, observed)
    return reconcile(host, observed, change.head, review, already=False)


def approve_client_review(env: api.Environment, number: int, candidate: str, build: str) -> Result:
    try:
        with env.registry.cursor() as cursor:
            journal = env(cr=cursor)
            review = client_review(journal, number)
            if not review:
                return Result("refused", "Review unavailable.", status=HTTPStatus.NOT_FOUND)
            fixture = merge_fixture()
            product, _ = fixture_source(journal(su=True), fixture, str(review["product_id"].name), internal=False)
            if review.repository != str(fixture.repository_id):
                return waiting("The repository changed. Prepare the preview again.", "Administrator")
            if refused := authorize_review(journal, fixture, review, candidate, build):
                return refused
            return send_approved_merge(journal, fixture, product, review)
    except (MergeRefused, ProductError, Refused) as error:
        return waiting(str(error), "Administrator")
    except AccessError:
        return waiting("The serving preview could not be read for this Client.", "Administrator")
    except (GitHostError, inventory.InventoryUnavailable, OperationalError) as error:
        return unknown(str(error))


def decline_client_review(env: api.Environment, number: int) -> Result:
    with env.registry.cursor() as cursor:
        journal = env(cr=cursor)
        review = client_review(journal, number)
        if not review:
            return Result("refused", "Review unavailable.", status=HTTPStatus.NOT_FOUND)
        if not lock_repository(journal, str(review.repository)):
            return waiting("Another change is being handled for this repository.", "Launchplane")
        review.invalidate_recordset()
        now = datetime.now(UTC).replace(tzinfo=None)
        if not review.review_until or review.review_until <= now or review["approval_requested_by_id"] or review.finished:
            return waiting("The review ended. Prepare the preview again.", "Administrator")
        review.write({"declined_by_id": env.uid, "review_ended": now, "finished": True})
        return Result("declined", "The Client declined this preview.", "Change author", status=HTTPStatus.OK)


def show_change(product: str = "", change: int = 0, result: Result | None = None) -> http.Response:
    return http.request.render("launchplane.merge_change", {"product": product, "change": change, "result": result})  # pyright: ignore[reportUnknownMemberType]


def show_review(review: MergeReceipt, result: Result | None = None) -> http.Response:
    now = datetime.now(UTC).replace(tzinfo=None)
    created, expires = review["create_date"], review.review_until
    if not isinstance(created, datetime) or not isinstance(expires, datetime):
        return json_response({"error": "This preview review has no time window."}, HTTPStatus.CONFLICT)
    active = expires > now and not review["approval_requested_by_id"] and not review.finished
    ended = min(review.review_ended or now, expires)
    seconds = round(max(0.0, (ended - created).total_seconds()))
    can_retry = bool(review["approval_requested_by_id"] and not review.finished)
    product = str(review["product_id"].name)
    link = (
        preview_link(product, review.change) if can_retry else public_lane_url(web_address_of(product, f"preview-{review.change}"))
    )
    return http.request.render(  # pyright: ignore[reportUnknownMemberType]
        "launchplane.client_change_review",
        {
            "review": review,
            "active": active,
            "link": link,
            "held_seconds": seconds,
            "result": result,
            "can_retry": can_retry,
        },
    )


class Changes(http.Controller):
    @http.route("/products/changes", type="http", auth="user", methods=["GET"])
    def open_change(self, product: str = "", number: str = "", **_other: str) -> http.Response:
        if not admin_session(current.env):
            return json_response({"error": "Only a signed-in administrator can open this screen."}, HTTPStatus.FORBIDDEN)
        if re.fullmatch(r"[a-z][a-z0-9-]{0,62}", product) and re.fullmatch(r"[1-9][0-9]{0,8}", number):
            return self.detail(product, int(number))
        return show_change(product)

    @http.route("/products/<product>/changes/<int:change>", type="http", auth="user", methods=["GET"])
    def detail(self, product: str, change: int) -> http.Response:
        result = run(current.env, product, change)
        if result.status == HTTPStatus.FORBIDDEN:
            return json_response(asdict(result), result.status)
        return show_change(product, change, result)

    @http.route("/products/<product>/changes/<int:change>/review", type="http", auth="user", methods=["POST"], csrf=True)
    def ask_client(self, product: str, change: int, screen: str = "", **_other: str) -> http.Response:
        if not 0 < change < 10**9:
            return json_response({"error": "Name a change to review."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        result = prepare_client_review(current.env, product, change)
        if screen and result.status != HTTPStatus.FORBIDDEN:
            return show_change(product, change, result)
        return json_response(asdict(result), result.status)

    @http.route("/change-reviews/<int:number>", type="http", auth="user", methods=["GET"])
    def review(self, number: int) -> http.Response:
        review = client_review(current.env, number)
        if not review:
            return json_response({"error": "Review unavailable."}, HTTPStatus.NOT_FOUND)
        return show_review(review)

    @http.route("/change-reviews", type="http", auth="user", methods=["GET"])
    def reviews(self) -> http.Response:
        now = datetime.now(UTC).replace(tzinfo=None)
        pending = client_review(current.env).filtered_domain(
            [("finished", "=", False), "|", ("review_until", ">", now), ("approval_requested_by_id", "!=", False)]
        )
        return http.request.render("launchplane.client_change_reviews", {"reviews": pending})  # pyright: ignore[reportUnknownMemberType]

    @http.route("/change-reviews/<int:number>/approve", type="http", auth="user", methods=["POST"], csrf=True)
    def approve(self, number: int, candidate: str = "", build: str = "", screen: str = "", **_other: str) -> http.Response:
        result = approve_client_review(current.env, number, candidate, build)
        if screen and (review := client_review(current.env, number)):
            return show_review(review, result)
        return json_response(asdict(result), result.status)

    @http.route("/change-reviews/<int:number>/decline", type="http", auth="user", methods=["POST"], csrf=True)
    def decline(self, number: int, **_other: str) -> http.Response:
        result = decline_client_review(current.env, number)
        if review := client_review(current.env, number):
            return show_review(review, result)
        return json_response(asdict(result), result.status)

    @http.route("/products/<product>/changes/<int:change>/merge", type="http", auth="user", methods=["POST"], csrf=True)
    def merge(self, product: str, change: int, head: str = "", reason: str = "", screen: str = "", **_other: str) -> http.Response:
        if not re.fullmatch(r"[0-9a-f]{40}", head) or not 0 < len(reason.strip()) <= 2000 or not 0 < change < 10**9:
            return json_response(
                {"error": "Name a change, its exact head and the reason it is internal."}, HTTPStatus.UNPROCESSABLE_ENTITY
            )
        result = run(current.env, product, change, head, reason.strip())
        if screen and result.status != HTTPStatus.FORBIDDEN:
            return show_change(product, change, result)
        return json_response(asdict(result), result.status)
