import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from odoo import fields, models
from odoo.exceptions import UserError

from launchplane.control_release import RELEASES_ITSELF, is_control
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, MergedChange, Update, newest_update
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import Asked, Stands

from .home import observe
from .hosts import lane_host
from .inventory import InventoryUnavailable, read_from_host
from .merges import client_note, note_title
from .moves import admit_request
from .people import visible_products
from .recovery import (
    ACTIVE,
    LIVE_UNKNOWN,
    eastern,
    is_bot,
    next_release_request,
    observed_move,
    open_form,
    opened_release,
    production_version,
)
from .release_reviews import REVIEW_LIMIT, last_switch, review_expired
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from .requests import MoveRequest, records, release_bound
from .reviews import RELEASE_REJECTED, ReleaseReview, current_review, has_standing_acceptance
from .store import RequestStore, was_review_testing_replaced

RELEASE_LANES = ("testing", "production")
NOTHING_TO_TEST = "nothing for the client to test"
CHANGE_LABEL = "Client change: "
UNSURE = "Launchplane can't tell if an update is ready."


@dataclass(frozen=True)
class LiveVersion:
    shown: str
    build: str = ""
    run: int | None = None


def read_live(product: Product) -> LiveVersion:
    env = product.env
    target = lane_host(env, str(product.name), "production")
    checks = observe(read_from_host(env, visible_products(env), target)).checks if target else {}
    check = checks.get((product.ids[0], "production"))
    if product.production_use != LIVE and not (check and check.active):
        return LiveVersion("Nothing is live yet.")
    model = records(env(su=True), MoveRequest)
    live = observed_move(model, product, "production", check)
    if not live:
        return LiveVersion(LIVE_UNKNOWN)
    published = model.search(
        [("product_id", "=", product.id), ("lane", "=", "testing"), ("build", "=", live.build), ("run", "!=", False)],
        order="id desc",
        limit=1,
    )
    return LiveVersion(production_version(live), str(live.build), int(published.run) if published.run else None)


def summarize(changes: tuple[MergedChange, ...]) -> str:
    titles = [note_title(client_note(change.body)) or change.title for change in changes]
    seen = [title for title in titles if not title.casefold().startswith(NOTHING_TO_TEST)]
    text = "\n".join(seen) or ("Behind-the-scenes work only." if titles else "")
    limit = REVIEW_LIMIT - len(CHANGE_LABEL)
    return text if len(text) <= limit else text[:limit].rpartition("\n")[0]


def describe_next_step(product: Product) -> str:
    client = product["client_id"]
    first = "The practice copy gets it first."
    if not has_standing_acceptance(product):
        return f"{first} When its checks pass, {client.display_name} gets the review. It goes live only after they accept."
    after_hours = product.production_use != PRELAUNCH and client["launchplane_release_calendar_id"]
    when = "outside business hours" if after_hours else "right away"
    if is_bot(product):
        return f"{first} When its checks pass, the bot updates {when} and is offline briefly."
    return f"{first} When its checks pass, the site updates {when} and shows Back soon briefly."


def can_still_answer(review: ReleaseReview) -> bool:
    changed = was_review_testing_replaced(review) or last_switch(review["product_id"]) > (review["baseline_id"].id or 0)
    return bool(review["notice_id"]) and not review.decision and not review_expired(review) and not changed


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
    return {"blocked": f"{product['client_id'].display_name} has the review for this build.", "request_id": asked.id}


def on_release_lanes(product: Product) -> fields.Domain:
    return fields.Domain([("product_id", "=", product.id), ("lane", "in", RELEASE_LANES)])


def gives_way(row: MoveRequest) -> bool:
    queued = row.lane == "testing" and row.stands == Stands.WAITING and not row["attempt_ids"]
    return bool(queued and row.agent_move and not release_bound(row))


