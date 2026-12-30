from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from launchplane.down_alert import eastern_time
from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import Verdict
from launchplane.judge import Kind, Work
from launchplane.record import RELEASE_HELD, Refused, Stands
from launchplane.steps import Outcome
from launchplane.telling import PREVIOUS_RESTART_EXHAUSTED

from . import inventory
from .assistant_waits import refresh_homes
from .backup_work import (
    can_hand_over_closed_release,
    can_replace_with,
    failed_to_reopen,
    holds_current_data,
    release_can_retry,
    rollback_can_retry,
)
from .controllers import current
from .description import goes_offline, product_description
from .home import (
    LaneCheck,
    address_down,
    cancelled_with_earlier_problem,
    fresh_observation,
    jobs_off,
    observe,
    recovery_failed,
    request_problem,
)
from .people import who_acts, who_is_needed
from .release_reviews import CHECKING_REVIEW, completed, live_invitation
from .reports import LIVE, Product, release_hold_revision
from .requests import BACKING_UP, MoveRequest, records, waits_for_other_backup
from .reviews import ReleaseReview
from .rollback import signed_in_director
from .store import RequestStore, set_testing_hold

ACTIVE = (Stands.WAITING, Stands.WORKING)
USUAL_RESTART = timedelta(minutes=1)
LIVE_UNKNOWN = "Live version unknown."
SITE_OFFLINE = "Offline. Visitors see “Back soon”."
BOT_OFFLINE = "Bot offline."


def is_bot(product: models.BaseModel) -> bool:
    return product_description(product.sudo()["description"]).single_instance


def offline_line(product: models.BaseModel) -> str:
    return f"{product.display_name} will be offline for a moment." if goes_offline(product) else ""


def eastern(value: datetime, *, show_date: bool = False, show_seconds: bool = False) -> str:
    at = value.replace(tzinfo=value.tzinfo or UTC)
    return eastern_time(at, datetime.now(UTC), show_date=show_date, show_seconds=show_seconds)


def first_release(row: MoveRequest) -> MoveRequest:
    while earlier := row["rollback_to_id"] or row["settings_source_id"]:
        row = earlier
    return row


def version_source(row: MoveRequest, *, observed_build: str = "") -> MoveRequest:
    build = observed_build or str(row.build)
    source = first_release(row)
    review = source["release_review_id"]
    if review.temporary_hotfix:
        source = review["testing_id"]
    if source.lane == "testing" and source.work == Work.REFRESH:
        deployed = source.search(
            [
                ("product_id", "=", source["product_id"].id),
                ("lane", "=", "testing"),
                ("work", "=", Work.MOVE),
                ("build", "=", build),
                ("stands", "=", Stands.DONE),
            ],
            order="ended_at desc, id desc",
            limit=1,
        )
        return deployed or source
    return source


def day_and_time(value: datetime) -> tuple[str, str]:
    full = eastern(value, show_date=True).removesuffix(" ET")
    return full.partition(" at ")[0], full.replace(" at ", ", ")


def went_live(row: MoveRequest) -> datetime:
    return cast(datetime, row.ended_at or row["create_date"])


def version_date(row: MoveRequest, *, observed_build: str = "") -> str:
    source = version_source(row, observed_build=observed_build) if row.lane == "testing" else first_release(row)
    at = went_live(source)
    day, full = day_and_time(at)
    since, until = at - timedelta(days=1), at + timedelta(days=1)
    near = source.search(
        [
            ("product_id", "=", source["product_id"].id),
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE),
            ("rollback_to_id", "=", False),
            ("settings_source_id", "=", False),
            ("id", "!=", source.id),
            *("|", "&", ("ended_at", ">", since), ("ended_at", "<", until)),
            *("&", "&", ("ended_at", "=", False), ("create_date", ">", since), ("create_date", "<", until)),
        ]
    )
    return full if any(day_and_time(went_live(other))[0] == day for other in near) else day


def version(row: MoveRequest, *, observed_build: str = "") -> str:
    return f"{version_date(row, observed_build=observed_build)} version"


