import json
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.http import request

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import Outcome
from launchplane.guest_backup import GuestBackupError
from launchplane.instance import TEST_COPY_ONLY, is_test_copy
from launchplane.judge import Work
from launchplane.record import Asked, Stands
from launchplane.restart import Restart
from launchplane.secret_boundary import JsonValue

from . import inventory, recovery
from .backup_work import ProductionStorage, production_backup_host
from .boundary import process_secrets
from .decisions import is_director_session
from .description import product_description
from .holds import product_holds
from .home import (
    NEEDS_YOU,
    SHOWS_BACK_SOON,
    HomeProduct,
    copied_at,
    describe_backup,
    fresh_observation,
    latest_public_checks,
    observe,
    production_targets,
    release_title,
    same_target,
    second_name_problem,
)
from .hosts import HostRecord, default_host_record
from .merges import note_title
from .models import data_health
from .moves import Moves, cancel_request
from .operations import OperationsUnavailable, Reply, call_operation
from .people import is_director, who_is_needed
from .production_secrets import worker_settings
from .release_box import failed_build, is_going
from .release_reviews import bullets
from .release_start import RELEASE_LANES, is_unchanged, read_release
from .reports import LIVE, Product
from .requests import LaneRegistration, MoveRequest, records
from .reviews import ReleaseReview, client_reviews, current_review
from .rollback import signed_in_director

BACKUP_OVERDUE = timedelta(days=2)


# The same rule as the bar's: a question about a version Testing no longer runs has ended. An urgent fix is live already.
def actionable(review: ReleaseReview) -> bool:
    return bool(review and not review.decision and (review.temporary_hotfix or is_unchanged(review)))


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
            finished = [archive for archive in guest.archives() if archive.size > 0]
            newest = max(finished, key=lambda archive: archive.ctime, default=None)
            if not newest:
                return Reply(status=200, body={})
            failed = bool(newest.verification and newest.verification.state == "failed")
            return Reply(status=200, body={"at": newest.ctime, "failed": failed})
    except GuestBackupError, OSError:
        return Reply(status=503, body=None)


# The site's page and Home both say this. None means the site has no server of its own to ask.
def read_guest_backup(site: Product) -> dict[str, str] | None:
    unknown = {"backup_status": "Backup unread", "backup_reason": "Backup unknown"}
    try:
        answer = call_operation(site.env, "site_backups", {"product": site.ids[0]}, seconds=15)
    except OperationsUnavailable:
        return unknown
    if answer.status != HTTPStatus.OK:
        return unknown
    if not isinstance(answer.body, dict):
        return None
    at = answer.body.get("at")
    if not isinstance(at, int):
        return {"backup_status": "Backup overdue", "backup_reason": "No backup"}
    taken = datetime.fromtimestamp(at, UTC)
    clock = recovery.eastern(taken).removesuffix(" ET")
    when = clock if " at " in clock else f"today at {clock}"
    if answer.body.get("failed"):
        return {"backup_status": "Backup overdue", "backup_reason": f"Backup {when} failed its check"}
    if datetime.now(UTC) - taken > BACKUP_OVERDUE:
        return {"backup_status": "Backup overdue", "backup_reason": f"Last backup {when}"}
    return {"backup_status": "", "backup_reason": f"Backed up {when}"}


def last_backup(site: Product, snapshot: inventory.Snapshot | None) -> str:
    if guest := read_guest_backup(site):
        return guest["backup_reason"]
    if not site.backup_binding:
        return ""
    result = describe_backup(str(site.backup_binding), snapshot.production_subjects.get(site.ids[0]) if snapshot else None)
    if not result["backup"]:
        return result.get("backup_reason") or result["backup_status"]
    return f"{'Last backup' if result['backup_status'] else 'Backed up'} {result['backup']}"


def describe_update(release: dict[str, Any]) -> str:
    if not release.get("run"):
        return str(release["blocked"])
    return bullets(str(release["changes"]))