def offer(product: Product, update: Update) -> dict[str, object]:
    latest = records(product.env, MoveRequest).search(on_release_lanes(product), order="id desc", limit=1)
    return {
        "run": str(update.run),
        "newest": f"Ready since {eastern(update.ready_at, show_date=True)}",
        "changes": summarize(update.changes),
        "next_step": describe_next_step(product),
        "key": f"release-from-screen:{product.id}:{update.run}:{latest.id or 0}",
    }


def waiting_work(product: Product) -> dict[str, object]:
    unfinished = on_release_lanes(product) & fields.Domain("stands", "in", ACTIVE)
    active = records(product.env, MoveRequest).search(unfinished, order="lane, id desc")
    if pending := active.filtered(lambda row: not gives_way(row))[:1]:
        return {"blocked": f"Work is already under way. {pending['work_progress']}", "request_id": pending.id}
    return {}


def newest_release(product: Product, live: LiveVersion) -> dict[str, object]:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return {"blocked": f"{UNSURE} No build workflow is set up here."}
    if live.shown == LIVE_UNKNOWN and product.production_use == LIVE:
        return {"blocked": f"{UNSURE} It can't tell which version is running."}
    update = newest_update(source, live.run)
    if update is None:
        return {"blocked": f"{UNSURE} No finished build was found."}
    first_live = product.production_use == FIRST_LIVE_RELEASE
    if not (first_live or (update.newer and update.build != live.build)):
        return {"blocked": f"The {'bot' if is_bot(product) else 'site'} is up to date."}
    if answered := client_answer(product, update.build):
        return answered
    offered = offer(product, update)
    return offered | {"run": False, "blocked": "Updates are paused. Resume updates first."} if product.releases_held else offered


def read_release(product: Product) -> dict[str, Any]:
    if is_control(str(product.name), "testing"):
        return {"blocked": RELEASES_ITSELF}
    shown: dict[str, Any] = {}
    try:
        live = read_live(product)
        shown["live"] = live.shown
        return shown | (waiting_work(product) or newest_release(product, live))
    except (ContainerHostError, GitHostError, InventoryUnavailable, ProductError) as error:
        return shown | {"blocked": f"{UNSURE} {error}"}


class ReleaseProduct(models.Model):
    _inherit = "launchplane.product"

    def action_release_update(self) -> dict[str, Any]:
        self.ensure_one()
        dialogs = self.env["launchplane.release.start"]
        dialogs.check_access("create")
        product = records(self.env, Product).browse(self.ids)
        dialog = dialogs.create([{"product_id": self.id, **read_release(product)}])
        return open_form("launchplane.release.start", dialog.ids[0], f"Release an update · {self.display_name}") | {"target": "new"}


class ReleaseStart(models.TransientModel):
    _name = "launchplane.release.start"
    _description = "Release an update"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    live = fields.Char(string="Running now", readonly=True)
    newest = fields.Char(string="New update", readonly=True)
    run = fields.Char(readonly=True)
    changes = fields.Text(string="What changed")
    next_step = fields.Text(readonly=True)
    blocked = fields.Text(readonly=True)
    request_id = fields.Many2one("launchplane.request", readonly=True, ondelete="cascade")
    key = fields.Char(readonly=True)

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Open Release an update again."))  # pyright: ignore[reportUnknownMemberType]
        changes = f"{CHANGE_LABEL}{self.changes.strip()}" if self.changes and self.changes.strip() else ""
        asked = Asked(product=self["product_id"].name, lane="testing", work=Work.MOVE, run=int(self.run), release_changes=changes)
        reply = admit_request(self.env, asked, self.key)
        answer = json.loads(reply.get_data())  # pyright: ignore[reportUnknownMemberType]
        if reply.status_code != HTTPStatus.ACCEPTED:  # pyright: ignore[reportUnknownMemberType]
            raise UserError(answer["error"])
        return open_form("launchplane.request", answer["id"], "Update progress")

    def action_view_progress(self) -> dict[str, Any]:
        self.ensure_one()
        return open_form("launchplane.request", self["request_id"].ids[0], "Update progress")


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
        return open_form("launchplane.request", following.ids[0], "Update progress")