def observed_move(model: MoveRequest, product: Product, lane: str, check: LaneCheck | None) -> MoveRequest:
    active = check.active if check else None
    if (
        active
        and (active.product, active.lane) == (product.name, lane)
        and not active.is_update
        and isinstance(active.generation, str)
    ):
        with suppress(Refused):
            row = completed(model, product, lane, active.generation)
            if row.build == active.build or (lane == "testing" and row.work == Work.REFRESH and not row.build):
                return row
    return model.browse()


@dataclass(frozen=True)
class HotfixTarget:
    build: str
    title: str


def hotfix_target(model: MoveRequest, product: Product, check: LaneCheck | None) -> HotfixTarget | None:
    if not check or not check.serving or not check.active or not isinstance(check.active.build, str):
        return None
    move = observed_move(model, product, "testing", check)
    build = check.active.build
    return HotfixTarget(build, version(move, observed_build=build)) if move else None


def available_targets(live: MoveRequest, tested: HotfixTarget | None) -> tuple[MoveRequest, HotfixTarget | None]:
    rollback = live.browse()
    if not live:
        return rollback, None
    hotfix = None
    with suppress(Refused):
        if not live["product_id"].releases_held and not RequestStore.build_origin(live)["rollback_to_id"]:
            rollback = RequestStore.rollback_target(live)
    if tested and tested.build != live.build and live["product_id"].production_use == LIVE:
        with suppress(Refused):
            RequestStore.checked_acceptance(live)
            hotfix = tested
    return rollback, hotfix


def check_failed(row: MoveRequest) -> bool:
    answer: dict[str, Any] = row["answer"] or {}
    return row.stands == Stands.FAILED and answer.get("outcome") == Outcome.CHECK_FAILED


def planned(row: MoveRequest) -> bool:
    return bool(
        row.stands == Stands.WORKING
        and row.work == Work.MOVE
        and row.lane == "production"
        and not row.needs_operator
        and (not row.cancel_asked_at or bool(row.cancel_refused))
        and row.next_actor in (False, "Launchplane")
    )


def restart_state(row: MoveRequest) -> str:
    if row.stands in ACTIVE:
        return "stuck" if row.needs_operator else "running"
    return "failed" if row.stands == Stands.FAILED else ""


def restart_stage(row: MoveRequest) -> str:
    since = row.release_pause_observed_at
    if row.wait_reason and (row.overdue or row.next_actor == "Control administrator"):
        return f"Visitors see “Back soon”. {waiting_line(row)}" if since else waiting_line(row)
    slow = isinstance(since, datetime) and datetime.now(UTC).replace(tzinfo=None) - since >= USUAL_RESTART
    return "Taking longer than usual." if slow else ""


# An error text for an agent stays in the request's details. Everyone else reads theirs here.
def waiting_line(row: MoveRequest) -> str:
    if row.wait_reason == RELEASE_HELD:
        return "Updates are paused."
    active = row.stands in ACTIVE
    actor = row.next_actor or (row.waiting_for if active else "")
    reason = row.client_progress if not row.wait_reason or row.waiting_for == "Release window" else row.wait_reason
    if active and who_acts(actor) == "agent" and (row.wait_reason or "") == (row.error or ""):
        reason = "Stuck." if row.overdue or row.needs_operator else "Waiting."
    needed = who_is_needed(row.env, actor)
    return " ".join(filter(None, (str(reason), needed and f"{needed}.")))


def restart_line(row: MoveRequest) -> str:
    state = restart_state(row)
    when = eastern(row.ended_at, show_date=True) if isinstance(row.ended_at, datetime) else ""
    lines = {
        "running": f"Restarting. {restart_stage(row)}".strip(),
        "stuck": "Restart stuck. Try again.",
        "failed": f"Restart failed {when}.",
    }
    return lines.get(state, f"Last restarted {when}.")