def recovery_values(reading: recovery.Recovery) -> dict[str, Any]:
    live, job = reading.live, reading.latest
    # A server read just before the site closed still found the old version running.
    closed = job.stands in recovery.ACTIVE and job.release_pause_observed_at
    confirmed = reading.confirmed and not closed
    line = recovery.progress(job, live, reading.confirmed, reading.maintenance) if job else ""
    under_way = recovery.planned(job) or (job.work == Work.RESTART and recovery.restart_state(job) == "running")
    if reading.maintenance and not (under_way and job.release_pause_observed_at):
        line = f"{recovery.SITE_OFFLINE} {line}"
    return {
        "site_live": recovery.version_date(live) if live and confirmed else "",
        "site_running": live.id if confirmed else False,
        "site_return": reading.rollback.id,
        "site_progress": f"{line} {reading.maintenance_next_step}".strip(),
        "site_hotfix": bool(reading.hotfix) and not reading.again,
        "site_hotfix_again": bool(reading.again),
        "site_testing": reading.open_testing
        or (recovery.check_failed(job) and not job["rollback_to_id"] and not reading.maintenance),
        "site_stop": reading.can_stop,
        "site_retry": bool(reading.retry_label),
        "site_details": job.id if line else False,
        "site_requests": reading.maintenance and not job,
    }


