import time
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from pydantic import TypeAdapter

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import (
    Change,
    ChangedTarget,
    GitHostError,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    OpenChange,
    merge_host,
    review_host,
)
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.secret_boundary import JsonValue

from .client_asks import NEW_CLIENT, ClientAsk, ended_start, find_ask, is_answered, keep_ask
from .hosts import lane_host
from .merges import (
    ASK_REFUSED,
    BEHIND,
    BUILD_WAIT,
    CHECKS_PENDING,
    CHECKS_WAIT,
    CONFLICTS,
    HOST_CHECKING,
    MERGEABILITY_RECHECK_DELAY,
    NEEDS_SERVER,
    NEWER_HEAD,
    NEWER_VERSION,
    NO_KEY,
    NO_SERVER,
    NOT_OPEN,
    NOTHING_TO_TEST,
    PREVIEW_CANCELLED,
    PRODUCT_CHANGED,
    QUESTION_CHANGED,
    REASON_LIMIT,
    REVIEW_WAIT,
    MergeReceipt,
    Result,
    Said,
    admin_session,
    ask_worker,
    change_source,
    check_approval,
    check_readiness,
    client_note,
    client_says,
    current_review,
    is_current_decline,
    manages_changes,
    matches_review,
    merges_without_client,
    note_title,
    prepare_client_review,
    says_nothing_to_test,
    unread_checks,
    waiting,
    was_ever_asked,
)
from .operations import OperationsUnavailable, Reply, call_operation
from .people import AUTOMATIC
from .pressed_merges import PressedMerge, find_press
from .preview_idle import latest_preview_move, preview_link
from .recovery import open_form
from .reports import Product
from .requests import records
from .store import RequestStore

LANDED = ("merged", "already_merged")
NEXT = {
    "Administrator": "You",
    "Change author": "An agent",
    "CI or change author": "An agent",
    "CI": "GitHub",
    "Git host": "GitHub",
    "Preview worker": "Launchplane",
    "Change author or administrator": "An agent",
}
STATES = [
    ("in_progress", "In progress"),
    ("stuck", "Stuck"),
    ("ready_to_show", "Ready to show"),
    ("preparing", "Preparing"),
    ("with_client", "With Client"),
    ("approved", "Approved"),
    ("declined", "Declined"),
    ("ready_to_merge", "Ready to merge"),
]
DRAFT = "Still a draft."
REASONS = {
    DRAFT: "It isn't finished.",
    CHECKS_WAIT: "The checks haven't all passed.",
    CHECKS_PENDING: "The checks haven't all passed.",
    HOST_CHECKING: "GitHub is still checking it.",
    REVIEW_WAIT: "It needs a review on GitHub.",
    CONFLICTS: "It clashes with another change.",
    BEHIND: "It has to be updated first.",
    BUILD_WAIT: "It has no verified build yet.",
    NEWER_HEAD: "It changed, so press Merge again.",
    NEEDS_SERVER: "Choose a server for the preview.",
}
# An ask that stopped for one of these goes on with another press.
ASK_AGAIN = (NEEDS_SERVER, PREVIEW_CANCELLED, NEWER_VERSION, NEW_CLIENT, PRODUCT_CHANGED, QUESTION_CHANGED, ASK_REFUSED.reason)
# The list reads these afresh, so what the worker kept about one says nothing more.
READ_AGAIN = (
    CHECKS_WAIT,
    CHECKS_PENDING,
    CONFLICTS,
    BEHIND,
    REVIEW_WAIT,
    HOST_CHECKING,
    NOT_OPEN,
    NO_KEY,
    str(ChangedTarget()),
)
UNREAD = "Couldn't read the changes. Trying again."


@dataclass(frozen=True)
class ListedChange:
    number: int
    title: str
    head: str
    wait: str = ""
    next_actor: str = ""
    unasked: bool = False
    same_content: bool = False


@dataclass(frozen=True)
class Listing:
    changes: tuple[ListedChange, ...] = ()
    problem: str = ""


LISTING = TypeAdapter(Listing)


def is_approved(product: Product, review: MergeReceipt) -> bool:
    return check_approval(product, review) is None


