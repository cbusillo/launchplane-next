import json
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

from odoo import fields, models
from odoo.exceptions import UserError

from launchplane.control_release import RELEASES_ITSELF, is_control
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, MergedChange, Update, newest_update
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.product import Product as Description
from launchplane.product import ProductError
from launchplane.record import Asked, Refused, Stands
from launchplane.running import InstanceAnswer

from .home import LaneCheck, observe
from .hosts import lane_host
from .inventory import InventoryUnavailable, read_from_host
from .merges import NOTHING_TO_TEST, client_note, first_line
from .moves import admit_request
from .people import visible_products
from .provenance import testing_description
from .recovery import (
    ACTIVE,
    eastern,
    next_release_request,
    observed_move,
    offline_line,
    open_form,
    opened_release,
    rejection_line,
)
from .release_reviews import can_retry_before_switch, decision_request, last_switch, review_expired
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from .requests import MoveRequest, is_unopened_release, records
from .reviews import ReleaseReview, current_review, has_standing_acceptance, was_told
from .store import (
    RequestStore,
    automatic_request,
    build_due_for_check,
    checks_of,
    is_testing_held,
    last_testing_move,
    passed_check,
    was_review_testing_replaced,
)

RELEASE_LANES = ("testing", "production")
FIRST_LIVE = "The version running now."
UNSURE = "Can't check for a new version."
BEING_TESTED = "The new version is being tested."
NOT_CLEANED = "There's a new version, but its build can't clean a copy of live data to test on. Ask an agent."


@dataclass(frozen=True)
class LiveVersion:
    build: str = ""
    run: int | None = None
    known: bool = True
    left: str = ""
    instance: InstanceAnswer | None = None


def read_lane(product: Product, lane: str) -> LaneCheck | None:
    env = product.env
    target = lane_host(env, str(product.name), lane)
    checks = observe(read_from_host(env, visible_products(env), target)).checks if target else {}
    return checks.get((product.ids[0], lane))


# Settings and address changes keep the build, so the Go back beneath them still counts.
def build_left(live: MoveRequest) -> str:
    try:
        origin = RequestStore.build_origin(live)
    except Refused:
        return ""
    went_back = origin["rollback_to_id"] and origin.stands == Stands.DONE and origin.release_verdict == Verdict.COMMITTED
    return str(origin["rollback_of_id"].build or "") if went_back else ""


def read_live(product: Product) -> LiveVersion:
    env = product.env
    check = read_lane(product, "production")
    if product.production_use != LIVE and not (check and check.active):
        return LiveVersion()
    model = records(env(su=True), MoveRequest)
    live = observed_move(model, product, "production", check)
    if not live:
        return LiveVersion(known=False)
    published = model.search(
        [("product_id", "=", product.id), ("lane", "=", "testing"), ("build", "=", live.build), ("run", "!=", False)],
        order="id desc",
        limit=1,
    )
    return LiveVersion(
        str(live.build),
        int(published.run) if published.run else None,
        left=build_left(live),
        instance=check.active if check else None,
    )


def summarize(changes: tuple[MergedChange, ...]) -> str:
    titles = [first_line(client_note(change.body, keep_links=True)) or first_line(change.title) for change in changes]
    seen = [title for title in titles if not title.casefold().startswith(NOTHING_TO_TEST)]
    return "\n".join(seen) or ("Behind-the-scenes work only." if titles else "No description.")


# A Client's answer still counts when their release stopped before it changed anything. Trying again asks nobody.
def standing_answer(product: Product, build: str) -> ReleaseReview:
    reviews = records(product.env(su=True), ReleaseReview)
    review = current_review(reviews, product, product["client_id"])
    move = decision_request(review) if review else records(reviews.env, MoveRequest)
    fits = review.build == build and review.production_use == product.production_use
    answered = fits and review.decision == "accept" and not review.temporary_hotfix
    if has_standing_acceptance(product) or not answered or not can_retry_before_switch(move):
        return reviews.browse()
    try:
        release = RequestStore.resolve_release(move)
        moved = release is None or RequestStore.address_refusal(release, product)
    except Refused:
        return reviews.browse()
    unchanged = last_switch(product) <= (review["baseline_id"].id or 0) and not moved
    return review if unchanged else reviews.browse()


def asks_client(product: Product, build: str) -> bool:
    return not has_standing_acceptance(product) and not standing_answer(product, build)


