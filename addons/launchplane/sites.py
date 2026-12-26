from contextlib import closing
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.down_alert import Outcome
from launchplane.guest_backup import GuestBackupError
from launchplane.instance import BACK_SOON
from launchplane.judge import Work
from launchplane.record import Asked
from launchplane.secret_boundary import JsonValue

from . import inventory
from .backup_work import ProductionStorage
from .boundary import process_secrets
from .description import product_description
from .home import describe_backup, fresh_observation, latest_public_checks, observe, production_targets, same_target
from .merges import note_title
from .models import data_health
from .moves import Moves
from .operations import OperationsUnavailable, Reply, call_operation
from .people import is_director
from .production_secrets import worker_settings
from .recovery import (
    SITE_OFFLINE,
    Recovery,
    SiteActions,
    eastern,
    observed_move,
    open_form,
    planned,
    production_version,
    progress,
    version,
)
from .reports import Product
from .requests import MoveRequest, records
from .reviews import ReleaseReview, client_reviews, current_review
from .rollback import signed_in_director


def site_backups(env: api.Environment, number: JsonValue) -> Reply:
    if not is_director(env) or type(number) is not int:
        return Reply(status=403, body=None)
    site = records(env, Product).browse(number)
    site.check_access("read")
    source = ProductionStorage.for_registration(site)
    if not source or not source.attached.guest:
        return Reply(status=200, body=None)
    try:
        with closing(source.attached.connect(process_secrets)) as host:
            guest = host.open_guest_backup()
            if not guest:
                return Reply(status=503, body=None)
            found = sorted(guest.archives(), key=lambda item: item.ctime, reverse=True)
            copies = [
                datetime.fromtimestamp(item.ctime, UTC)
                for item in found
                if item.size > 0 and item.verification and item.verification.state == "ok"
            ]
            location = source.attached.guest.storage
            return Reply(
                status=200,
                body="\n".join(f"{eastern(at, show_date=True)} · {location} · Server backup verified by PBS" for at in copies[:3]),
            )
    except GuestBackupError, OSError:
        return Reply(status=503, body=None)


def backups(site: Product, snapshot: inventory.Snapshot) -> str:
    try:
        answer = call_operation(site.env, "site_backups", {"product": site.ids[0]}, seconds=15)
    except OperationsUnavailable:
        return "Could not check backups."
    if answer.status != HTTPStatus.OK:
        return "Could not check backups."
    if isinstance(answer.body, str):
        return answer.body or "No verified server backup was found."
    result = describe_backup(str(site.backup_binding or ""), snapshot.production_subjects.get(site.ids[0]))
    return f"Server backup · {result['backup']} · Matched the live data" if result["backup"] else ""


def visitor(site: Product) -> str:
    number = site.ids[0]
    target = production_targets(site.env).get(number)
    row = latest_public_checks(site.env, [number]).get(number)
    if not target or not row or not same_target(row, target) or not row.observed:
        return "No current check"
    now = datetime.now(UTC)
    elapsed = now - row.observed.replace(tzinfo=UTC)
    age = (
        f"{max(0, int(elapsed.total_seconds()))}s ago"
        if fresh_observation(row.observed, now)
        else inventory.relative_time(row.observed.replace(tzinfo=UTC), now)
    )
    state = {Outcome.HEALTHY: "Up", Outcome.DOWN: "Down"}.get(Outcome(row.outcome), "Could not verify")
    if not fresh_observation(row.observed, now):
        state = "Check expired"
    kind = "Internal check" if target.address.startswith("host:") else "Checked"
    return f"{state} · {kind} {age}"


def steps(job: MoveRequest) -> str:
    if not planned(job):
        return ""
    start = job["attempt_ids"][:1]
    updates = job.release_pause_observed_at
    sent = [e for e in job["attempt_ids"]["event_ids"] if isinstance(e["saved_action"], dict) and "web_address" in e["saved_action"]]
    opening = next((e["create_date"] for e in reversed(sent) if e["saved_action"].get("to") not in (None, BACK_SOON)), None)
    change = updates or next((e["create_date"] for e in sent if e["saved_action"].get("to") == BACK_SOON), None)
    return "\n".join(
        (
            f"1   Preparation and backup · Started {eastern(start['create_date'])}" if start else "1   Preparing",
            f"2   Update · {eastern(change)}" if isinstance(change, datetime) else "2   Update · Waiting",
            f"3   Opening · {eastern(opening)}" if isinstance(opening, datetime) else "3   Opening · Waiting",
        )
    )