def opened_release(row: MoveRequest) -> dict[str, Any]:
    answer: dict[str, Any] = row.sudo()["saved_answer"] or {}
    saved: dict[str, Any] = answer.get("release_review") or {}
    if not saved or row.lane != "testing" or row.stands != Stands.DONE:
        return {}
    masked: dict[str, Any] = row["answer"] or {}
    shown: dict[str, Any] = masked.get("release_review") or {}
    told = {name: shown.get(name) for name in ("waiting", "next_actor")}
    step: dict[str, Any] = live_invitation(row, saved | told)
    return step | told if step.get("waiting") == CHECKING_REVIEW else step


def next_release_request(row: MoveRequest) -> MoveRequest:
    step = opened_release(row)
    return records(row.env, MoveRequest).browse(step.get("request") or step.get("check") or []).exists() - row


def rejection_line(review: ReleaseReview) -> str:
    rejected = version(review["testing_id"], observed_build=str(review.build))
    return f"{review['client_id'].display_name} rejected the {rejected}: “{review.reason}”"


def release_step(row: MoveRequest) -> str:
    step = opened_release(row)
    if next_release_request(row):
        return "Continues in the next update."
    if step.get("decision") == "reject":
        return rejection_line(records(row.env(su=True), ReleaseReview).browse(step["review"]))
    if waiting := step.get("waiting"):
        needed = who_is_needed(row.env, step.get("next_actor"))
        return f"{waiting} {needed}." if needed else str(waiting)
    return f"Waiting for {row['release_client_id'].display_name}." if step.get("review") else ""


def work_line(row: MoveRequest, *, serving: bool = False) -> str:
    if row.work == Work.RESTART:
        return restart_line(row)
    if not planned(row):
        if row.stands == Stands.DONE and isinstance(row.ended_at, datetime):
            return f"Finished {eastern(row.ended_at, show_date=True)}. {release_step(row)}".strip()
        if isinstance(row.cancel_asked_at, datetime) and not row.cancel_refused and row.stands in ACTIVE:
            return f"Stopping since {eastern(row.cancel_asked_at)}."
        return waiting_line(row.sudo(flag=False))
    if waits_for_other_backup(row):
        return OTHER_BACKUP
    bot = is_bot(row["product_id"])
    if not serving and isinstance(row.release_pause_observed_at, datetime):
        if bot:
            return f"Updating. Offline since {eastern(row.release_pause_observed_at)}."
        return f"Updating. “Back soon” since {eastern(row.release_pause_observed_at)}."
    if row.release_switch_sent:
        return "Checking the bot." if bot else "Checking the site."
    return BACKING_UP if row.release_backup_task else "Preparing."


RELEASE_STEPS = ("release_pause_observed_at", "release_backup_task", "release_switch_sent", "release_verdict")
WORK_STEPS = ("stands", "waiting_for", "needs_operator", "retry_at", "release_at", "error", "ended_at")
PROGRESS_FIELDS = (*RELEASE_STEPS, *WORK_STEPS, "answer", "cancel_asked_at", "cancel_refused")


class RequestProgress(models.Model):
    _inherit = "launchplane.request"

    def _retry_reason(self) -> tuple[str, str]:
        active = self["stands"] == Stands.WORKING and self["lane"] == "production" and self["work"] == Work.MOVE
        if active and not self["retry_at"] and not self["needs_operator"] and self["waiting_for"]:
            attempt = self.sudo()["attempt_ids"][-1:]
            if attempt and not attempt["ended_at"] and not self["release_backup_reopened"]:
                return "", ""
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._retry_reason()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def _compute_work_progress(self) -> None:
        for row in self:
            # noinspection PyUnresolvedReferences
            row["work_progress"] = work_line(cast(MoveRequest, row))

    work_progress = fields.Char(
        compute=_compute_work_progress, groups="base.group_system", depends=PROGRESS_FIELDS, depends_context=("uid",)
    )

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        # noinspection PyUnresolvedReferences
        result = super().write(vals)
        if not vals.keys().isdisjoint(PROGRESS_FIELDS):
            readers = self.env.ref("base.group_system") | self.env.ref("launchplane.group_staff")
            cast(Any, readers)._bus_send("launchplane.progress", self.ids)
            for row in self.sudo():
                product = row["product_id"]
                for user in product["client_id"]["user_ids"] | product["seat_user_ids"]:
                    # A previous positive record access check can outlive a reassignment in the same transaction.
                    with suppress(AccessError):
                        if row.with_user(user).search_count([("id", "=", row.id)]):
                            user._bus_send("launchplane.progress", row.ids)
        return result