def planned_release(product: Product, build: str) -> datetime | None:
    planned = {"product_id": product.id, "client_id": product["client_id"].id, "production_use": product.production_use}
    now = datetime.now(UTC)
    review = standing_answer(product, build) or records(product.env(su=True), ReleaseReview).new(planned)
    at = review._release_at(now)  # pyright: ignore[reportPrivateUsage]
    return at if at > now else None


# The worker sets the time when it picks the release up. Until then this tells it by the same rule.
def waits_until(product: Product, row: MoveRequest) -> datetime | None:
    if row.stands != Stands.WAITING or row.lane != "production" or row["attempt_ids"]:
        return None
    now = datetime.now(UTC)
    try:
        at = planned_release(product, str(row.build)) if is_unopened_release(row) else RequestStore.next_release_at(row.sudo(), now)
    except Refused:
        return None
    return at.replace(tzinfo=None) if at and at > now else None


def describe_press(product: Product, build: str, *, running: bool) -> str:
    if asks_client(product, build):
        return f"Asks {product['client_id'].name} to accept it."
    offline = offline_line(product) if running else ""
    try:
        at = planned_release(product, build)
    except Refused as refusal:
        return str(refusal)
    if at is None:
        return offline
    later = f"Waits for after hours and goes live {eastern(at, show_date=True)}."
    return f"{later} {offline.removesuffix('.')} then." if offline else later


# What the window tells about pressing. If it no longer holds, the press starts nothing.
def press_terms(product: Product, build: str) -> dict[str, object]:
    asks = asks_client(product, build)
    try:
        at = None if asks else planned_release(product, build)
    except Refused:
        at = None
    planned = at.replace(tzinfo=None, microsecond=0) if at else False
    return {"asks_client": asks, "lacks_hours": lacks_release_hours(product), "planned_for": planned}


def lacks_release_hours(product: Product) -> bool:
    client = product["client_id"].sudo()
    chosen = client["launchplane_release_calendar_id"] or client["launchplane_release_any_time"]
    return has_standing_acceptance(product) and product.production_use != PRELAUNCH and not chosen


def is_unchanged(review: ReleaseReview) -> bool:
    changed = was_review_testing_replaced(review) or last_switch(review["product_id"]) > (review["baseline_id"].id or 0)
    return bool(review["product_id"].active) and not review.decision and not review_expired(review) and not changed


def can_still_answer(review: ReleaseReview) -> bool:
    return was_told(review) and is_unchanged(review)


def rejection(product: Product, build: str) -> ReleaseReview:
    asked = {"product_id": product.id, "client_id": product["client_id"].id, "production_use": product.production_use}
    return records(product.env(su=True), ReleaseReview).new(asked | {"build": build})._rejection()  # pyright: ignore[reportPrivateUsage]


def client_answer(product: Product, build: str) -> dict[str, object]:
    model = records(product.env(su=True), ReleaseReview)
    review = current_review(model, product, product["client_id"])
    if has_standing_acceptance(product) or review.build != build:
        return {}
    if not can_still_answer(review):
        return {}
    asked = records(model.env, MoveRequest).search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", "testing"),
            ("build", "=", build),
            ("saved_release_changes", "!=", False),
        ],
        order="id desc",
        limit=1,
    )
    return {"blocked": f"Waiting for {product['client_id'].display_name}.", "request_id": asked.id}


def on_release_lanes(product: Product) -> fields.Domain:
    return fields.Domain([("product_id", "=", product.id), ("lane", "in", RELEASE_LANES)])


def passed_on_testing(product: Product, build: str, check: LaneCheck | None) -> bool:
    active = check.active if check and check.serving and not check.lane.unfit else None
    if active is None or active.build != build or active.other_image:
        return False
    return bool(observed_move(records(product.env(su=True), MoveRequest), product, "testing", check))


def moving_line(row: MoveRequest) -> str:
    moving = automatic_request(row) and row.next_actor in (False, "Lane worker")
    return BEING_TESTED if moving else str(row["work_progress"])


def untested(product: Product, build: str, check: LaneCheck | None) -> dict[str, object]:
    if passed_on_testing(product, build, check):
        return {}
    move = last_testing_move(product.env(su=True), product.ids[0], build)
    if move.stands == Stands.FAILED:
        return {"blocked": "The new version failed on Testing.", "request_id": move.id}
    if move.stands == Stands.CANCELLED or not (check and check.active):
        return {"blocked": "There's a new version, but it isn't running on Testing. Ask an agent."}
    return held_off_testing(product) or on_its_way(product, build, check.active)


