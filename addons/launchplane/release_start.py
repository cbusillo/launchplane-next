import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.control_release import RELEASES_ITSELF, is_control
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, MergedChange, Update, newest_update
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import Asked, Refused, Stands

from .description import site_or_bot
from .home import observe
from .hosts import lane_host
from .inventory import InventoryUnavailable, read_from_host
from .merges import client_note, note_title, without_form_words
from .moves import admit_request
from .people import visible_products
from .recovery import (
    ACTIVE,
    SiteActions,
    eastern,
    is_recovery_request,
    next_release_request,
    observed_move,
    offline_line,
    open_form,
    opened_release,
    release_step,
    restart_line,
    restart_state,
    version,
    waiting_line,
)
from .release_reviews import REVIEW_LIMIT, bullets, last_switch, review_expired
from .release_state import UNDER_WAY, ReleaseState, Stage, Telling, recorded_time, release_state, tell_release
from .reports import FIRST_LIVE_RELEASE, LIVE, Product
from .requests import MoveRequest, records, release_bound
from .reviews import RELEASE_REJECTED, ReleaseReview, current_review, has_standing_acceptance
from .rollback import signed_in_director
from .store import RequestStore, was_review_testing_replaced

RELEASE_LANES = ("testing", "production")
NOTHING_TO_TEST = "nothing for the client to test"
FIRST_LIVE = "The version running now."
UNSURE = "Can't check for a new version."
RESULT_KEPT = timedelta(days=1)
UNSOLVED = (Stage.FAILED, Stage.JOBS_OFF)


@dataclass(frozen=True)
class LiveVersion:
    build: str = ""
    run: int | None = None
    known: bool = True


def read_live(product: Product) -> LiveVersion:
    env = product.env
    target = lane_host(env, str(product.name), "production")
    checks = observe(read_from_host(env, visible_products(env), target)).checks if target else {}
    check = checks.get((product.ids[0], "production"))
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
    return LiveVersion(str(live.build), int(published.run) if published.run else None)


def summarize(changes: tuple[MergedChange, ...]) -> str:
    titles = [note_title(client_note(change.body)) or note_title(change.title) for change in changes]
    seen = [title for title in titles if not title.casefold().startswith(NOTHING_TO_TEST)]
    text = "\n".join(seen) or ("Behind-the-scenes work only." if titles else "No description.")
    return text if len(text) <= REVIEW_LIMIT else text[:REVIEW_LIMIT].rpartition("\n")[0]


def describe_press(product: Product, *, running: bool) -> str:
    offline = offline_line(product) if running else ""
    if not has_standing_acceptance(product):
        return f"{product['client_id'].display_name} decides first. {offline}".strip()
    now = datetime.now(UTC)
    plan = records(product.env(su=True), ReleaseReview).new({"product_id": product.id, "client_id": product["client_id"].id})
    try:
        at = plan._release_at(now)  # pyright: ignore[reportPrivateUsage]
    except Refused as refusal:
        return str(refusal)
    return f"Goes live {eastern(at, show_date=True)}. {offline}".strip() if at > now else offline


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
    return {"blocked": f"Waiting for {product['client_id'].display_name}.", "request_id": asked.id}


def on_release_lanes(product: Product) -> fields.Domain:
    return fields.Domain([("product_id", "=", product.id), ("lane", "in", RELEASE_LANES)])


def gives_way(row: MoveRequest) -> bool:
    queued = row.lane == "testing" and row.stands == Stands.WAITING and not row["attempt_ids"]
    return bool(queued and row.agent_move and not release_bound(row))


def offer(product: Product, live: LiveVersion, update: Update) -> dict[str, object]:
    latest = records(product.env, MoveRequest).search(on_release_lanes(product), order="id desc", limit=1)
    changes = FIRST_LIVE if update.build == live.build else summarize(update.changes)
    return {
        "run": str(update.run),
        "seen": f"{live.build} {update.build}\n{changes}",
        "changes": changes,
        "next_step": describe_press(product, running=bool(live.build)),
        "key": f"release-from-screen:{product.id}:{update.run}:{latest.id or 0}",
    }


def waiting_work(product: Product) -> dict[str, object]:
    unfinished = on_release_lanes(product) & fields.Domain("stands", "in", ACTIVE)
    active = records(product.env, MoveRequest).search(unfinished, order="lane, id desc")
    if pending := active.filtered(lambda row: not gives_way(row))[:1]:
        return {"blocked": pending["work_progress"], "request_id": pending.id}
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


@dataclass(frozen=True)
class FollowedRelease:
    stage: Stage
    line: str
    changes: str
    request: MoveRequest


def newest_release_request(product: Product) -> MoveRequest:
    asked = fields.Domain("lane", "=", "testing") & fields.Domain("saved_release_changes", "!=", False)
    changed = fields.Domain("lane", "=", "production") & fields.Domain("work", "in", (Work.MOVE, Work.RESTART))
    shown = fields.Domain([("product_id", "=", product.id), ("stands", "!=", Stands.REPLACED)]) & (asked | changed)
    row = records(product.env, MoveRequest).search(shown, order="id desc", limit=1)
    while following := next_release_request(row) if row else row:
        row = following
    return row


