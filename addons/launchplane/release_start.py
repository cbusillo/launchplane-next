import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import RELEASES_ITSELF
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
    next_release_request,
    observed_move,
    offline_line,
    open_form,
    opened_release,
    rejection_line,
)
from .release_reviews import can_retry_before_switch, decision_request, last_switch, review_expired
from .release_time import ReleaseTime, planned_release, replacing_line, time_ahead, time_choice
from .reports import FIRST_LIVE_RELEASE, LIVE, Product
from .requests import MoveRequest, client_time, records
from .reviews import ReleaseReview, current_review, has_standing_acceptance, was_told
from .rollback import signed_in_director
from .store import (
    RequestStore,
    automatic_request,
    build_due_for_check,
    checks_of,
    is_planned,
    is_testing_held,
    last_testing_move,
    passed_check,
    was_review_testing_replaced,
)

RELEASE_LANES = ("testing", "production")
FIRST_LIVE = "The version running now."
UNSURE = "Can't check for a new version."


# Why no release is offered. Each says it without a name, a Client's words or a line from a site, so a seat may read it.
class Why(StrEnum):
    UNSURE = UNSURE
    NO_WORKFLOW = f"{UNSURE} No build workflow."
    NO_BUILD = f"{UNSURE} No finished build."
    UNKNOWN_LIVE = f"{UNSURE} Running version unknown."
    ITSELF = RELEASES_ITSELF
    UNDER_WAY = "Work on this product is under way."
    CURRENT = "Up to date"
    PLANNED = "Already planned."
    RELEASING = "Another release is under way."
    REJECTED = "The Client rejected the new version."
    CLIENT = "Waiting for the Client."
    CLIENT_BUSY = "A new version waits. The Client is reviewing the last one."
    FAILED = "The new version failed on Testing."
    NOT_RUNNING = "There's a new version, but it isn't running on Testing. Ask an agent."
    ON_HOLD = "A new version waits. Testing is on hold."
    NOT_YET = "The new version isn't on Testing yet."
    REFUSED = "The new version couldn't go to Testing. The product's page says why."
    NOT_WORKING = "The new version isn't working on Testing."
    BEING_TESTED = "The new version is being tested."
    CANNOT_TEST = "Can't test the new version."
    OLD_CHECK = "The new version passed on data that is now over a day old."
    FAILED_CHECK = "The new version failed on fresh data."
    NO_CHECK = "The new version hasn't passed on fresh data."
    NO_NOTE = "New version ready, but it needs a description for the Client. Ask an agent."
    PAUSED = "Updates are paused."


# The page may say more than a seat reads, such as the Client's name.
def blocked(why: Why, page: str = "", **more: object) -> dict[str, object]:
    return {"why": why, "blocked": page or str(why), **more}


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


def client_time_ahead(product: Product, build: str) -> datetime | None:
    answered = standing_answer(product, build)
    return time_ahead(decision_request(answered)) if answered else None


def describe_press(product: Product, build: str, *, running: bool) -> str:
    client = product["client_id"]
    if asks_client(product, build):
        return f"Asks {client.name} to accept it."
    at = client_time_ahead(product, build)
    kept = f"Goes live {client_time(client, at)}, as {client.name} chose." if at else ""
    return " ".join(filter(None, (kept, offline_line(product) if running else "", replacing_line(product))))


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
    return blocked(Why.CLIENT, f"Waiting for {product['client_id'].display_name}.", request_id=asked.id)


def on_release_lanes(product: Product) -> fields.Domain:
    return fields.Domain([("product_id", "=", product.id), ("lane", "in", RELEASE_LANES)])


def passed_on_testing(product: Product, build: str, check: LaneCheck | None) -> bool:
    active = check.active if check and check.serving and not check.lane.unfit else None
    if active is None or active.build != build or active.other_image:
        return False
    return bool(observed_move(records(product.env(su=True), MoveRequest), product, "testing", check))