# A version is offered only once it passed on fresh live data. `check` names the build that can be checked again.
def unchecked(product: Product, build: str, live: LiveVersion, check: LaneCheck | None) -> dict[str, object]:
    env = product.env(su=True)
    description = RequestStore.description(product)
    requests = records(env, MoveRequest)
    nothing_live = live.known and not live.build
    if description.database is None or nothing_live or requests.browse(last_switch(product) or ()).work != Work.MOVE:
        return {}
    if not description.cleans_copies:
        return {"blocked": NOT_CLEANED}
    serving = observed_move(requests, product, "testing", check)
    testing = testing_description(description, serving)
    if live.instance is None or not isinstance(testing, Description):
        return {"blocked": f"{UNSURE} Running version unknown."}
    if passed := passed_check(product.with_env(env), build, testing, live.instance):
        if not passed[1].needs_refresh_at(datetime.now(UTC)):
            return {}
        return {"blocked": "The new version passed on data that is now over a day old.", "check": build}
    if build_due_for_check(product.with_env(env), description) == build:
        return {"blocked": BEING_TESTED}
    last = checks_of(product.with_env(env), build)[:1]
    if last.stands == Stands.FAILED:
        return {"blocked": "The new version failed on fresh data.", "request_id": last.id, "check": build}
    return {"blocked": "The new version hasn't passed on fresh data.", "check": build}


def held_off_testing(product: Product) -> dict[str, object]:
    env = product.env(su=True)
    if is_testing_held(env, product.ids[0]):
        return {"blocked": "A new version waits. Testing is on hold."}
    review = current_review(records(env, ReleaseReview), product, product["client_id"])
    if not has_standing_acceptance(product) and can_still_answer(review):
        return {"blocked": f"A new version waits. {product['client_id'].display_name} is reviewing the last one."}
    return {}


def on_its_way(product: Product, build: str, active: InstanceAnswer) -> dict[str, object]:
    if active.build != build:
        return {"blocked": f"The new version isn't on Testing yet. {product.sudo().testing_refused or ''}".strip()}
    serving = records(product.env(su=True), MoveRequest).search([("generation", "=", active.generation)], limit=1)
    return {"blocked": "The new version isn't working on Testing.", "request_id": serving.id}


def offer(product: Product, live: LiveVersion, update: Update) -> dict[str, object]:
    latest = records(product.env, MoveRequest).search(on_release_lanes(product), order="id desc", limit=1)
    changes = FIRST_LIVE if update.build == live.build else summarize(update.changes)
    return {
        "run": str(update.run),
        "build": update.build,
        "seen": f"{live.build} {update.build}\n{changes}",
        "changes": changes,
        "left": update.build == live.left,
        "next_step": describe_press(product, update.build, running=bool(live.build)),
        "key": f"release-from-screen:{product.id}:{update.run}:{latest.id or 0}",
    }


def waiting_work(product: Product) -> dict[str, object]:
    unfinished = on_release_lanes(product) & fields.Domain("stands", "in", ACTIVE)
    if pending := records(product.env, MoveRequest).search(unfinished, order="lane, id desc", limit=1):
        return {"blocked": moving_line(pending), "request_id": pending.id}
    return {}


def newest_release(product: Product, live: LiveVersion) -> dict[str, object]:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return {"blocked": f"{UNSURE} No build workflow."}
    if not live.known and product.production_use == LIVE:
        return {"blocked": f"{UNSURE} Running version unknown."}
    update = newest_update(source, live.run)
    if update is None:
        return {"blocked": f"{UNSURE} No finished build."}
    first_live = product.production_use == FIRST_LIVE_RELEASE
    if not (first_live or (update.newer and update.build != live.build)):
        return {"blocked": "Up to date"}
    if rejected := rejection(product, update.build):
        return {"blocked": rejection_line(rejected)}
    if answered := client_answer(product, update.build):
        return answered
    check = read_lane(product, "testing")
    if waiting := untested(product, update.build, check) or unchecked(product, update.build, live, check):
        return waiting
    if not update.changes and update.build != live.build and not has_standing_acceptance(product):
        client = product["client_id"].display_name
        return {"blocked": f"New version ready, but it needs a description for {client}. Ask an agent."}
    held = {"blocked": "Updates are paused."} if product.releases_held else {}
    return offer(product, live, update) | held


