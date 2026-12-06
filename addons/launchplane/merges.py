import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus

from odoo import api, fields, http, models
from psycopg2 import OperationalError

from launchplane.git_host import (
    Change,
    ChangedTarget,
    Commit,
    GitHostError,
    MergeFixture,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    fixture_host,
    merge_fixture,
    require_outside_train,
)
from launchplane.product import ProductError
from launchplane.workflow import Publisher

from .controllers import current, json_response
from .people import has_group
from .reports import Product
from .requests import LaneRegistration, records
from .store import RequestStore

MERGE_SETTLE_WAIT = timedelta(seconds=30)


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
    _one_in_flight = models.UniqueIndex("(repository) WHERE finished IS NOT TRUE")


@dataclass(frozen=True)
class Result:
    outcome: str
    reason: str
    next_actor: str = ""
    head: str = ""
    title: str = ""
    landed: str = ""
    status: HTTPStatus = HTTPStatus.CONFLICT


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


def fixture_source(env: api.Environment, fixture: MergeFixture, product: str, *, lock: bool) -> Publisher:
    if product != fixture.product:
        raise MergeRefused("Only the bed fixture can be merged here.")
    row = RequestStore.registration(env, product)
    if lock:
        env.cr.execute("SELECT id FROM launchplane_product WHERE id = %s FOR UPDATE", [row.id])  # pyright: ignore[reportUnknownMemberType]
        env.invalidate_all()
    return internal_website(row, fixture)


def internal_website(row: Product, fixture: MergeFixture) -> Publisher:
    production = (
        records(row.env, LaneRegistration).sudo().search_count([("product_id", "=", row.id), ("name", "=", "production")], limit=1)
    )
    if row.public_address or production:
        raise MergeRefused("Products with production cannot use the bed merge fixture.")
    description = RequestStore.description(row)
    source = description.publisher
    if (
        not row.director_standing
        or description.odoo
        or source is None
        or source.repository.casefold() != fixture.repository.casefold()
    ):
        raise MergeRefused("Only the Director's registered website fixture can be merged here.")
    return source


def ready_change(host: MergeHost, source: Publisher, change: Change) -> Commit | Result:
    if change.target != host.target:
        return waiting(str(ChangedTarget()), "Change author")
    if change.state != "open":
        return waiting("The change must be open, ready and sourced from this repository.", "Change author")
    if change.readiness == MergeReadiness.CONFLICT:
        return waiting("The change has conflicts.", "Change author")
    if change.readiness == MergeReadiness.BEHIND or not host.includes_base(change):
        return waiting("The change is behind the default branch.", "Change author")
    host.rules(change.base)
    if change.readiness == MergeReadiness.REQUIREMENTS:
        if host.waiting_for_review(change):
            return waiting("Waiting for required host review.", "Required reviewer")
        return waiting("Required checks have not passed.", "CI or change author")
    if change.readiness == MergeReadiness.CHECKS:
        return waiting("Checks are pending or failing on this head.", "CI or change author")
    if change.readiness != MergeReadiness.READY or not change.candidate:
        return waiting("The git host is still checking mergeability.", "Git host")
    return checked_candidate(host, source, change)


def checked_candidate(host: MergeHost, source: Publisher, change: Change) -> Commit | Result:
    candidate = host.commit(change.candidate)
    if candidate.parents != (change.base, change.head):
        return waiting("Waiting for a test merge of the current base and head.", "Git host")
    if not host.manifest(source, change, candidate):
        return waiting("Waiting for a build manifest for this test merge.", "CI")
    return candidate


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


def settle_unmerged(receipt: MergeReceipt, change: Change) -> None:
    state = json.dumps((change.state, change.target, change.default_branch, change.base, change.head, change.candidate))
    now = datetime.now(UTC).replace(tzinfo=None)
    seen = receipt.unmerged_at
    if not seen or receipt.unmerged_state != state:
        receipt.write({"unmerged_at": now, "unmerged_state": state})
    elif now - seen >= MERGE_SETTLE_WAIT:
        finish(receipt)


def attempt(env: api.Environment, host: MergeHost, source: Publisher, number: int, head: str, reason: str) -> Result:
    receipts = records(env, MergeReceipt).sudo()
    repository = [("repository", "=", str(host.fixture.repository_id))]
    pending = receipts.search([*repository, ("finished", "=", False)], limit=1)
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
    if receipt and not receipt.finished:
        finish(receipt, landed.revision)
    return succeeded(landed, already=already) if not head or head == landed.parents[1] else waiting("Changed head.", "Change author")


def evaluate_attempt(receipts: MergeReceipt, host: MergeHost, source: Publisher, change: Change, head: str, reason: str) -> Result:
    if head and head != change.head:
        return waiting("Changed head. Open the current change before merging.", "Change author")
    checked = ready_change(host, source, change)
    if isinstance(checked, Result):
        return checked
    if not head:
        return Result("ready", "Ready", "Administrator", status=HTTPStatus.OK)
    require_outside_train(host.fixture)
    host.require_fixture_scope()
    if host.target != change.target:
        return waiting(str(ChangedTarget()), "Change author")
    host.rules(change.base)
    receipt = receipts.create(
        {
            "repository": str(host.fixture.repository_id),
            "change": change.number,
            "target": change.target,
            "head": head,
            "base": change.base,
            "tree": checked.tree,
            "reason": reason,
            "actor_id": receipts.env.uid,
            "finished": False,
        }
    )
    receipts.env.cr.commit()  # pyright: ignore[reportUnknownMemberType]
    try:
        host.merge(change)
    except MergeRefused as error:
        finish(receipt)
        return waiting(str(error))
    observed = host.change(change.number)
    if not observed.merged:
        settle_unmerged(receipt, observed)
    return reconcile(host, observed, head, receipt, already=False)


def run(env: api.Environment, product: str, number: int, head: str = "", reason: str = "") -> Result:
    if not admin_session(env):
        return Result("refused", "Only a signed-in administrator can merge a change.", status=HTTPStatus.FORBIDDEN)
    try:
        fixture = merge_fixture()
        fixture_source(env, fixture, product, lock=False)
        require_outside_train(fixture)
        with env.registry.cursor() as guard:
            guard.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"merge/{fixture.repository_id}"])  # pyright: ignore[reportUnknownMemberType]
            if guard.fetchone() != (True,):
                return waiting("Another merge is in progress for this repository.", "Launchplane")
            source = fixture_source(env(cr=guard), fixture, product, lock=True)
            with env.registry.cursor() as journal, fixture_host(fixture) as host:
                return attempt(env(cr=journal), host, source, number, head, reason)
    except MergeRefused as error:
        return waiting(str(error))
    except ProductError as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(str(error))
    except OperationalError:
        return unknown("Could not verify the merge receipt in Launchplane's database.")


def show_change(product: str = "", change: int = 0, result: Result | None = None) -> http.Response:
    return http.request.render("launchplane.merge_change", {"product": product, "change": change, "result": result})  # pyright: ignore[reportUnknownMemberType]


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
