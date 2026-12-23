from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from launchplane.down_alert import eastern_time
from launchplane.instance import InstanceState
from launchplane.judge import Work
from launchplane.record import RELEASE_HELD, Refused, Stands
from launchplane.steps import Outcome

from . import inventory
from .backup_work import failed_to_reopen
from .controllers import current
from .description import product_description
from .home import LaneCheck, address_down, fresh_observation, observe, release_title, request_problem
from .release_reviews import completed
from .reports import LIVE, Product, release_hold_revision
from .requests import MoveRequest, records
from .rollback import signed_in_director
from .store import RequestStore

ACTIVE = (Stands.WAITING, Stands.WORKING)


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
        return f"{version(row)}, since {eastern(row.ended_at, show_date=True)}"
    return version(row)


def observed_move(model: MoveRequest, product: Product, lane: str, check: LaneCheck | None) -> MoveRequest:
    active = check.active if check else None
    if (
        active
        and (active.product, active.lane) == (product.name, lane)
        and active.state == InstanceState.RUNNING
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
        if not live["product_id"].releases_held and not RequestStore.settings_origin(live)["rollback_to_id"]:
            rollback = RequestStore.rollback_target(live)
    if tested and tested.build != live.build and live["product_id"].production_use == LIVE:
        with suppress(Refused):
            RequestStore.checked_acceptance(live)
            hotfix = tested
    return rollback, hotfix


def check_failed(row: MoveRequest) -> bool:
    answer: dict[str, Any] = row["answer"] or {}
    return row.stands == Stands.FAILED and answer.get("outcome") == Outcome.CHECK_FAILED


def waiting_line(row: MoveRequest, action: str, ongoing: str, target: str) -> str:
    if isinstance(row.cancel_asked_at, datetime) and not row.cancel_refused:
        return f"Asked to stop at {eastern(row.cancel_asked_at)}. The {action.lower()} has not stopped yet."
    attempt = row["attempt_ids"][-1:]
    if row.stands == Stands.WORKING and attempt and not attempt.ended_at and not row.overdue and not row.needs_operator:
        return f"{ongoing} to {target}. Started {eastern(attempt['create_date'])}."
    if row.error == RELEASE_HELD:
        return f"{action} to {target} is on hold."
    if row.error or row.needs_operator or row.overdue:
        reason = request_problem("Waiting", row).reason.replace("The lane worker", "Launchplane")
        return f"{action} to {target} is waiting. {reason}"
    return f"{action} to {target} is waiting to start."


def progress(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, maintenance: bool) -> str:
    action, ongoing = ("Rollback", "Rolling back") if row["rollback_to_id"] else ("Hotfix", "Starting hotfix")
    target = version(row)
    if maintenance and failed_to_reopen(row) and not row["rollback_to_id"]:
        return f"""The hotfix "{target}" failed, and the earlier build could not serve today's data."""
    if row.stands in ACTIVE:
        if row["rollback_to_id"] and row.needs_operator and maintenance:
            description = product_description(row["accepted_description"])
            next_step = (
                "Cancel rollback to let Launchplane try the previous bot once more."
                if description.single_instance and not row.cancel_asked_at
                else "Open the request to see why production could not reopen."
            )
            return f"Rollback to {target} needs attention. {next_step}"
        return waiting_line(row, action, ongoing, target)
    if row.stands == Stands.CANCELLED:
        return f"{action} to {target} stopped."
    if row.stands == Stands.FAILED:
        if row["rollback_to_id"]:
            return rollback_failure(row, live, target, confirmed_at, maintenance)
        reason = request_problem("Release failed", row).reason if row.error else ""
        if check_failed(row) and not maintenance:
            next_step = "Check the build in Testing before retrying, or test a fix and start a hotfix."
        else:
            next_step = "Open the request before trying again."
        return f"{action} to {target} failed. {reason + ' ' if reason else ''}{next_step}"
    if row.stands == Stands.DONE and live.ids == row.ids and not confirmed_at:
        return f"{action} to {target} finished. The site has not answered its check."
    return ""


def rollback_failure(row: MoveRequest, live: MoveRequest, target: str, confirmed_at: datetime | None, maintenance: bool) -> str:
    if maintenance:
        next_step = "Open the request to see why production could not reopen."
    elif confirmed_at and live.ids == row["rollback_of_id"].ids:
        next_step = f"{version(live)} is serving. Test a fix before starting a hotfix."
    else:
        next_step = "Production could not be confirmed. Open the request before trying again."
    return f"Rollback to {target} failed. {next_step}"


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
    needs_tested_hotfix: bool

    @property
    def can_stop(self) -> bool:
        return bool(self.pending["rollback_to_id"] and not self.pending.cancel_asked_at)

    @property
    def recently_finished(self) -> bool:
        finish = self.latest.ended_at
        return (
            self.live.ids == self.latest.ids
            and self.latest.stands == Stands.DONE
            and isinstance(finish, datetime)
            and datetime.now(UTC) - finish.replace(tzinfo=UTC) < timedelta(minutes=2)
        )


class LaneRecovery(models.Model):
    _inherit = "launchplane.lane"

    recovery_can_rollback = fields.Boolean(compute="_compute_recovery")
    recovery_can_hotfix = fields.Boolean(compute="_compute_recovery")
    recovery_can_stop = fields.Boolean(compute="_compute_recovery")
    recovery_live = fields.Char(compute="_compute_recovery")
    recovery_health = fields.Char(compute="_compute_recovery")
    recovery_health_good = fields.Boolean(compute="_compute_recovery")
    recovery_progress = fields.Char(compute="_compute_recovery")
    recovery_request_id = fields.Many2one("launchplane.request", compute="_compute_recovery")
    recovery_live_id = fields.Many2one("launchplane.request", compute="_compute_recovery")
    recovery_refresh = fields.Boolean(compute="_compute_recovery")
    recovery_open_testing = fields.Boolean(compute="_compute_recovery")
    recovery_held = fields.Boolean(compute="_compute_recovery")

    def _recovery(self) -> Recovery:
        product = self["product_id"].sudo()
        model = records(self.env(su=True), MoveRequest)
        snapshot = inventory.read_snapshot(self.env)
        observed = observe(snapshot)
        production = observed.checks.get((product.id, "production"))
        testing = observed.checks.get((product.id, "testing"))
        live = observed_move(model, product, "production", production)
        tested = hotfix_target(model, product, testing)
        domain = fields.Domain(
            [
                ("product_id", "=", product.id),
                ("lane", "=", "production"),
                "|",
                ("rollback_to_id", "!=", False),
                ("release_review_id.temporary_hotfix", "=", True),
            ]
        )
        pending = model.search(domain & fields.Domain("stands", "in", ACTIVE), order="id desc", limit=1)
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
        closed = maintenance and product.production_use == LIVE and failed_to_reopen(latest)
        if closed:
            previous = latest["rollback_of_id"] or latest["release_review_id"]["baseline_id"]
            hotfix = tested if tested and tested.build not in (latest.build, previous.build) else None
        return Recovery(
            live,
            rollback,
            hotfix,
            pending,
            latest,
            fresh.at if fresh and fresh.serving and live else None,
            address_down(fresh),
            maintenance,
            bool(closed and hotfix is None),
        )

    def _compute_recovery(self) -> None:
        for lane in self:
            values: dict[str, Any] = dict.fromkeys(
                (
                    "recovery_live",
                    "recovery_health",
                    "recovery_health_good",
                    "recovery_progress",
                    "recovery_request_id",
                    "recovery_live_id",
                    "recovery_can_rollback",
                    "recovery_can_hotfix",
                    "recovery_can_stop",
                    "recovery_refresh",
                    "recovery_open_testing",
                    "recovery_held",
                ),
                False,
            )
            if request and signed_in_director() and lane["lane"] == "production" and lane["product_id"]:
                reading = lane._recovery()
                live, latest = reading.live, reading.latest
                confirmed = reading.confirmed
                route = "The build on production could not be confirmed."
                if live:
                    label = "Live now" if confirmed else "On production"
                    route = f"{label}: {production_version(live)}"
                recovered = bool(confirmed and reading.recently_finished)
                health = ""
                if recovered and confirmed:
                    health = f"Back online. Checked at {eastern(confirmed)}."
                elif reading.maintenance:
                    health = "Visitors are seeing the back soon page."
                elif reading.down:
                    health = "Down. The site is not answering."
                line = progress(latest, live, reading.confirmed, reading.maintenance) if latest else ""
                if reading.needs_tested_hotfix:
                    line += " No tested fix is ready. Put a fix on Testing and let it pass its checks."
                values.update(
                    recovery_live=route,
                    recovery_health=health,
                    recovery_health_good=bool(recovered),
                    recovery_live_id=live.id,
                    recovery_progress=line,
                    recovery_request_id=latest.id if line else False,
                    recovery_can_rollback=bool(reading.rollback),
                    recovery_can_hotfix=bool(reading.hotfix),
                    recovery_can_stop=reading.can_stop,
                    recovery_refresh=bool(
                        reading.pending or reading.needs_tested_hotfix or (reading.recently_finished and not confirmed)
                    ),
                    recovery_open_testing=reading.needs_tested_hotfix
                    or bool(check_failed(latest) and not latest["rollback_to_id"] and not reading.maintenance),
                    recovery_held=lane["product_id"].releases_held,
                )
            lane.update(values)

    def _check_director_lane(self) -> None:
        self.ensure_one()
        self.check_access("read")
        if not request or not signed_in_director() or self["lane"] != "production" or not self["product_id"]:
            raise AccessError("Only the signed-in Director can change production.")

    def action_recovery_testing(self) -> dict[str, Any]:
        self._check_director_lane()
        lane = self.search([("product_id", "=", self["product_id"].id), ("lane", "=", "testing")], limit=1)
        if not lane:
            raise UserError("Open Lanes to check Testing. Its status is unavailable.")
        return {
            "type": "ir.actions.act_window",
            "name": "Testing",
            "res_model": "launchplane.lane",
            "res_id": lane.id,
            "views": [(False, "form")],
        }

    def action_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("rollback")

    def action_hotfix(self) -> dict[str, Any]:
        return self._recovery_dialog("hotfix")

    def action_cancel_rollback(self) -> dict[str, Any]:
        return self._recovery_dialog("stop")

    def _recovery_dialog(self, action: Literal["rollback", "hotfix", "stop"]) -> dict[str, Any]:
        self._check_director_lane()
        reading = self._recovery()
        live, pending = reading.live, reading.pending
        name = str(self["product"])
        params: dict[str, Any] = {"csrf": current.csrf_token(), "decision": action, "live": version(live) if live else ""}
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
                back_soon=reading.maintenance,
                hold_revision=release_hold_revision(self["product_id"]),
            )
        elif action == "stop" and reading.can_stop:
            params.update(url=f"/requests/{pending.id}/rollback/cancel", target=version(pending))
        else:
            raise UserError("This action is no longer available. Refresh the production lane.")
        return {"type": "ir.actions.client", "tag": "launchplane.recovery", "params": params}