def read_wait(host: MergeHost, change: Change, *, merging: bool, no_merge: MergeRefused | None) -> Result | None:
    if change.state == "draft":
        return waiting(DRAFT, "Change author")
    if merging and no_merge:
        return waiting(str(no_merge))
    wait = check_readiness(host, change, preview=not merging)
    if wait or merging or change.readiness == MergeReadiness.READY:
        return wait
    if no_merge:
        return unread_checks(no_merge)
    return None if host.checks_passed(change) else waiting(CHECKS_WAIT, "CI or change author")


# GitHub works out whether a change can merge only after someone asks, so the first answer is often "unknown".
def read_changes(host: MergeHost, numbers: list[int]) -> list[Change]:
    changes = [host.change(number) for number in numbers]
    if any(change.readiness == MergeReadiness.UNKNOWN for change in changes):
        time.sleep(MERGEABILITY_RECHECK_DELAY)
    return [host.change(change.number) if change.readiness == MergeReadiness.UNKNOWN else change for change in changes]


def list_change(opened: OpenChange, wait: Result | None) -> ListedChange:
    title = note_title(client_note(opened.body))
    if not title or title.casefold().startswith(NOTHING_TO_TEST):
        title = opened.title
    listed = ListedChange(opened.number, title, opened.head)
    return replace(listed, wait=wait.reason, next_actor=wait.next_actor) if wait else listed


# An answer covers every version with the same content, such as one that only took in the default branch.
def is_covered(host: MergeHost, review: MergeReceipt, change: Change) -> bool:
    if change.state != "open" or client_says(review) not in (Said.APPROVED, Said.DECLINED):
        return False
    return review.head == change.head or matches_review(host, review, change, host.merge_base(change))


def list_changes(product: Product, host: MergeHost, no_merge: MergeRefused | None = None) -> Listing:
    opened = host.open_changes()
    internal = merges_without_client(product)
    try:
        change_source(product.env, str(product.name), internal=internal)
    except MergeRefused as error:
        # Agents land Launchplane's own changes on GitHub, so nothing there waits for a person here.
        refusal = waiting(str(error), "Change author" if product.name == CONTROL_PRODUCT else "Administrator")
        return Listing(tuple(list_change(each, refusal) for each in opened))
    listed: list[ListedChange] = []
    for each, change in zip(opened, read_changes(host, [each.number for each in opened]), strict=True):
        review = current_review(product.env, product, each.number)
        unasked = (
            not internal
            and says_nothing_to_test(change)
            and not was_ever_asked(product.env, host.identity.repository_id, each.number)
        )
        covered = is_covered(host, review, change)
        merging = internal or unasked or (covered and is_approved(product, review))
        shown = list_change(each, read_wait(host, change, merging=merging, no_merge=no_merge))
        listed.append(replace(shown, unasked=unasked, same_content=covered))
    return Listing(tuple(listed))


def list_from_host(product: Product) -> Listing:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return Listing(problem="This site has no build workflow.")
    try:
        with merge_host(source.repository, "inspect") as host:
            return list_changes(product, host)
    except MergeRefused as error:
        with review_host(source.repository) as host:
            return list_changes(product, host, error)


def read_open_changes(env: api.Environment, arguments: dict[str, JsonValue]) -> Reply:
    name = arguments["product"]
    if not isinstance(name, str):
        raise ValueError("The operation needs a product.")
    if not manages_changes(env):
        return Reply(status=HTTPStatus.FORBIDDEN, body={"error": "Only a signed-in administrator can read changes."})
    try:
        listing = list_from_host(RequestStore.registration(env, name))
    except (GitHostError, ProductError) as error:
        listing = Listing(problem=str(error))
    return Reply(status=HTTPStatus.OK, body=LISTING.dump_python(listing, mode="json"))


# Only what waits for the person reading is Stuck, whatever the reason.
def waiting_state(who: str) -> str:
    return {"You": "stuck", "Launchplane": "preparing"}.get(who, "in_progress")


def explain(result: Result) -> str:
    words = REASONS.get(result.reason, result.reason)
    who = NEXT.get(result.next_actor, result.next_actor)
    return words if who in ("", "You") or result.reason == NEWER_HEAD else f"{words} Next: {who}."