def is_recovery_request(row: MoveRequest) -> bool:
    return bool(row["rollback_to_id"] or row["release_review_id"].temporary_hotfix)


def retry_pending(row: MoveRequest) -> bool:
    asked = row.cancel_asked_at
    if (
        not row["rollback_to_id"]
        or not isinstance(asked, datetime)
        or row.stands != Stands.WORKING
        or not row.needs_operator
        or row.error == PREVIOUS_RESTART_EXHAUSTED
        or rollback_can_retry(row)
    ):
        return False
    if failed_to_reopen(row):
        return not row.retry_at and not row.waiting_for
    return not any(item.ended_at and item["create_date"] >= asked for item in row["attempt_ids"])


def maintenance_request(owner: MoveRequest, latest: MoveRequest) -> MoveRequest:
    closed: MoveRequest = owner if owner["replaced_by_id"] else owner["release_review_id"]["baseline_id"]
    replacement: MoveRequest = closed["replaced_by_id"]
    if replacement.stands in ACTIVE and RequestStore.owns_closed_site(replacement):
        return replacement
    if (
        owner
        and owner.stands in (Stands.FAILED, Stands.CANCELLED)
        and latest["release_review_id"].temporary_hotfix
        and latest.ids[0] > owner.ids[0]
        and latest.stands != Stands.CANCELLED
        and owner.release_original
        and latest.release_original == owner.release_original
    ):
        return latest
    return owner


CLOSED_UPDATE = "The update that closed the site."
REPLACE_THIS_BUILD = "Needs a fix that keeps today's data. Test it, then start a hotfix."


def accepted_by_client(row: MoveRequest) -> bool:
    review = row["release_review_id"]
    return bool(
        not review.temporary_hotfix
        and review.decision == "accept"
        and review.build == row.build
        and review["client_id"] == row["product_id"]["client_id"]
    )


def progress(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, maintenance: bool) -> str:  # noqa: FBT001, RUF100
    rollback = bool(row["rollback_to_id"])
    if maintenance and rollback and retry_pending(row):
        return f"Trying the {version(row['rollback_of_id'])} again."
    if row.stands in ACTIVE and not recovery_failed(row):
        return work_line(row, serving=bool(confirmed_at and not maintenance))
    return outcome_line(row, live, confirmed_at, maintenance=maintenance)


def outcome_line(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, *, maintenance: bool) -> str:
    rollback = bool(row["rollback_to_id"])
    if not is_recovery_request(row):
        return "Update failed." if recovery_failed(row) else ""
    action = "Going back" if rollback else "Hotfix"
    if recovery_failed(row):
        previous = row["rollback_of_id"] or row["release_review_id"]["baseline_id"]
        reason = request_problem(
            "Release failed", row, failure_summary=True, target=version(row), previous=version(previous) if previous else ""
        ).reason
        if rollback and not maintenance and confirmed_at and live == previous:
            return f"Couldn't go back. {reason} The {version(live)} is still live."
        closed = rollback and maintenance and not row.release_switch_sent and failed_to_reopen(row)
        return f"Offline. {reason} Try again or start a hotfix." if closed else f"{action} failed. {reason}"
    if row.stands == Stands.CANCELLED:
        stopped = f"{action} stopped."
        return f"{stopped} {request_problem('Check problem', row).reason}" if cancelled_with_earlier_problem(row) else stopped
    if row.stands == Stands.DONE and live.ids == row.ids and not confirmed_at:
        return "Finished, but the public check hasn't passed."
    return ""