def read_release(product: Product) -> dict[str, Any]:
    if is_control(str(product.name), "testing"):
        return {"blocked": RELEASES_ITSELF}
    try:
        return waiting_work(product) or newest_release(product, read_live(product))
    except (ContainerHostError, GitHostError, InventoryUnavailable, ProductError) as error:
        return {"blocked": f"{UNSURE} {error}"}


class ReleaseProduct(models.Model):
    _inherit = "launchplane.product"

    def action_release_update(self) -> dict[str, Any]:
        self.ensure_one()
        dialogs = self.env["launchplane.release.start"]
        dialogs.check_access("create")
        product = records(self.env, Product).browse(self.ids)
        release = read_release(product)
        if release.get("run") and release["seen"] != self.env.context.get("seen"):  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            release["blocked"] = "This changed. Reload the page."
        shown = {name: release.get(name) for name in ("run", "build", "changes", "next_step", "blocked", "key")}
        dialog = dialogs.create([{"product_id": self.id, **shown, **press_terms(product, str(release.get("build") or ""))}])
        return open_form("launchplane.release.start", dialog.ids[0], "Release this version?") | {"target": "new"}


class ReleaseStart(models.TransientModel):
    _name = "launchplane.release.start"
    _description = "Release this version"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    run = fields.Char(readonly=True)
    build = fields.Char(readonly=True)
    changes = fields.Text(readonly=True)
    next_step = fields.Text(readonly=True)
    blocked = fields.Text(readonly=True)
    asks_client = fields.Boolean(readonly=True)
    lacks_hours = fields.Boolean(readonly=True)
    planned_for = fields.Datetime(readonly=True)
    key = fields.Char(readonly=True)

    def action_hours(self) -> dict[str, Any]:
        self.ensure_one()
        view = self.env.ref("launchplane.contact_release_hours").id
        return open_form("res.partner", self["product_id"]["client_id"].id, "Release hours") | {"views": [(view, "form")]}

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if self.blocked or not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Reload the page and press Release."))  # pyright: ignore[reportUnknownMemberType]
        product = records(self.env, Product).browse(self["product_id"].id)
        if product.releases_held:
            raise UserError(self.env._("Updates are paused."))  # pyright: ignore[reportUnknownMemberType]
        if any(self[name] != value for name, value in press_terms(product, str(self.build)).items()):
            raise UserError(self.env._("This changed while the window was open. Press Release again."))  # pyright: ignore[reportUnknownMemberType]
        try:
            check, live = read_lane(product, "testing"), read_live(product)
            ready = passed_on_testing(product, str(self.build), check) and not unchecked(product, str(self.build), live, check)
        except (ContainerHostError, InventoryUnavailable) as error:
            raise UserError(str(error)) from error
        if not ready:
            raise UserError(self.env._("Testing changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        asked = Asked(
            product=self["product_id"].name, lane="testing", work=Work.MOVE, run=int(self.run), release_changes=self.changes or ""
        )
        reply = admit_request(self.env, asked, self.key, shown_build=str(self.build))
        if reply.status_code != HTTPStatus.ACCEPTED:  # pyright: ignore[reportUnknownMemberType]
            raise UserError(json.loads(reply.get_data())["error"])  # pyright: ignore[reportUnknownMemberType]
        return {"type": "ir.actions.act_window_close"}


class ReleaseRequest(models.Model):
    _inherit = "launchplane.request"

    def _compute_release_next(self) -> None:
        for row in records(self.env, MoveRequest).browse(self.ids):
            step = opened_release(row)
            row["release_next_id"] = next_release_request(row)
            row["release_unsettled"] = bool(step) and not step.get("request") and step.get("decision") != "reject"

    release_next_id = fields.Many2one("launchplane.request", compute=_compute_release_next, groups="base.group_system")
    release_unsettled = fields.Boolean(compute=_compute_release_next, groups="base.group_system")

    def action_follow_release(self) -> dict[str, Any]:
        self.ensure_one()
        # noinspection PyUnresolvedReferences
        following = self["release_next_id"] or self
        return open_form("launchplane.request", following.ids[0], "Update")