# Whether an ask that stopped tells less than what the Client was asked or said.
def is_over(ask: ClientAsk, review: MergeReceipt) -> bool:
    asked = review.head == ask.head and not review.finished
    return bool(ask.stopped) and (ask.reason in READ_AGAIN or (asked and ask.reason in ASK_AGAIN))


def notify(message: str) -> dict[str, Any]:
    done = {"type": "success", "message": message, "next": {"type": "ir.actions.act_window_close"}}
    return {"type": "ir.actions.client", "tag": "display_notification", "params": done}


# One that stopped only tells more than a fresh look when GitHub refused that same version.
def shows_press(press: PressedMerge, head: str) -> bool:
    return not press.ended or (press.ended == "refused" and press.head == head)


class SiteChange(models.TransientModel):
    _name = "launchplane.change"
    _description = "Open change of a site"
    _rec_name = "title"
    _order = "number desc"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    number = fields.Integer(required=True, readonly=True)
    title = fields.Char(readonly=True)
    head = fields.Char(readonly=True)
    wait = fields.Char(readonly=True)
    next_actor = fields.Char(readonly=True)
    unasked = fields.Boolean(readonly=True)
    same_content = fields.Boolean(readonly=True)
    merged = fields.Boolean(readonly=True)
    status = fields.Selection(STATES, compute="_compute_status")  # pyright: ignore[reportArgumentType]
    detail = fields.Text(compute="_compute_status")
    who = fields.Char(compute="_compute_status")
    can_ask = fields.Boolean(compute="_compute_status")
    can_ask_again = fields.Boolean(compute="_compute_status")
    can_merge = fields.Boolean(compute="_compute_status")
    preview = fields.Char(compute="_compute_preview")
    blocked = fields.Char(readonly=True)
    ready_head = fields.Char(readonly=True)
    asks_reason = fields.Boolean(readonly=True)
    needs_server = fields.Boolean(readonly=True)
    host_id = fields.Many2one("launchplane.host", string="Server", ondelete="set null")
    reason = fields.Text()
    _one_row = models.UniqueIndex("(create_uid, product_id, number)")

    def _compute_status(self) -> None:
        for row in self:
            product, number = cast(Product, row["product_id"]), int(row.number)
            internal = merges_without_client(product)
            review = current_review(self.env, product, number)
            answered = is_answered(product, review, str(row.head), same_content=bool(row.same_content))
            review = review.filtered(lambda each, client=product["client_id"]: each["client_id"] == client)
            approved = not internal and is_approved(product, review)
            ask = find_ask(self.env, product, number)
            ask = ask.browse() if is_over(ask, review) else ask
            asking = ask.head == row.head and not ask.stopped
            unasked = bool(row.unasked) and not review and not asking
            # A Client's question or answer always shows over a press.
            press = find_press(self.env, product, number)
            press = press if (internal or unasked) and press and shows_press(press, str(row.head)) else press.browse()
            if press.ended:
                row.status, row.who, row.detail = "stuck", "You", str(press.merge_wait)
            elif press:
                row.status, row.who, waits = row._describe_merging(press, "")
                row.detail = f"{row._say_unasked()} {waits}".strip() if unasked else waits
            else:
                row.status, row.who, row.detail = row._describe(review, ask, internal=internal, approved=approved, unasked=unasked)
            # Launchplane updates a change that is only behind, once someone presses Merge.
            updates = row.wait == BEHIND and (internal or unasked)
            row.can_merge = (not press or row.who == "You") and (updates or (not row.wait and (internal or approved or unasked)))
            can_ask = not (row.wait or internal or asking or answered)
            row.can_ask, row.can_ask_again = can_ask and not review, can_ask and bool(review)

    def _describe(
        self, review: MergeReceipt, ask: ClientAsk, *, internal: bool, approved: bool, unasked: bool
    ) -> tuple[str, str, str]:
        client = str(self["product_id"]["client_id"].display_name)
        same = review.head == self.head or bool(review and self.same_content)
        if same and is_current_decline(review):
            return "declined", "An agent", f"{client} said it isn't right."
        if internal:
            state, who, answer = "ready_to_merge", "You", ""
        elif unasked:
            state, who, answer = "ready_to_merge", "You", self._say_unasked()
        elif approved and same:
            return self._describe_merging(review, f"{client} said it looks right.")
        elif approved and not ask:
            state, who, answer = "ready_to_show", "You", f"{client} said an earlier version looks right."
        elif ask:
            state, who, answer = self._describe_ask(ask, client)
        elif not review or (review.finished and client_says(review) != Said.DECLINED):
            state, who = "ready_to_show", "You"
            answer = "Not asked yet." if self.wait or self._has_server() else f"Not asked yet. {REASONS[NEEDS_SERVER]}"
        elif same:
            state, who, answer = "with_client", client, ""
        else:
            state, who = "ready_to_show", "You"
            answer = f"{client} {'declined' if client_says(review) == Said.DECLINED else 'was asked about'} an earlier version."
        return self._describe_wait(state, who, answer, client, internal=internal) if self.wait else (state, who, answer)

    def _say_unasked(self) -> str:
        return f"{self['product_id']['client_id'].display_name} isn't asked. The notes say there's nothing to test."

    def _describe_wait(self, state: str, who: str, answer: str, client: str, *, internal: bool) -> tuple[str, str, str]:
        if self.wait == BEHIND and state == "ready_to_merge":
            return state, who, f"{answer} Launchplane updates it first.".strip()
        # What stands in the way never hides what the Client was asked or said.
        said = f"{client} was asked." if state == "with_client" else answer
        words, who = REASONS.get(str(self.wait), str(self.wait)), NEXT.get(str(self.next_actor), str(self.next_actor))
        return waiting_state(who), who, words if internal else f"{said} {words}".strip()

    # Launchplane merges it and brings it up to date by itself, so only what stops Launchplane waits for someone else.
    def _describe_merging(self, kept_by: MergeReceipt | PressedMerge, said: str) -> tuple[str, str, str]:
        reason, actor = str(self.wait or ""), str(self.next_actor or "")
        if reason in ("", BEHIND):
            kept, keeper = str(kept_by.merge_wait or ""), str(kept_by.merge_next_actor or "Launchplane")
            actor = "Launchplane"
            # Updating a change that is behind comes before anything an administrator was needed for.
            if kept and kept not in READ_AGAIN and not (reason == BEHIND and keeper == "Administrator"):
                reason, actor = kept, keeper
        who = NEXT.get(actor, actor)
        detail = f"{said} {REASONS.get(reason, reason)}".strip()
        return "approved" if said and who == "Launchplane" else waiting_state(who), who, detail

    def _describe_ask(self, ask: ClientAsk, client: str) -> tuple[str, str, str]:
        reason = str(ask.reason) if ask.head == self.head else NEWER_VERSION
        actor = str(ask.next_actor or "Administrator")
        words, who = REASONS.get(reason, reason), NEXT.get(actor, actor)
        if reason in ASK_AGAIN:
            return "ready_to_show", "You", words
        if not ask.stopped:
            # The worker tries again by itself, whoever the reason names.
            who = "GitHub" if who == "GitHub" else "Launchplane"
            return waiting_state(who), who, f"{words} {client} is asked when it's ready."
        return waiting_state(who), who, words

    def _has_server(self) -> bool:
        try:
            return lane_host(self.env, str(self["product_id"].name), f"preview-{self.number}") is not None
        except ContainerHostError:
            return True

    def _compute_preview(self) -> None:
        for row in self:
            site, number = row["product_id"], int(row.number)
            opened = latest_preview_move(self.env, site.id, f"preview-{number}")
            row.preview = preview_link(str(site.name), number) if opened and opened.work != Work.RETIRE else False

    def _open_window(self, title: str, result: Result) -> dict[str, Any]:
        ready = result.outcome == "ready" or (result.outcome == "behind" and bool(self.can_merge))
        self.write(
            {
                "blocked": False if ready else explain(result),
                "ready_head": result.head if ready else False,
                "asks_reason": ready and merges_without_client(cast(Product, self["product_id"])),
                "reason": False,
                "needs_server": result.outcome == NO_SERVER,
            }
        )
        window = self.env.ref("launchplane.change_form").ids[0]
        return open_form("launchplane.change", self.ids[0], title) | {"views": [(window, "form")], "target": "new"}

    def action_ask(self) -> dict[str, Any] | None:
        self.ensure_one()
        product, number = cast(Product, self["product_id"]), int(self.number)
        client, asked = product["client_id"], current_review(self.env, product, number)
        if is_answered(product, asked, str(self.head), same_content=bool(self.same_content)):
            return notify(str(self.detail))
        ended = ended_start(self.env, product, number)
        result = prepare_client_review(self.env, str(product.name), number)
        self.head = result.head or self.head
        if result.review:
            find_ask(self.env, product, number).unlink()
            return notify(f"{client.display_name} is {'already asked' if result.review in asked.ids else 'asked'}.")
        # Raising from here on would undo the preview's wake-up.
        if result.next_actor in AUTOMATIC:
            keep_ask(product, client, number, str(self.head), ended, result)
            return None
        return self._open_window("Not asked", result)

    def action_assign_server(self) -> dict[str, Any] | None:
        self.ensure_one()
        if not self["host_id"]:
            raise UserError(self.env._("Choose a server."))  # pyright: ignore[reportUnknownMemberType]
        self["product_id"].assign_lane_host(f"preview-{self.number}", self["host_id"].name)
        # Another process recorded the server, so this one has to look again before it can ask.
        self.env.cr.commit()  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()  # pyright: ignore[reportUnknownMemberType]
        return self.action_ask()

    def action_merge(self) -> dict[str, Any]:
        self.ensure_one()
        result = ask_worker(self.env, str(self["product_id"].name), int(self.number))
        self.merged = result.outcome in LANDED
        return self._open_window("Merge this change?" if result.outcome in ("ready", "behind") else "Merge", result)

    def action_confirm_merge(self) -> dict[str, Any]:
        self.ensure_one()
        reason = str(self.reason or "").strip()
        # The version this window showed, whatever another window has checked since.
        head = str(self.env.context.get("head") or "")  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownArgumentType]
        if not head:
            raise UserError(self.env._("Close this and press Merge again."))  # pyright: ignore[reportUnknownMemberType]
        if len(reason) > REASON_LIMIT:
            raise UserError(self.env._("Keep the reason within %s characters.", f"{REASON_LIMIT:,}"))  # pyright: ignore[reportUnknownMemberType]
        result = ask_worker(self.env, str(self["product_id"].name), int(self.number), head, reason)
        self.merged = result.outcome in LANDED
        if result.outcome == "updating":
            return notify(result.reason)
        if not self.merged or result.next_actor:
            return self._open_window("Merge", result)
        return notify(result.reason)