@dataclass(frozen=True)
class Recovery:
    live: MoveRequest
    rollback: MoveRequest
    hotfix: HotfixTarget | None
    pending: MoveRequest
    latest: MoveRequest
    confirmed: datetime | None
    down: bool
    maintenance: bool
    maintenance_next_step: str
    open_testing: bool
    retry_label: str
    # What changed in the update that closed the site without switching, when Testing still has that build.
    again: str
    # The Client already accepted that very build.
    approved: bool

    @property
    def can_stop(self) -> bool:
        pending = self.pending
        return bool(
            pending["rollback_to_id"]
            and pending.stands == Stands.WORKING
            and not pending.needs_operator
            and not pending.cancel_asked_at
            and not pending.release_switch_sent
            and pending.release_verdict in (False, Verdict.NONE)
        )

    @property
    def should_refresh(self) -> bool:
        return bool(self.maintenance or self.pending or self.latest.stands in ACTIVE)


def open_form(model: str, number: int, name: str) -> dict[str, Any]:
    return {"type": "ir.actions.act_window", "name": name, "res_model": model, "res_id": number, "views": [(False, "form")]}


class LaneRecovery(models.Model):
    _inherit = "launchplane.lane"

    def _recovery(self) -> Recovery:
        product = self["product_id"].sudo()
        model = records(self.env(su=True), MoveRequest)
        snapshot = inventory.read_snapshot(self.env)
        observed = observe(snapshot)
        production = observed.checks.get((product.id, "production"))
        testing = observed.checks.get((product.id, "testing"))
        live = observed_move(model, product, "production", production)
        tested = hotfix_target(model, product, testing)
        production_scope = [("product_id", "=", product.id), ("lane", "=", "production")]
        recovery = ["|", ("rollback_to_id", "!=", False), ("release_review_id.temporary_hotfix", "=", True)]
        domain = fields.Domain([*production_scope, *recovery])
        candidates = fields.Domain([*production_scope, "|", ("release_verdict", "=", Verdict.COMMITTED), *recovery])
        pending = model.search(candidates & fields.Domain("stands", "in", ACTIVE), order="id desc", limit=1)
        latest = pending or model.search(domain & fields.Domain("stands", "!=", Stands.REPLACED), order="id desc", limit=1)
        if (
            not pending
            and latest
            and isinstance(live.ended_at, datetime)
            and isinstance(latest.ended_at, datetime)
            and latest.ended_at < live.ended_at
        ):
            latest = model.browse()
        fresh = production if production and fresh_observation(production.at, datetime.now(UTC)) else None
        maintenance = bool(fresh and fresh.address and fresh.address.shows_back_soon_page)
        rollback, hotfix = available_targets(live, tested) if not pending else (model.browse(), None)
        closed = model.browse()
        if maintenance:
            if fresh and fresh.address and (generation := fresh.address.maintenance_generation):
                closed = model.search(fields.Domain([*production_scope, ("generation", "=", generation)]), limit=1)
            latest = maintenance_request(closed, latest)
            pending = latest if latest.stands in ACTIVE else model.browse()
        handover = (
            product.production_use == LIVE
            and fresh is not None
            and not any(finding.kind == Kind.NOT_QUIET for finding in fresh.lane.findings)
            and can_hand_over_closed_release(closed)
            and (not pending or pending.ids == closed.ids)
        )
        if handover:
            hotfix = tested if tested and can_replace_with(closed, tested.build) else None
        retry_label = ""
        if pending and release_can_retry(pending):
            retry_label = "this update"
        elif closed and closed.ids == pending.ids and rollback_can_retry(pending):
            retry_label = f"the {version(pending['rollback_of_id'])}"
        elif not pending and live and fresh and fresh.serving and jobs_off(fresh) and release_can_retry(live):
            retry_label = "scheduled jobs"
        open_testing = maintenance and handover and not (hotfix or retry_label or retry_pending(latest))
        guidance = "No tested fix yet." if open_testing else ""
        if handover and holds_current_data(closed) and not hotfix:
            guidance, open_testing = REPLACE_THIS_BUILD, True
        if not pending and not maintenance:
            working = fields.Domain([*production_scope, ("work", "=", Work.MOVE), ("stands", "=", Stands.WORKING)])
            latest = model.search(working, limit=1) or latest
        return Recovery(
            live,
            rollback,
            hotfix,
            pending,
            latest,
            fresh.at if fresh and fresh.serving and live else None,
            address_down(fresh),
            maintenance,
            guidance,
            open_testing,
            retry_label,
            str(closed["release_review_id"].changes or CLOSED_UPDATE)
            if handover and hotfix and hotfix.build == closed.build
            else "",
            accepted_by_client(closed),
        )


