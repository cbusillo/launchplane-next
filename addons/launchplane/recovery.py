from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from launchplane.down_alert import eastern_time
from launchplane.instance import Verdict
from launchplane.judge import Kind, Work
from launchplane.record import RELEASE_HELD, Refused, Stands
from launchplane.steps import Outcome
from launchplane.telling import PREVIOUS_RESTART_EXHAUSTED

from . import inventory
from .backup_work import (
    can_hand_over_closed_release,
    can_replace_with,
    committed_release,
    failed_to_reopen,
    holds_current_data,
    release_can_retry,
    rollback_can_retry,
)
from .controllers import current
from .description import product_description
from .home import (
    LaneCheck,
    address_down,
    cancelled_with_earlier_problem,
    fresh_observation,
    jobs_off,
    observe,
    recovery_failed,
    release_title,
    request_problem,
)
from .release_reviews import CHECKING_REVIEW, completed, live_invitation
from .reports import LIVE, Product, release_hold_revision
from .requests import MoveRequest, records
from .reviews import RELEASE_REJECTED
from .rollback import signed_in_director
from .store import RequestStore

ACTIVE = (Stands.WAITING, Stands.WORKING)
LIVE_UNKNOWN = "Launchplane can't tell which version is live."
SITE_OFFLINE = "Site offline. Visitors see the maintenance page."


def eastern(value: datetime, *, show_date: bool = False) -> str:
    return eastern_time(value.replace(tzinfo=value.tzinfo or UTC), datetime.now(UTC), show_date=show_date)