def recovery_values(reading: Recovery) -> dict[str, Any]:
    live, job = reading.live, reading.latest
    line = progress(job, live, reading.confirmed, reading.maintenance) if job else ""
    if reading.maintenance and not (planned(job) and job.release_pause_observed_at):
        line = f"{SITE_OFFLINE} {line}"
    return {
        "site_live": production_version(live) if live and reading.confirmed else "",
        "site_running": live.id if reading.confirmed else False,
        "site_return": reading.rollback.id,
        "site_progress": f"{line} {reading.maintenance_next_step}".strip(),
        "site_steps": steps(job),
        "site_hotfix": bool(reading.hotfix),
        "site_stop": reading.can_stop,
        "site_retry": f"Try {reading.retry_label} again" if reading.retry_label else "",
        "site_details": job.id if line else False,
        "site_requests": reading.maintenance and not job,
    }


class Site(models.Model):
    _inherit = "launchplane.product"

    site_check = fields.Char(compute="_compute_site", groups="base.group_system")
    site_alias = fields.Char(compute="_compute_check", groups="base.group_system")
    site_keys = fields.Text(compute="_compute_check", groups="base.group_system")
    site_director = fields.Boolean(compute="_compute_check", groups="base.group_system")
    site_read = fields.Boolean(compute="_compute_site")
    site_updates = fields.Many2many("launchplane.request", compute="_compute_site")
    site_review = fields.Integer(compute="_compute_site")
    site_decide = fields.Boolean(compute="_compute_site")
    site_live = fields.Char(compute="_compute_site")
    site_progress = fields.Char(compute="_compute_site")
    site_steps = fields.Text(compute="_compute_site")
    site_running = fields.Integer(compute="_compute_site")
    site_return = fields.Integer(compute="_compute_site")
    site_details = fields.Many2one("launchplane.request", compute="_compute_site")
    site_requests = fields.Boolean(compute="_compute_site")
    site_hotfix = fields.Boolean(compute="_compute_site")
    site_stop = fields.Boolean(compute="_compute_site")
    site_retry = fields.Char(compute="_compute_site")
    site_backups = fields.Text(compute="_compute_site")
    site_age = fields.Char(compute="_compute_site")
    site_refresh = fields.Boolean(compute="_compute_site")
    site_pending_key = fields.Boolean(compute="_compute_site")

    def _compute_check(self) -> None:
        for site in self:
            director = bool(request and signed_in_director())
            description = product_description(site["description"])
            site.site_director = director
            site.site_alias = f"https://{description.production_alias}" if description.production_alias else False
            keys: list[str] = []
            if director and (odoo := description.odoo):
                for key in sorted(odoo.production_key_names):
                    service = odoo.production_destinations.get(key)
                    usage = service.endpoint.hostname if service and service.endpoint else ""
                    if odoo.production_jobs and key in odoo.production_jobs.settings.values():
                        usage = usage or "Scheduled jobs"
                    keys.append(f"{key} · {usage}" if usage else key)
            site.site_keys = "\n".join(keys)

    @api.depends_context("site_reading", "uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_site(self) -> None:
        computed = self.env.registry.field_computed[self._fields["site_read"]]  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        for site in self:
            values: dict[str, Any] = {field.name: False for field in computed}  # pyright: ignore[reportUnknownVariableType]
            director = bool(request and signed_in_director())
            product = cast(Product, site)
            if director and site.id:
                values["site_check"] = visitor(product)
            if site.id and self.env.context.get("site_reading") == site.id:  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
                values.update(site._activity())
                try:
                    snapshot = inventory.read_snapshot(self.env)
                    if director:
                        values.update(site._director_reading(product, snapshot))
                    else:
                        check = observe(snapshot).checks.get((site.ids[0], "production"))
                        if check and check.serving and fresh_observation(check.at, datetime.now(UTC)):
                            live = observed_move(records(self.env, MoveRequest), product, "production", check)
                            if live and isinstance(live.ended_at, datetime):
                                values.update(
                                    site_running=live.id,
                                    site_live=f"{live['site_title']} · since {eastern(live.ended_at, show_date=True)}",
                                )
                except inventory.InventoryUnavailable:
                    values["site_progress"] = "Could not check which version is running."
            site.update(values)

    def _director_reading(self, product: Product, snapshot: inventory.Snapshot) -> dict[str, Any]:
        reading = cast(SiteActions, self)._production()._recovery()  # pyright: ignore[reportPrivateUsage]
        result = recovery_values(reading)
        if reading.maintenance or reading.down:
            result["site_check"] = "Back soon" if reading.maintenance else "Not answering"
        elif result["site_steps"] and not reading.confirmed:
            result["site_check"] = "Checking"
        result["site_backups"] = backups(product, snapshot)
        result["site_age"] = data_health(product, snapshot)[self.ids[0]].backup_age
        result["site_refresh"] = bool(product_description(self["description"]).database)
        if self.site_keys:
            pending = worker_settings(self.env, str(self["name"]), "pending").body
            result["site_pending_key"] = isinstance(pending, dict) and pending.get("pending") is True
        return result

    def _activity(self) -> dict[str, Any]:
        histories = records(self.env, MoveRequest)
        rows = histories.search(
            [("product_id", "=", self.id), ("lane", "=", "production"), ("work", "=", Work.MOVE)], order="id desc", limit=20
        )
        review = current_review(records(self.env, ReleaseReview).sudo(), self, self["client_id"])
        waiting = histories.browse()
        decide = False
        if review and not review.decision:
            waiting = histories.search([("id", "=", review["testing_id"].id)])
            decide = self["client_id"] == self.env.user["partner_id"] and review in client_reviews(self.env)
        return {"site_updates": waiting | rows, "site_review": waiting.id, "site_decide": decide, "site_read": True}

    def action_refresh(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        response = Moves._admit(Asked(product=str(self["name"]), lane="testing", work=Work.REFRESH))  # pyright: ignore[reportPrivateUsage]
        data = response.get_json()
        if response.status_code != HTTPStatus.ACCEPTED:
            raise UserError(data["error"])
        return open_form("launchplane.request", data["id"], "Refresh practice copy")

    def action_details(self) -> dict[str, Any]:
        self.ensure_one()
        if job := self["site_details"]:
            return open_form("launchplane.request", job.ids[0], "Update details")
        return {
            "type": "ir.actions.act_window",
            "name": "Updates",
            "res_model": "launchplane.request",
            "views": [(False, "list"), (False, "form")],
            "domain": [("product_id", "=", self.id), ("lane", "=", "production")],
        }


class SiteUpdate(models.Model):
    _inherit = "launchplane.request"

    site_title = fields.Char(compute="_compute_title")
    site_when = fields.Datetime(compute="_compute_title")
    site_state = fields.Char(compute="_compute_title")

    def _compute_title(self) -> None:
        for row in self:
            job = cast(MoveRequest, row)
            row.site_when = row["ended_at"] or row["create_date"]
            title = version(job.sudo()) if request and signed_in_director() else note_title(str(job.release_changes or ""))
            row.site_title = (f"Return to {title}" if title and row["rollback_to_id"] else title) or "Site update"
            row.site_state = "For approval" if job.lane == "testing" else str(job.stands).capitalize()

    def action_back(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        return self["product_id"]._recovery_dialog("rollback", self.id)

    def action_see_copy(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        return {"type": "ir.actions.act_url", "url": self["product_id"]["testing_address"], "target": "new"}

    def action_review(self) -> dict[str, Any]:
        self.ensure_one()
        review = client_reviews(self.env).filtered_domain([("testing_id", "=", self.id)])[:1]
        if not review or review.decision or not review._is_current():  # pyright: ignore[reportPrivateUsage]
            message = "This update is no longer waiting for a decision."
            raise UserError(message)
        return {"type": "ir.actions.act_url", "url": f"/release-reviews#review-{review.id}", "target": "self"}