class SiteActions(models.Model):
    _inherit = "launchplane.product"

    def _check_director(self) -> None:
        self.ensure_one()
        self.check_access("read")
        if not request or not signed_in_director():
            message = "Only the Director can do this."
            raise AccessError(message)

    def _production(self) -> LaneRecovery:
        # noinspection PyTypeChecker
        return records(self.env, LaneRecovery).new({"product_id": self.id, "lane": "production", "product": self["name"]})

    def action_pause(self) -> None:
        self._check_director()
        self["releases_held"] = True

    def action_resume(self) -> None:
        self._check_director()
        self["releases_held"] = False
        refresh_homes(self.env)

    def action_end_testing_hold(self) -> None:
        self._check_director()
        set_testing_hold(self.env, cast(Product, self), keep=False)
        refresh_homes(self.env)

    def action_testing(self) -> dict[str, Any]:
        self._check_director()
        lane = self.env["launchplane.lane"].search([("product_id", "=", self.id), ("lane", "=", "testing")], limit=1)
        if not lane:
            message = "No testing site found."
            raise UserError(message)
        return open_form("launchplane.lane", lane.ids[0], "Testing")

    def action_go_back(self) -> dict[str, Any]:
        target = cast(Any, self.env)["launchplane.request"].browse(cast(Any, self.env).context.get("back_to"))
        return target.action_back()

    def action_hotfix(self) -> dict[str, Any]:
        return self._recovery_dialog("hotfix")

    def action_cancel_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("stop")

    def action_retry_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("retry")

    def _recovery_dialog(
        self, action: Literal["rollback", "hotfix", "stop", "retry"], previous: int | None = None
    ) -> dict[str, Any]:
        self._check_director()
        try:
            reading = self._production()._recovery()  # pyright: ignore[reportPrivateUsage]
        except inventory.InventoryUnavailable as error:
            raise UserError(str(error)) from error
        live, pending = reading.live, reading.pending
        name = str(self["name"])
        params: dict[str, Any] = {
            "csrf": current.csrf_token(),
            "decision": action,
            "live": version(live) if live and (reading.confirmed or action == "rollback") else "",
            "maintenance": reading.maintenance,
        }
        if action == "rollback" and (target := reading.rollback) and target.id == previous:
            params.update(
                url=f"/lanes/{name}/production/rollback",
                number=live.id,
                target=version(target),
                copy_data=bool(product_description(target["accepted_description"]).database),
                offline=offline_line(self),
            )
        elif action == "hotfix" and (target := reading.hotfix):
            params.update(
                url=f"/lanes/{name}/production/hotfix",
                build=target.build,
                target=target.title,
                again=reading.again,
                approved=reading.approved,
                hold_revision=release_hold_revision(cast(Product, self)),
                offline="" if reading.maintenance else offline_line(self),
            )
        elif action == "stop" and reading.can_stop:
            params.update(url=f"/requests/{pending.id}/rollback/cancel", target=version(pending))
        elif action == "retry" and reading.retry_label:
            pending = pending or live
            kind = "release" if release_can_retry(pending) else "rollback"
            params.update(url=f"/requests/{pending.id}/{kind}/retry", target=reading.retry_label)
        else:
            message = "No longer available. Reload the page."
            raise UserError(message)
        return {"type": "ir.actions.client", "tag": "launchplane.recovery", "params": params}