def moving_line(row: MoveRequest) -> str:
    moving = automatic_request(row) and row.next_actor in (False, "Lane worker")
    return str(Why.BEING_TESTED if moving else row["work_progress"])


def untested(product: Product, build: str, check: LaneCheck | None) -> dict[str, object]:
    if passed_on_testing(product, build, check):
        return {}
    move = last_testing_move(product.env(su=True), product.ids[0], build)
    if move.stands == Stands.FAILED:
        return blocked(Why.FAILED, request_id=move.id)
    if move.stands == Stands.CANCELLED or not (check and check.active):
        return blocked(Why.NOT_RUNNING)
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
        return blocked(Why.CANNOT_TEST)
    serving = observed_move(requests, product, "testing", check)
    testing = testing_description(description, serving)
    if live.instance is None or not isinstance(testing, Description):
        return blocked(Why.UNKNOWN_LIVE)
    if passed := passed_check(product.with_env(env), build, testing, live.instance):
        if not passed[1].needs_refresh_at(datetime.now(UTC)):
            return {}
        return blocked(Why.OLD_CHECK, check=build)
    if build_due_for_check(product.with_env(env), description) == build:
        return blocked(Why.BEING_TESTED)
    last = checks_of(product.with_env(env), build)[:1]
    if last.stands == Stands.FAILED:
        return blocked(Why.FAILED_CHECK, request_id=last.id, check=build)
    return blocked(Why.NO_CHECK, check=build)


def held_off_testing(product: Product) -> dict[str, object]:
    env = product.env(su=True)
    if is_testing_held(env, product.ids[0]):
        return blocked(Why.ON_HOLD)
    review = current_review(records(env, ReleaseReview), product, product["client_id"])
    if not has_standing_acceptance(product) and can_still_answer(review):
        return blocked(Why.CLIENT_BUSY, f"A new version waits. {product['client_id'].display_name} is reviewing the last one.")
    return {}


def on_its_way(product: Product, build: str, active: InstanceAnswer) -> dict[str, object]:
    if active.build != build:
        refused = product.sudo().testing_refused
        return blocked(Why.REFUSED, f"{Why.NOT_YET} {refused}") if refused else blocked(Why.NOT_YET)
    serving = records(product.env(su=True), MoveRequest).search([("generation", "=", active.generation)], limit=1)
    return blocked(Why.NOT_WORKING, request_id=serving.id)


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
    busy = records(product.env, MoveRequest).search(unfinished, order="lane, id desc")
    if pending := busy.filtered(lambda row: not is_planned(row.sudo()))[:1]:
        return blocked(Why.UNDER_WAY, moving_line(pending), request_id=pending.id)
    return {}


# What the servers run, read once, so that what is judged and what is told are the same.
@dataclass(frozen=True)
class SeenLanes:
    live: LiveVersion
    testing: LaneCheck | None


def see_lanes(product: Product) -> SeenLanes:
    return SeenLanes(read_live(product), read_lane(product, "testing"))


def newest_release(product: Product, live: LiveVersion, seen: SeenLanes | None = None) -> dict[str, object]:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return blocked(Why.NO_WORKFLOW)
    if not live.known and product.production_use == LIVE:
        return blocked(Why.UNKNOWN_LIVE)
    update = newest_update(source, live.run)
    if update is None:
        return blocked(Why.NO_BUILD)
    first_live = product.production_use == FIRST_LIVE_RELEASE
    if not (first_live or (update.newer and update.build != live.build)):
        return blocked(Why.CURRENT)
    if planned_release(product).build == update.build:
        return blocked(Why.PLANNED)
    if rejected := rejection(product, update.build):
        return blocked(Why.REJECTED, rejection_line(rejected))
    if answered := client_answer(product, update.build):
        return answered
    check = seen.testing if seen else read_lane(product, "testing")
    if waiting := untested(product, update.build, check) or unchecked(product, update.build, live, check):
        return waiting
    if not update.changes and update.build != live.build and not has_standing_acceptance(product):
        client = product["client_id"].display_name
        return blocked(Why.NO_NOTE, f"New version ready, but it needs a description for {client}. Ask an agent.")
    held = blocked(Why.PAUSED) if product.releases_held else {}
    return offer(product, live, update) | held


