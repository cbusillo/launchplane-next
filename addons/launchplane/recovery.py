from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from launchplane.instance import InstanceState
from launchplane.record import RELEASE_HELD, Refused, Stands

from . import inventory
from .controllers import current
from .home import CHECK_FRESHNESS, LaneCheck, address_down, observe, release_title
from .release_reviews import completed
from .reports import LIVE, Product
from .requests import MoveRequest, records
from .rollback import signed_in_director
from .store import RequestStore

ACTIVE = (Stands.WAITING, Stands.WORKING)
EASTERN = ZoneInfo("America/New_York")


def eastern(value: datetime, *, date: bool = False) -> str:
    local = value.replace(tzinfo=UTC).astimezone(EASTERN)
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{local:%b} {local.day}, {clock} ET" if date else f"{clock} ET"


def version(row: MoveRequest) -> str:
    source = row["rollback_to_id"] or row
    review = source["release_review_id"]
    if review.temporary_hotfix:
        source = review["testing_id"]
    title = release_title(source)
    return title or str(row.build).rsplit(":", 1)[-1][:12]


def production_version(row: MoveRequest) -> str:
    if isinstance(row.ended_at, datetime):
        return f"{version(row)}, since {eastern(row.ended_at, date=True)}"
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
            if row.build == active.build:
                return row
    return model.browse()


def available_targets(live: MoveRequest, tested: MoveRequest) -> tuple[MoveRequest, MoveRequest]:
    rollback = hotfix = live.browse()
    if not live:
        return rollback, hotfix
    with suppress(Refused):
        if not RequestStore.settings_origin(live)["rollback_to_id"]:
            rollback = RequestStore.rollback_target(live)
    if tested and tested.build != live.build and live["product_id"].production_use == LIVE:
        with suppress(Refused):
            RequestStore.checked_acceptance(live)
            hotfix = tested
    return rollback, hotfix


def progress(row: MoveRequest, live: MoveRequest, confirmed_at: datetime | None, maintenance: bool) -> str:
    action, ongoing = ("Rollback", "Rolling back") if row["rollback_to_id"] else ("Hotfix", "Starting hotfix")
    target = version(row)
    if row.stands in ACTIVE:
        if isinstance(row.cancel_asked_at, datetime) and not row.cancel_refused:
            return f"Asked to stop at {eastern(row.cancel_asked_at)}. The rollback has not stopped yet."
        if row.wait_reason == RELEASE_HELD:
            return f"{action} to {target} is on hold. Other releases stay on hold."
        attempt = row["attempt_ids"][-1:]
        if row.stands == Stands.WORKING and attempt:
            return f"{ongoing} to {target}. Started {eastern(attempt['create_date'])}."
        return f"{action} to {target} is waiting to start."
    if row.stands == Stands.CANCELLED:
        return f"{action} to {target} stopped."
    if row.stands == Stands.FAILED:
        next_step = (
            "The back soon page is up. Check the request before trying again."
            if maintenance
            else "Check the build in Testing before retrying, or test a fix and start a hotfix."
        )
        return f"{action} to {target} failed. {next_step}"
    if row.stands == Stands.DONE and live.ids == row.ids and not confirmed_at:
        return f"{action} to {target} finished. The site has not answered its check."
    return ""


@dataclass(frozen=True)
class Recovery:
    live: MoveRequest
    rollback: MoveRequest
    hotfix: MoveRequest
    pending: MoveRequest
    latest: MoveRequest
    confirmed: datetime | None
    down: bool
    maintenance: bool

    @property
    def can_stop(self) -> bool:
        return bool(self.pending["rollback_to_id"] and not self.pending.cancel_asked_at)

    @property
    def refresh(self) -> bool:
        if self.pending:
            return True
        finish = self.latest.ended_at
        return (
            self.live.ids == self.latest.ids
            and self.latest.stands == Stands.DONE
            and self.confirmed is None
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

    def _recovery(self) -> Recovery:
        product = self["product_id"].sudo()
        model = records(self.env(su=True), MoveRequest)
        snapshot = inventory.read_snapshot(self.env)
        observed = observe(snapshot)
        production = observed.checks.get((product.id, "production"))
        testing = observed.checks.get((product.id, "testing"))
        live = observed_move(model, product, "production", production)
        tested = observed_move(model, product, "testing", testing if testing and testing.serving else None)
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
        rollback, hotfix = available_targets(live, tested) if not pending else (model.browse(), model.browse())
        fresh = production if production and datetime.now(UTC) - production.at < CHECK_FRESHNESS else None
        return Recovery(
            live,
            rollback,
            hotfix,
            pending,
            latest,
            fresh.at if fresh and fresh.serving and live else None,
            address_down(fresh),
            bool(fresh and fresh.address and fresh.address.shows_back_soon_page),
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
                recovered = confirmed is not None and latest.ids == live.ids and latest.stands == Stands.DONE
                health = ""
                if recovered and confirmed:
                    health = f"Back online. Checked at {eastern(confirmed)}."
                elif reading.maintenance:
                    health = "Visitors are seeing the back soon page."
                elif reading.down:
                    health = "Down. The site is not answering."
                line = progress(latest, live, reading.confirmed, reading.maintenance) if latest else ""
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
                    recovery_refresh=reading.refresh,
                    recovery_open_testing=bool(latest.stands == Stands.FAILED and not reading.maintenance),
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
            params.update(url=f"/lanes/{name}/production/rollback", number=live.id, target=version(target))
        elif action == "hotfix" and (target := reading.hotfix):
            params.update(url=f"/lanes/{name}/production/hotfix", build=target.build, target=version(target))
        elif action == "stop" and reading.can_stop:
            params.update(url=f"/requests/{pending.id}/rollback/cancel", target=version(pending))
        else:
            raise UserError("This action is no longer available. Refresh the production lane.")
        return {"type": "ir.actions.client", "tag": "launchplane.recovery", "params": params}