class Site(models.Model):
    _inherit = "launchplane.product"

    site_check = fields.Char(compute="_compute_check", groups="base.group_system")
    site_now = fields.Char(compute="_compute_site", groups="base.group_system")
    site_unread = fields.Char(compute="_compute_check", groups="base.group_system")
    site_hold = fields.Char(compute="_compute_hold", groups="base.group_system")
    site_testing_hold = fields.Char(compute="_compute_hold", groups="base.group_system")
    site_update = fields.Text(compute="_compute_update", groups="base.group_system")
    site_update_seen = fields.Text(compute="_compute_update", groups="base.group_system")
    site_update_again = fields.Boolean(compute="_compute_update", groups="base.group_system")
    site_update_left = fields.Boolean(compute="_compute_update", groups="base.group_system")
    site_update_request = fields.Integer(compute="_compute_update", groups="base.group_system")
    site_update_check = fields.Boolean(compute="_compute_update", groups="base.group_system")
    site_alias = fields.Char(compute="_compute_check", groups="base.group_system")
    site_alias_problem = fields.Char(compute="_compute_check", groups="base.group_system")
    site_keys = fields.Text(compute="_compute_check", groups="base.group_system")
    site_director = fields.Boolean(compute="_compute_check", groups="base.group_system")
    site_can_restart = fields.Boolean(compute="_compute_check", groups="base.group_system")
    site_restart = fields.Char(compute="_compute_check", groups="base.group_system")
    site_restart_state = fields.Char(compute="_compute_check", groups="base.group_system")
    site_read = fields.Boolean(compute="_compute_site")
    site_updates = fields.Many2many("launchplane.request", compute="_compute_site")
    site_has_states = fields.Boolean(compute="_compute_site")
    site_review = fields.Integer(compute="_compute_site")
    site_work = fields.Char(compute="_compute_site")
    site_decide = fields.Boolean(compute="_compute_site")
    site_live = fields.Char(compute="_compute_site")
    site_progress = fields.Char(compute="_compute_site")
    site_running = fields.Integer(compute="_compute_site")
    site_return = fields.Integer(compute="_compute_site")
    site_details = fields.Many2one("launchplane.request", compute="_compute_site")
    site_requests = fields.Boolean(compute="_compute_site")
    site_testing = fields.Boolean(compute="_compute_site")
    site_hotfix = fields.Boolean(compute="_compute_site")
    site_hotfix_again = fields.Boolean(compute="_compute_site")
    site_stop = fields.Boolean(compute="_compute_site")
    site_retry = fields.Boolean(compute="_compute_site")
    site_backup = fields.Char(compute="_compute_site")
    site_age = fields.Char(compute="_compute_site")
    site_refresh = fields.Boolean(compute="_compute_site")
    site_pending_key = fields.Boolean(compute="_compute_site")

    def _compute_hold(self) -> None:
        holds = product_holds(cast(Product, self))
        for site in self:
            texts = holds[site.ids[0]] if site.ids else {}
            site.site_hold, site.site_testing_hold = texts.get("production"), texts.get("testing")

    def _compute_check(self) -> None:
        for site in self:
            director = bool(request and signed_in_director())
            description = product_description(site["description"])
            site.site_director = director
            site.site_check = site._last_check() if director and site.id else False
            site.site_unread = False
            site.site_alias_problem = site._alias_problem() if director and site.id else False
            site.site_alias = f"https://{description.production_alias}" if description.production_alias else False
            keys: list[str] = []
            for key in sorted(description.private_names) if director else ():
                usage = ""
                if odoo := description.odoo:
                    service = odoo.production_destinations.get(key)
                    usage = service.endpoint.hostname if service and service.endpoint else ""
                    if odoo.production_jobs and key in odoo.production_jobs.settings.values():
                        usage = usage or "Scheduled jobs"
                keys.append(f"{key} · {usage}" if usage else key)
            site.site_keys = "\n".join(keys)
            product = cast(Product, site)
            site.site_can_restart = bool(
                director and product.production_use == LIVE and description.odoo and production_backup_host(product)
            )
            restarted = site._last_restart() if site.site_can_restart else None
            site.site_restart = recovery.restart_line(restarted) if restarted else False
            site.site_restart_state = recovery.restart_state(restarted) if restarted else False

    def _alias_problem(self) -> str:
        number = self.ids[0]
        row = latest_public_checks(self.env, [number]).get(number)
        problem = second_name_problem(row, production_targets(self.env).get(number), copied_at(self.env) or datetime.now(UTC))
        name, _, reason = problem.partition(": ")
        return f"{name} isn't working. {reason}." if problem else ""

    def _last_check(self) -> str:
        number = self.ids[0]
        target = production_targets(self.env).get(number)
        row = latest_public_checks(self.env, [number]).get(number)
        if self["name"] == CONTROL_PRODUCT and not is_test_copy():
            return "Up"
        if not target or not row or not same_target(row, target) or not row.observed:
            return "Not checked"
        at = recovery.eastern(row.observed).removesuffix(" ET")
        if not fresh_observation(row.observed, copied_at(self.env) or datetime.now(UTC)):
            return f"Checks stopped at {at}"
        restarted = self._last_restart().ended_at
        if isinstance(restarted, datetime) and row.observed < restarted:
            return "Checking…"
        known = {SHOWS_BACK_SOON: "Back soon", NEEDS_YOU: "Needs you"}
        state = {Outcome.HEALTHY: "Up", Outcome.DOWN: "Down"}.get(Outcome(row.outcome)) or known.get(str(row.reason), "Can't tell")
        return f"{state} · Checked {at}"

    # Only for sites with a server of their own. The main server's report comes with the site's other facts.
    @api.model
    @api.readonly
    def home_backups(self, number: int) -> dict[int, dict[str, str]]:
        host = records(self.env, HostRecord).browse(number)
        if not is_director_session(self.env) or host == default_host_record(self.env):
            return {}
        lanes = records(self.env, LaneRegistration).search([("host_id", "=", host.id), ("name", "=", "production")])
        live = records(self.env, Product).search(
            [("production_use", "=", LIVE), "|", ("host_id", "=", host.id), ("id", "in", lanes["product_id"].ids)]
        )
        backups = {site.ids[0]: read_guest_backup(site) for site in live if production_backup_host(site) == host}
        return {site: backup | {"backup_reason": f"{backup['backup_reason']}."} for site, backup in backups.items() if backup}

    def _last_restart(self) -> MoveRequest:
        return records(self.env, MoveRequest).search(
            [("product_id", "=", self.id), ("work", "=", Work.RESTART)], order="id desc", limit=1
        )

    @api.depends_context("site_reading", "uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_site(self) -> None:
        computed = self.env.registry.field_computed[self._fields["site_read"]]  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        for site in self:
            values: dict[str, Any] = {field.name: False for field in computed}  # pyright: ignore[reportUnknownVariableType]
            director = bool(request and signed_in_director())
            product = cast(Product, site)
            if site.id and self.env.context.get("site_reading") == site.id:  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
                values.update(site._activity())
                snapshot = None
                with suppress(inventory.InventoryUnavailable):
                    snapshot = inventory.read_snapshot(self.env)
                    if director:
                        values.update(site._director_reading(product, snapshot))
                    else:
                        values.update(site._visible_version(product, snapshot))
                if not values["site_progress"] and not values["site_live"]:
                    values["site_progress"] = TEST_COPY_ONLY if is_test_copy() else recovery.LIVE_UNKNOWN
                # A copy can't ask the backup server, so it doesn't call the backup unknown.
                if director and not is_test_copy():
                    values["site_backup"] = last_backup(product, snapshot)
                shown = [number for number in (values["site_running"], values["site_return"]) if number]
                values["site_updates"] |= records(self.env, MoveRequest).browse(shown)
            site.update(values)
            site.site_has_states = any(row["site_state"] for row in site["site_updates"])

    @api.depends_context("site_update_reading", "uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_update(self) -> None:
        for site in self:
            director = bool(request and signed_in_director())
            site.site_update = "Checking for a new version…" if director else False
            site.site_update_seen = site.site_update_again = site.site_update_left = site.site_update_request = (
                site.site_update_check
            ) = False
            if director and self.env.context.get("site_update_reading") == site.id:  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
                product = records(self.env, Product).browse(site.ids)
                release = read_release(product)
                site.site_update_again = bool(release.get("run") and release["build"] == failed_build(product))
                site.site_update_left = bool(release.get("left"))
                site.site_update = describe_update(release)
                site.site_update_seen = release.get("seen")
                site.site_update_request = release.get("request_id")
                site.site_update_check = bool(release.get("check"))

    def _visible_version(self, product: Product, snapshot: inventory.Snapshot) -> dict[str, Any]:
        check = observe(snapshot).checks.get((self.ids[0], "production"))
        if check and check.serving and fresh_observation(check.at, datetime.now(UTC)):
            live = recovery.observed_move(records(self.env, MoveRequest), product, "production", check)
            if live and isinstance(live.ended_at, datetime):
                return {
                    "site_running": live.id,
                    "site_live": recovery.version_date(live.sudo()),
                }
        return {}

    def _director_reading(self, product: Product, snapshot: inventory.Snapshot) -> dict[str, Any]:
        reading = cast(recovery.SiteActions, self)._production()._recovery()  # pyright: ignore[reportPrivateUsage]
        result = recovery_values(reading)
        if reading.maintenance or reading.down:
            result["site_now"] = "Back soon" if reading.maintenance else "Not answering"
        elif recovery.planned(reading.latest):
            result["site_now"] = "Updating"
        if recovery.is_bot(product):
            result["site_progress"] = result["site_progress"].replace(recovery.SITE_OFFLINE, recovery.BOT_OFFLINE)
        result["site_age"] = data_health(product, snapshot)[self.ids[0]].backup_age
        result["site_refresh"] = bool(product_description(self["description"]).database)
        if self.site_keys:
            pending = worker_settings(self.env, str(self["name"]), "pending").body
            result["site_pending_key"] = isinstance(pending, dict) and pending.get("pending") is True
        return result

    def _activity(self) -> dict[str, Any]:
        histories = records(self.env, MoveRequest)
        shown = [Work.MOVE, Work.RESTART] if request and signed_in_director() else [Work.MOVE]
        rows = histories.search(
            [("product_id", "=", self.id), ("lane", "=", "production"), ("work", "in", shown)],
            order="id desc",
            limit=20,
        )
        review = current_review(records(self.env, ReleaseReview).sudo(), self, self["client_id"])
        waiting = histories.browse()
        decide = False
        if actionable(review):
            waiting = histories.search([("id", "=", review["testing_id"].id)])
            decide = self["client_id"] == self.env.user["partner_id"] and review in client_reviews(self.env)
        newest = histories.search([("product_id", "=", self.id), ("lane", "in", RELEASE_LANES)], order="id desc", limit=1)
        return {
            "site_updates": waiting | rows,
            "site_review": waiting.id,
            "site_decide": decide,
            "site_work": f"{newest.id}/{newest.stands}",
            "site_read": True,
        }

    def action_check_again(self) -> dict[str, Any]:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        release = read_release(records(self.env, Product).browse(self.ids))
        if not release.get("check"):
            raise UserError(describe_update(release))
        return self._ask_testing(Work.CHECK, "Check", release["check"])

    def action_refresh(self) -> dict[str, Any]:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return self._ask_testing(Work.REFRESH, "Refresh")

    def _ask_testing(self, work: Work, title: str, build: str | None = None) -> dict[str, Any]:
        # noinspection PyProtectedMember
        response = Moves._admit(Asked(product=str(self["name"]), lane="testing", work=work, build=build))  # pyright: ignore[reportPrivateUsage]
        data = response.get_json()
        if response.status_code != HTTPStatus.ACCEPTED:
            raise UserError(data["error"])
        return recovery.open_form("launchplane.request", data["id"], title)

    def action_restart(self) -> None:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        cast(HomeProduct, self).restart_web()

    def action_restart_details(self) -> dict[str, Any]:
        cast(recovery.SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        return recovery.open_form("launchplane.request", self._last_restart().ids[0], "Restart")

    def action_details(self) -> dict[str, Any]:
        self.ensure_one()
        if job := self["site_details"]:
            return recovery.open_form("launchplane.request", job.ids[0], "Update")
        action: dict[str, Any] = self.env.ref("launchplane.action_requests").read(["name", "res_model", "views", "type"])[0]
        return action | {"domain": [("product_id", "=", self.id), ("lane", "=", "production")]}


class SiteUpdate(models.Model):
    _inherit = "launchplane.request"

    site_title = fields.Char(compute="_compute_title")
    site_note = fields.Char(compute="_compute_title")
    site_state = fields.Char(compute="_compute_state")

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_title(self) -> None:
        for row in self:
            job = cast(MoveRequest, row)
            director = bool(request and signed_in_director())
            if job.work == Work.RESTART:
                plan = Restart.model_validate(job.sudo()["applied_settings"] or {})
                row.site_title = recovery.day_and_time(recovery.went_live(job))[1]
                row.site_note = "Resize" if plan.memory_mib else "Restart"
                continue
            version = recovery.version_date(job.sudo())
            row.site_title = recovery.day_and_time(recovery.went_live(job))[1] if row["rollback_to_id"] else version
            note = release_title(recovery.version_source(job.sudo())) if director else row._told_client()
            if review := row._open_review():
                note = note_title(str(review.changes)) or note
            if row["rollback_to_id"]:
                note = f"{'Went back' if job.stands == Stands.DONE else 'Back'} to the version from {version}"
            elif job.sudo()["settings_source_id"]:
                note = "Key change"
            row.site_note = note

    @api.depends_context("site_reading", "uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_state(self) -> None:
        for row in self:
            job, site = cast(MoveRequest, row), row["product_id"]
            row.site_state = False if job.stands == Stands.DONE else str(job.stands).capitalize()
            # A Client reads this list too, and nobody tells them who does the work.
            stuck = job.stands in recovery.ACTIVE and job.needs_operator and is_director(self.env)
            if stuck and (needed := who_is_needed(self.env, job.next_actor)):
                row.site_state = needed
            elif is_going(job):
                row.site_state = "Working"
            if job.work == Work.RESTART and recovery.restart_state(job) == "stuck":
                row.site_state = "Stuck"
            elif row.id and row.id == site["site_running"]:
                row.site_state = "Running now"
            elif row._open_review():
                approver = site["client_id"]
                row.site_state = "Needs you" if approver == self.env.user["partner_id"] else f"Waiting for {approver.name}"

    def _told_client(self) -> str:
        asked: ReleaseReview = self.sudo()["release_review_id"]
        theirs = asked["client_id"] == self.env.user["partner_id"] and asked in client_reviews(self.env)
        return note_title(str((asked.changes if theirs else cast(MoveRequest, self).release_changes) or ""))

    def _open_review(self) -> ReleaseReview:
        reviews = records(self.env, ReleaseReview)
        if self["lane"] != "testing":
            return reviews.browse()
        site = self["product_id"]
        review = current_review(reviews.sudo(), site, site["client_id"])
        shown = actionable(review) and review["testing_id"].id == self.id
        director = bool(request and signed_in_director())
        return review if shown and (director or review in client_reviews(self.env)) else reviews.browse()

    def action_back(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        return self["product_id"]._recovery_dialog("rollback", self.id)

    def action_see_copy(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        return {"type": "ir.actions.act_url", "url": self["product_id"]["testing_address"], "target": "new"}

    # A request's page hides the text of an error, so a refusal is a notice.
    def action_cancel(self) -> dict[str, Any] | None:
        self.ensure_one()
        if self["lane"] != "testing":
            message = "Only work on Testing is cancelled here."
            raise UserError(message)
        reply = cancel_request(self.env, self.ids[0], forward=True, unless_started=True)
        if reply.status_code < HTTPStatus.BAD_REQUEST:  # pyright: ignore[reportUnknownMemberType]
            return None
        refused = json.loads(reply.get_data())["error"]  # pyright: ignore[reportUnknownMemberType]
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {"type": "warning", "message": refused}}

    def action_review(self) -> dict[str, Any]:
        self.ensure_one()
        # Work that waits for the Client's answer isn't the work they were asked about.
        site = self["product_id"]
        review = current_review(client_reviews(self.env), site, self.env.user["partner_id"])
        if not actionable(review):
            message = "No longer waiting for a decision."
            raise UserError(message)
        return self.env["launchplane.client.question"].browse(2 * review.ids[0] + 1).action_open()  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