def read_release(product: Product, seen: SeenLanes | None = None) -> dict[str, Any]:
    if product.name == CONTROL_PRODUCT:
        return blocked(Why.ITSELF)
    try:
        return waiting_work(product) or newest_release(product, seen.live if seen else read_live(product), seen)
    except (ContainerHostError, GitHostError, InventoryUnavailable, ProductError) as error:
        return blocked(Why.UNSURE, f"{UNSURE} {error}")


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
        asks = asks_client(product, str(release.get("build") or ""))
        picked = client_time_ahead(product, str(release.get("build") or ""))
        dialog = dialogs.create([{**time_choice(product), **shown, "asks_client": asks, "client_picked": picked}])
        return open_form("launchplane.release.start", dialog.ids[0], "Release this version?") | {"target": "new"}


class ReleaseStart(models.TransientModel):
    _name = "launchplane.release.start"
    _inherit = "launchplane.release.time"
    _description = "Release this version"

    product_id = fields.Many2one(required=True)
    run = fields.Char(readonly=True)
    build = fields.Char(readonly=True)
    changes = fields.Text(readonly=True)
    next_step = fields.Text(readonly=True)
    blocked = fields.Text(readonly=True)
    asks_client = fields.Boolean(readonly=True)
    client_picked = fields.Datetime(readonly=True)
    key = fields.Char(readonly=True)

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if self.blocked or not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Reload the page and press Release."))  # pyright: ignore[reportUnknownMemberType]
        product = records(self.env, Product).browse(self["product_id"].id)
        at = self.client_picked or (None if self.asks_client else cast(ReleaseTime, self)._release_at())  # pyright: ignore[reportPrivateUsage]
        replaces = None if self.asks_client else cast(ReleaseTime, self)._replaces()  # pyright: ignore[reportPrivateUsage]
        if replaces and not signed_in_director():
            raise UserError(self.env._("Only the Director can replace a waiting release."))  # pyright: ignore[reportUnknownMemberType]
        if product.releases_held:
            raise UserError(self.env._("Updates are paused."))  # pyright: ignore[reportUnknownMemberType]
        seen = (self.asks_client, self.client_picked or None)
        if seen != (asks_client(product, str(self.build)), client_time_ahead(product, str(self.build))):
            raise UserError(self.env._("This changed while the window was open. Press Release again."))  # pyright: ignore[reportUnknownMemberType]
        try:
            check, live = read_lane(product, "testing"), read_live(product)
            ready = passed_on_testing(product, str(self.build), check) and not unchecked(product, str(self.build), live, check)
        except (ContainerHostError, InventoryUnavailable) as error:
            raise UserError(str(error)) from error
        if not ready:
            raise UserError(self.env._("Testing changed. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
        asked = Asked(
            product=self["product_id"].name,
            lane="testing",
            work=Work.MOVE,
            run=int(self.run),
            release_changes=self.changes or "",
            release_at=at.replace(tzinfo=UTC) if at else None,
            release_replaces=replaces,
        )
        reply = admit_request(self.env, asked, self.key, shown_build=str(self.build))
        if reply.status_code != HTTPStatus.ACCEPTED:  # pyright: ignore[reportUnknownMemberType]
            raise UserError(json.loads(reply.get_data())["error"])  # pyright: ignore[reportUnknownMemberType]
        # Another window on the same offer got there first, with its own time.
        if json.loads(reply.get_data()).get("release_at") != asked.model_dump(mode="json").get("release_at"):  # pyright: ignore[reportUnknownMemberType]
            raise UserError(self.env._("Already released from another window. Reload the page."))  # pyright: ignore[reportUnknownMemberType]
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