class ChangedSite(models.Model):
    _inherit = "launchplane.product"

    site_changes = fields.Many2many("launchplane.change", compute="_compute_changes", groups="base.group_system")
    site_changes_note = fields.Char(compute="_compute_changes", groups="base.group_system")

    def _compute_changes(self) -> None:
        for site in self:
            site.site_changes = records(self.env, SiteChange).search([("product_id", "=", site.id), ("merged", "=", False)])
            site.site_changes_note = "Checking…"

    # Answers with the line to show in place of the list, or nothing when the list can show.
    def read_changes(self) -> str:
        self.ensure_one()
        self.check_access("read")
        if not admin_session(self.env):
            raise AccessError(self.env._("Only a signed-in administrator can read changes."))  # pyright: ignore[reportUnknownMemberType]
        try:
            reply = call_operation(self.env, "open_changes", {"product": str(self["name"])}, seconds=60)
        except OperationsUnavailable:
            return UNREAD
        if reply.status != HTTPStatus.OK:
            return UNREAD
        listing = LISTING.validate_python(reply.body)
        if listing.problem:
            return listing.problem
        self._keep_changes(listing.changes)
        return ""

    def _keep_changes(self, changes: tuple[ListedChange, ...]) -> None:
        rows = records(self.env, SiteChange).search([("product_id", "=", self.id)])
        kept = {int(row.number): row for row in rows}
        for change in changes:
            values = {
                "title": change.title,
                "head": change.head,
                "wait": change.wait,
                "next_actor": change.next_actor,
                "unasked": change.unasked,
                "same_content": change.same_content,
            }
            if row := kept.pop(change.number, None):
                row.write(values)
            else:
                rows.create([{"product_id": self.id, "number": change.number, **values}])
        rows.filtered(lambda row: row.number in kept).unlink()