def version(row: MoveRequest, *, observed_build: str = "") -> str:
    build = observed_build or str(row.build)
    source = row["rollback_to_id"] or row
    review = source["release_review_id"]
    if review.temporary_hotfix:
        source = review["testing_id"]
    if source.lane == "testing" and source.work == Work.REFRESH:
        source = source.search(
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
    return release_title(source) or build.rsplit(":", 1)[-1][:12]


def production_version(row: MoveRequest) -> str:
    if isinstance(row.ended_at, datetime):
        return f"{version(row).rstrip('.')} · since {eastern(row.ended_at, show_date=True)}"
    return version(row)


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


def opened_release(row: MoveRequest) -> dict[str, Any]:
    answer: dict[str, Any] = row["answer"] or {}
    saved = answer.get("release_review")
    if not saved or row.lane != "testing" or row.stands != Stands.DONE:
        return {}
    step: dict[str, Any] = live_invitation(row, saved)
    if step.get("waiting") == CHECKING_REVIEW:
        return step | {name: saved.get(name) for name in ("waiting", "next_actor")}
    return step


def next_release_request(row: MoveRequest) -> MoveRequest:
    step = opened_release(row)
    return records(row.env, MoveRequest).browse(step.get("request") or step.get("refresh") or []).exists() - row


def release_step(row: MoveRequest) -> str:
    step = opened_release(row)
    if next_release_request(row):
        return "The release continues in the next request."
    if step.get("decision") == "reject":
        return RELEASE_REJECTED
    if waiting := step.get("waiting"):
        return f"{waiting} ({step['next_actor']})" if step.get("next_actor") else str(waiting)
    return f"{row['release_client_id'].display_name} has the review." if step.get("review") else ""


def work_line(row: MoveRequest, *, serving: bool = False) -> str:
    if not planned(row):
        if row.stands == Stands.DONE and isinstance(row.ended_at, datetime):
            return f"Finished {eastern(row.ended_at, show_date=True)}. {release_step(row)}".strip()
        if isinstance(row.cancel_asked_at, datetime) and not row.cancel_refused and row.stands in ACTIVE:
            return f"Asked to stop at {eastern(row.cancel_asked_at)}. The request has not stopped yet."
        visible = row.sudo(flag=False)
        reason = "Releases are on hold." if visible.wait_reason == RELEASE_HELD else visible.wait_reason or visible.client_progress
        return f"{reason} ({visible.next_actor})" if visible.next_actor else str(reason)
    if not serving and isinstance(row.release_pause_observed_at, datetime):
        return f"Visitors have seen “Back soon” since {eastern(row.release_pause_observed_at)} while the site updates."
    if row.release_switch_sent:
        return "Opening the site and checking that it answers."
    backup = "The site is open while the backup runs." if serving else "Backing up before changing versions."
    return backup if row.release_backup_task else "Preparing the update."


RELEASE_STEPS = ("release_pause_observed_at", "release_backup_task", "release_switch_sent", "release_verdict")
WORK_STEPS = ("stands", "waiting_for", "needs_operator", "retry_at", "error", "ended_at")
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


REPLACE_THIS_BUILD = "Put a fix that keeps today's data on Testing. Once it passes its checks, start a hotfix."


def offline_guidance(row: MoveRequest, *, handover: bool) -> tuple[str, bool]:
    if handover:
        return "No tested fix is ready. Put a fix on Testing and let it pass its checks.", True
    if not row:
        return "Open Requests to check why production is in maintenance.", False
    if planned(row) or (committed_release(row) and row.stands in ACTIVE and not row.needs_operator):
        return "", False
    if not is_recovery_request(row):
        return "Open View details to check the production request.", False
    if recovery_failed(row) or row.needs_operator:
        return "Open View details to check what is stopping recovery.", False
    waiting = row.error or row.waiting_for or row.overdue
    return ("Open View details to see what the request is waiting for." if waiting else ""), False


def progress(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, maintenance: bool) -> str:  # noqa: FBT001, RUF100
    rollback = bool(row["rollback_to_id"])
    if maintenance and rollback and retry_pending(row):
        return f"Trying {version(row['rollback_of_id'])} again."
    if row.stands in ACTIVE and not recovery_failed(row):
        return work_line(row, serving=bool(confirmed_at and not maintenance))
    return outcome_line(row, live, confirmed_at, maintenance=maintenance)


def outcome_line(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, *, maintenance: bool) -> str:
    rollback = bool(row["rollback_to_id"])
    if not is_recovery_request(row):
        return "Production change failed." if recovery_failed(row) else ""
    action = "Rollback" if rollback else "Hotfix"
    if recovery_failed(row):
        previous = row["rollback_of_id"] or row["release_review_id"]["baseline_id"]
        reason = request_problem(
            "Release failed", row, failure_summary=True, target=version(row), previous=version(previous) if previous else ""
        ).reason
        if rollback and not maintenance and confirmed_at and live == previous:
            return f"Rollback failed. {reason} {version(live)} is still live."
        closed = rollback and maintenance and not row.release_switch_sent and failed_to_reopen(row)
        return (
            f"Site closed. Retry {version(previous)} or start a tested hotfix. {reason}" if closed else f"{action} failed. {reason}"
        )
    if row.stands == Stands.CANCELLED:
        stopped = f"{action} stopped."
        return f"{stopped} {request_problem('Check problem', row).reason}" if cancelled_with_earlier_problem(row) else stopped
    if row.stands == Stands.DONE and live.ids == row.ids and not confirmed_at:
        return f"{action} finished. The site has not passed its public check."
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
        return bool(self.maintenance or self.pending or (self.recently_finished and not self.confirmed))

    @property
    def recently_finished(self) -> bool:
        finish = self.latest.ended_at
        return (
            self.live.ids == self.latest.ids
            and self.latest.stands == Stands.DONE
            and isinstance(finish, datetime)
            and datetime.now(UTC) - finish.replace(tzinfo=UTC) < timedelta(minutes=2)
        )


def open_form(model: str, number: int, name: str) -> dict[str, Any]:
    return {"type": "ir.actions.act_window", "name": name, "res_model": model, "res_id": number, "views": [(False, "form")]}


class LaneRecovery(models.Model):
    _inherit = "launchplane.lane"

    recovery_can_rollback = fields.Boolean(compute="_compute_recovery")
    recovery_can_hotfix = fields.Boolean(compute="_compute_recovery")
    recovery_can_stop = fields.Boolean(compute="_compute_recovery")
    recovery_retry_label = fields.Char(compute="_compute_recovery")
    recovery_live = fields.Char(compute="_compute_recovery")
    recovery_health = fields.Char(compute="_compute_recovery")
    recovery_health_good = fields.Boolean(compute="_compute_recovery")
    recovery_progress = fields.Char(compute="_compute_recovery")
    recovery_request_id = fields.Many2one("launchplane.request", compute="_compute_recovery")
    recovery_hide_version = fields.Boolean(compute="_compute_recovery")
    recovery_refresh = fields.Boolean(compute="_compute_recovery")
    recovery_open_testing = fields.Boolean(compute="_compute_recovery")
    recovery_open_requests = fields.Boolean(compute="_compute_recovery")
    recovery_held = fields.Boolean(compute="_compute_recovery")
    recovery_secrets_waiting = fields.Boolean(compute="_compute_secrets_waiting", groups="base.group_system")

    def _compute_secrets_waiting(self) -> None:
        for lane in self:
            lane.recovery_secrets_waiting = bool(lane["lane"] == "production" and lane["product_id"]["production_secrets_waiting"])

    def action_recovery_production_secrets(self) -> dict[str, object]:
        self.ensure_one()
        return self["product_id"].action_production_secrets()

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
            and (fresh.lane.in_maintenance or holds_current_data(closed))
            and not any(finding.kind == Kind.NOT_QUIET for finding in fresh.lane.findings)
            and can_hand_over_closed_release(closed)
            and (not pending or pending.ids == closed.ids)
        )
        if handover:
            hotfix = tested if tested and can_replace_with(closed, tested.build) else None
        retry_label = ""
        if pending and release_can_retry(pending):
            retry_label = "this release"
        elif closed and closed.ids == pending.ids and rollback_can_retry(pending):
            retry_label = version(pending["rollback_of_id"])
        elif not pending and live and fresh and fresh.serving and jobs_off(fresh) and release_can_retry(live):
            retry_label = "scheduled jobs"
        guidance, open_testing = (
            offline_guidance(latest, handover=handover)
            if maintenance and not (hotfix or retry_label or retry_pending(latest))
            else ("", False)
        )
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
        )

    def _compute_recovery(self) -> None:
        computed = self.env.registry.field_computed[self._fields["recovery_live"]]  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        for lane in self:
            values: dict[str, Any] = {field.name: False for field in computed}  # pyright: ignore[reportUnknownVariableType]
            if request and signed_in_director() and lane["lane"] == "production" and lane["product_id"]:
                reading = lane._recovery()
                live, latest = reading.live, reading.latest
                confirmed = reading.confirmed
                route = f"Live now: {production_version(live)}" if live and confirmed else LIVE_UNKNOWN
                recovered = bool(confirmed and reading.recently_finished)
                health = ""
                if recovered and confirmed:
                    health = f"Back online. Checked at {eastern(confirmed)}."
                elif reading.maintenance and not (planned(latest) and latest.release_pause_observed_at):
                    health = SITE_OFFLINE
                elif reading.down:
                    health = "Down. The site is not answering."
                line = progress(latest, live, confirmed, reading.maintenance) if latest else ""
                if reading.maintenance_next_step:
                    line = f"{line} {reading.maintenance_next_step}".strip()
                values.update(
                    recovery_live=route,
                    recovery_health=health,
                    recovery_health_good=bool(recovered),
                    recovery_hide_version=reading.maintenance or (not confirmed and planned(latest)),
                    recovery_progress=line,
                    recovery_request_id=(latest if line else live).id,
                    recovery_can_rollback=bool(reading.rollback),
                    recovery_can_hotfix=bool(reading.hotfix),
                    recovery_can_stop=reading.can_stop,
                    recovery_retry_label=f"Try {reading.retry_label} again" if reading.retry_label else False,
                    recovery_refresh=reading.should_refresh or latest.stands in ACTIVE,
                    recovery_open_requests=reading.maintenance and not latest,
                    recovery_open_testing=reading.open_testing
                    or bool(check_failed(latest) and not latest["rollback_to_id"] and not reading.maintenance),
                    recovery_held=lane["product_id"].releases_held,
                )
            lane.update(values)

    def _check_director_lane(self) -> None:
        self.ensure_one()
        self.check_access("read")
        if not request or not signed_in_director() or self["lane"] != "production" or not self["product_id"]:
            message = "Only the signed-in Director can change production."
            raise AccessError(message)

    def action_recovery_details(self) -> dict[str, Any]:
        self._check_director_lane()
        row = self["recovery_request_id"]
        row.check_access("read")
        return open_form("launchplane.request", row.ids[0], "Release details")

    def action_recovery_requests(self) -> dict[str, Any]:
        self._check_director_lane()
        return {
            "type": "ir.actions.act_window",
            "name": "Requests",
            "res_model": "launchplane.request",
            "domain": [("product_id", "=", self["product_id"].id), ("lane", "=", "production")],
            "views": [(False, "list"), (False, "form")],
        }

    def action_recovery_testing(self) -> dict[str, Any]:
        self._check_director_lane()
        lane = self.search([("product_id", "=", self["product_id"].id), ("lane", "=", "testing")], limit=1)
        if not lane:
            message = "Open Lanes to check Testing. Its status is unavailable."
            raise UserError(message)
        return open_form("launchplane.lane", lane.ids[0], "Testing")

    def action_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("rollback")

    def action_hotfix(self) -> dict[str, Any]:
        return self._recovery_dialog("hotfix")

    def action_cancel_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("stop")

    def action_retry_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("retry")

    def _recovery_dialog(self, action: Literal["rollback", "hotfix", "stop", "retry"]) -> dict[str, Any]:
        self._check_director_lane()
        reading = self._recovery()
        live, pending = reading.live, reading.pending
        name = str(self["product"])
        params: dict[str, Any] = {
            "csrf": current.csrf_token(),
            "decision": action,
            "live": version(live) if live and reading.confirmed else "",
            "maintenance": reading.maintenance,
        }
        if action == "rollback" and (target := reading.rollback):
            params.update(
                url=f"/lanes/{name}/production/rollback",
                number=live.id,
                target=version(target),
                copy_data=bool(product_description(target["accepted_description"]).database),
            )
        elif action == "hotfix" and (target := reading.hotfix):
            params.update(
                url=f"/lanes/{name}/production/hotfix",
                build=target.build,
                target=target.title,
                hold_revision=release_hold_revision(self["product_id"]),
            )
        elif action == "stop" and reading.can_stop:
            params.update(url=f"/requests/{pending.id}/rollback/cancel", target=version(pending))
        elif action == "retry" and reading.retry_label:
            pending = pending or live
            kind = "release" if release_can_retry(pending) else "rollback"
            params.update(url=f"/requests/{pending.id}/{kind}/retry", target=reading.retry_label)
        else:
            message = "This action is no longer available. Refresh the production lane."
            raise UserError(message)
        return {"type": "ir.actions.client", "tag": "launchplane.recovery", "params": params}
