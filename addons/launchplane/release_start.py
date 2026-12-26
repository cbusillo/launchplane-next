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
    next_release_request,
    observed_move,
    open_form,
    opened_release,
    production_version,
)
from .release_reviews import REVIEW_LIMIT, review_expired
from .reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from .requests import MoveRequest, records
from .reviews import RELEASE_REJECTED, ReleaseReview, current_review, has_standing_acceptance
from .store import RequestStore

RELEASE_LANES = ("testing", "production")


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
    text = "\n".join(note_title(client_note(change.body)) or change.title for change in changes)
    return text if len(text) <= REVIEW_LIMIT else text[:REVIEW_LIMIT].rpartition("\n")[0]


def describe_next_step(product: Product) -> str:
    client = product["client_id"]
    first = "The practice copy gets this build first."
    if not has_standing_acceptance(product):
        return f"{first} When its checks pass, {client.display_name} gets the review. The live site changes only after they accept."
    after_hours = product.production_use != PRELAUNCH and client["launchplane_release_calendar_id"]
    when = "outside business hours" if after_hours else "right away"
    if RequestStore.description(product).single_instance:
        return f"{first} When its checks pass, the bot updates {when} and is offline briefly."
    return f"{first} When its checks pass, the site updates {when} and shows Back soon briefly."


def client_answer(product: Product, build: str) -> dict[str, object]:
    client = product["client_id"]
    review = current_review(records(product.env(su=True), ReleaseReview), product, client)
    if has_standing_acceptance(product) or review.build != build:
        return {}
    answer: dict[str, object] = {"blocked": RELEASE_REJECTED}
    if review.decision == "reject":
        return answer
    if review.decision or review_expired(review):
        return {}
    asked = records(product.env(su=True), MoveRequest).search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", "testing"),
            ("build", "=", build),
            ("saved_release_changes", "!=", False),
        ],
        order="id desc",
        limit=1,
    )
    return {"blocked": f"{client.display_name} has the review for this build.", "request_id": asked.id}


def latest_request(product: Product, *stands: Stands) -> MoveRequest:
    domain = fields.Domain([("product_id", "=", product.id), ("lane", "in", RELEASE_LANES)])
    if stands:
        domain &= fields.Domain("stands", "in", stands)
    return records(product.env, MoveRequest).search(domain, order="lane, id desc" if stands else "id desc", limit=1)


def offer(product: Product, update: Update) -> dict[str, object]:
    latest = latest_request(product)
    return {
        "run": str(update.run),
        "newest": f"Ready since {eastern(update.ready_at, show_date=True)}",
        "changes": summarize(update.changes),
        "next_step": describe_next_step(product),
        "key": f"release-from-screen:{product.id}:{update.run}:{latest.id or 0}",
    }


def waiting_work(product: Product) -> dict[str, object]:
    if pending := latest_request(product, *ACTIVE):
        return {"blocked": f"Work is already under way. {pending['work_progress']}", "request_id": pending.id}
    return {"blocked": "Updates are paused. Resume updates on this site first."} if product.releases_held else {}


def newest_release(product: Product, live: LiveVersion) -> dict[str, object]:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return {"blocked": "This product names no publishing workflow, so its newest build is unknown."}
    update = newest_update(source, live.run)
    first_live = product.production_use == FIRST_LIVE_RELEASE
    if update is None or not (first_live or (update.newer and update.build != live.build)):
        return {"blocked": "No newer update is ready."}
    return client_answer(product, update.build) or offer(product, update)


def read_release(product: Product) -> dict[str, object]:
    if is_control(str(product.name), "testing"):
        return {"blocked": RELEASES_ITSELF}
    shown: dict[str, object] = {}
    try:
        live = read_live(product)
        shown["live"] = live.shown
        return shown | (waiting_work(product) or newest_release(product, live))
    except (ContainerHostError, GitHostError, InventoryUnavailable, ProductError) as error:
        return shown | {"blocked": str(error)}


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
    live = fields.Char(string="Live now", readonly=True)
    newest = fields.Char(string="Newest build", readonly=True)
    run = fields.Char(readonly=True)
    changes = fields.Text(string="What changed", help="The first line names the update.")
    next_step = fields.Text(readonly=True)
    blocked = fields.Text(readonly=True)
    request_id = fields.Many2one("launchplane.request", readonly=True, ondelete="cascade")
    key = fields.Char(readonly=True)

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Open Release an update again."))  # pyright: ignore[reportUnknownMemberType]
        asked = Asked(
            product=self["product_id"].name, lane="testing", work=Work.MOVE, run=int(self.run), release_changes=self.changes or ""
        )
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
        return open_form("launchplane.request", self["release_next_id"].ids[0], "Update progress")
