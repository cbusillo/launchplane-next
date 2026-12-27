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
from launchplane.judge import Work
from launchplane.product import Product as Description
from launchplane.product import ProductError
from launchplane.record import Asked, Stands
from launchplane.running import InstanceAnswer

from .home import LaneCheck, observe
from .hosts import lane_host
from .inventory import InventoryUnavailable, read_from_host
from .merges import client_note, note_title
from .moves import admit_request
from .people import visible_products
from .provenance import testing_description
from .recovery import (
    ACTIVE,
    is_bot,
    next_release_request,
    observed_move,
    offline_line,
    open_form,
    opened_release,
)
from .release_reviews import REVIEW_LIMIT, last_switch, review_expired
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from .requests import MoveRequest, records
from .reviews import RELEASE_REJECTED, ReleaseReview, current_review, has_standing_acceptance
from .store import (
    RequestStore,
    automatic_request,
    is_testing_held,
    lane_request_domain,
    last_testing_move,
    passed_check,
    was_review_testing_replaced,
)

RELEASE_LANES = ("testing", "production")
NOTHING_TO_TEST = "nothing for the client to test"
FIRST_LIVE = "The version running now."
UNSURE = "Can't check for a new version."
BEING_TESTED = "The new version is being tested."


@dataclass(frozen=True)
class LiveVersion:
    build: str = ""
    run: int | None = None
    known: bool = True
    instance: InstanceAnswer | None = None


def read_lane(product: Product, lane: str) -> LaneCheck | None:
    env = product.env
    target = lane_host(env, str(product.name), lane)
    checks = observe(read_from_host(env, visible_products(env), target)).checks if target else {}
    return checks.get((product.ids[0], lane))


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
    return LiveVersion(str(live.build), int(published.run) if published.run else None, instance=check.active if check else None)


def summarize(changes: tuple[MergedChange, ...]) -> str:
    titles = [note_title(client_note(change.body)) or note_title(change.title) for change in changes]
    seen = [title for title in titles if not title.casefold().startswith(NOTHING_TO_TEST)]
    text = "\n".join(seen) or ("Behind-the-scenes work only." if titles else "No description.")
    return text if len(text) <= REVIEW_LIMIT else text[:REVIEW_LIMIT].rpartition("\n")[0]


def describe_next_step(product: Product, *, running: bool) -> str:
    client = product["client_id"]
    if not has_standing_acceptance(product):
        return f"{client.display_name} decides."
    after_hours = product.production_use != PRELAUNCH and client["launchplane_release_calendar_id"]
    when = "outside business hours" if after_hours else "right away"
    kind = "bot" if is_bot(product) else "site"
    return " ".join(filter(None, (f"The {kind} updates {when}.", offline_line(product) if running else "")))


def is_unchanged(review: ReleaseReview) -> bool:
    changed = was_review_testing_replaced(review) or last_switch(review["product_id"]) > (review["baseline_id"].id or 0)
    return not review.decision and not review_expired(review) and not changed


def can_still_answer(review: ReleaseReview) -> bool:
    return bool(review["notice_id"]) and is_unchanged(review)


def client_answer(product: Product, build: str) -> dict[str, object]:
    model = records(product.env(su=True), ReleaseReview)
    review = current_review(model, product, product["client_id"])
    if has_standing_acceptance(product) or review.build != build:
        return {}
    answer: dict[str, object] = {"blocked": RELEASE_REJECTED}
    if review.decision == "reject":
        return answer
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
    if description.odoo is None or requests.browse(last_switch(product) or ()).work != Work.MOVE:
        return {}
    serving = observed_move(requests, product, "testing", check)
    testing = testing_description(description, serving)
    if live.instance is None or not isinstance(testing, Description):
        return {"blocked": f"{UNSURE} Running version unknown."}
    if passed := passed_check(product.with_env(env), build, testing, live.instance):
        if not passed[1].needs_refresh_at(datetime.now(UTC)):
            return {}
        return {"blocked": "The new version passed on data that is now over a day old.", "check": build}
    checks = lane_request_domain(product.ids[0], "testing") & fields.Domain([("work", "=", Work.CHECK), ("build", "=", build)])
    last = requests.search(checks, order="id desc", limit=1)
    if last.stands == Stands.FAILED:
        return {"blocked": "The new version failed on fresh data.", "request_id": last.id, "check": build}
    if last.stands in (Stands.DONE, Stands.CANCELLED):
        return {"blocked": "The new version hasn't passed on fresh data.", "check": build}
    return {"blocked": BEING_TESTED}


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
        "next_step": describe_next_step(product, running=bool(live.build)),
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
        dialog = dialogs.create([{"product_id": self.id, **shown}])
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
    key = fields.Char(readonly=True)

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if self.blocked or not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Reload the page and press Release."))  # pyright: ignore[reportUnknownMemberType]
        product = records(self.env, Product).browse(self["product_id"].id)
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
        answer = json.loads(reply.get_data())  # pyright: ignore[reportUnknownMemberType]
        if reply.status_code != HTTPStatus.ACCEPTED:  # pyright: ignore[reportUnknownMemberType]
            raise UserError(answer["error"])
        return open_form("launchplane.request", answer["id"], "Update")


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