def last_version(product: Product, before: MoveRequest) -> MoveRequest:
    done = [("product_id", "=", product.id), ("lane", "=", "production"), ("work", "=", Work.MOVE), ("stands", "=", Stands.DONE)]
    return records(product.env, MoveRequest).search([*done, ("id", "<", before.ids[0])], order="id desc", limit=1)


def tested_stage(row: MoveRequest) -> Stage:
    step = opened_release(row)
    if not step:
        return Stage.TESTING if row["attempt_ids"] else Stage.QUEUED
    if step.get("decision") == "reject":
        return Stage.REJECTED
    return Stage.ASKING if step.get("review") and not step.get("waiting") else Stage.WAITING


def follow_testing(product: Product, row: MoveRequest) -> ReleaseState:
    if row.stands == Stands.DONE:
        return ReleaseState(tested_stage(row), recorded_time(row.ended_at))
    state = release_state(records(product.env(su=True), ReleaseReview), row)
    return replace(state, kept_old=bool(last_version(product, row)))


def follow_restart(row: MoveRequest) -> ReleaseState:
    stages = {"running": Stage.GOING, "stuck": Stage.WAITING, "failed": Stage.FAILED}
    return ReleaseState(stages.get(restart_state(row), Stage.LIVE), recorded_time(row.ended_at))


def what_waits(row: MoveRequest, stage: Stage) -> str:
    if row.lane == "testing" and row.stands == Stands.DONE:
        return release_step(row)
    return waiting_line(row) if stage == Stage.WAITING else ""


def follow_release(product: Product) -> FollowedRelease | None:
    row = newest_release_request(product)
    if not row:
        return None
    review: ReleaseReview = row["release_review_id"].sudo()
    if row.work == Work.RESTART:
        state = follow_restart(row)
    else:
        state = follow_testing(product, row) if row.lane == "testing" else release_state(review, row)
    recent = state.at and datetime.now(UTC).replace(tzinfo=None) - state.at < RESULT_KEPT
    if state.stage in (Stage.ENDED, Stage.REPLACED) or not (state.stage in UNDER_WAY or state.stage in UNSOLVED or recent):
        return None
    before = row["rollback_of_id"] or review["baseline_id"] or last_version(product, row)
    telling = Telling(
        clock=eastern,
        calendar=partial(eastern, show_date=True),
        thing=site_or_bot(product),
        waiting=what_waits(row, state.stage),
        old=f"The {version(before)}" if before else "The old version",
    )
    # A failed hotfix or return says why on the page's own line, which also knows what the server answers.
    if state.stage == Stage.FAILED and is_recovery_request(row):
        state = replace(state, kept_old=False)
    line = restart_line(row) if row.work == Work.RESTART else tell_release(state, telling)
    changes = str(review.changes if review and not review.temporary_hotfix else row.release_changes or "")
    return FollowedRelease(state.stage, line, bullets(without_form_words(changes)), row)


class ReleaseProduct(models.Model):
    _inherit = "launchplane.product"

    site_release = fields.Char(compute="_compute_release")
    site_release_line = fields.Char(compute="_compute_release")
    site_release_changes = fields.Text(compute="_compute_release")
    site_release_request = fields.Integer(compute="_compute_release")
    site_release_busy = fields.Boolean(compute="_compute_release")

    def _compute_release(self) -> None:
        director = bool(request and signed_in_director())
        for site in self:
            followed = follow_release(records(self.env, Product).browse(site.ids)) if director and site.ids else None
            site.site_release = followed.stage if followed else False
            site.site_release_line = followed.line if followed else False
            site.site_release_changes = followed.changes if followed else False
            site.site_release_request = followed.request.id if followed else False
            site.site_release_busy = bool(followed and followed.stage in UNDER_WAY)

    def action_release_details(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return open_form("launchplane.request", self.site_release_request, "Update")

    def action_release_update(self) -> dict[str, Any]:
        self.ensure_one()
        dialogs = self.env["launchplane.release.start"]
        dialogs.check_access("create")
        product = records(self.env, Product).browse(self.ids)
        release = read_release(product)
        if release.get("run") and release["seen"] != self.env.context.get("seen"):  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            release["blocked"] = "This changed. Reload the page."
        shown = {name: release.get(name) for name in ("run", "changes", "next_step", "blocked", "key")}
        dialog = dialogs.create([{"product_id": self.id, **shown}])
        return open_form("launchplane.release.start", dialog.ids[0], "Release this version?") | {"target": "new"}


class ReleaseStart(models.TransientModel):
    _name = "launchplane.release.start"
    _description = "Release this version"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    run = fields.Char(readonly=True)
    changes = fields.Text(readonly=True)
    next_step = fields.Text(readonly=True)
    blocked = fields.Text(readonly=True)
    key = fields.Char(readonly=True)

    def action_start(self) -> dict[str, Any]:
        self.ensure_one()
        if self.blocked or not self.run or not self.key:
            raise UserError(self.blocked or self.env._("Reload the page and press Release."))  # pyright: ignore[reportUnknownMemberType]
        asked = Asked(
            product=self["product_id"].name, lane="testing", work=Work.MOVE, run=int(self.run), release_changes=self.changes or ""
        )
        reply = admit_request(self.env, asked, self.key)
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
