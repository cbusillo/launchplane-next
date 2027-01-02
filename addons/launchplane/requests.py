from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import takewhile
from typing import Any, ClassVar, Final, Literal, Self, cast

from odoo import api, fields, http, models
from odoo.addons.helpdesk_mgmt_team_portal_scope.models.mail import document_link, files_on_unread_messages
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import format_datetime

from launchplane.control_release import RELEASES_ITSELF, is_own_production
from launchplane.down_alert import EASTERN
from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import PREVIEW as PREVIEW
from launchplane.instance import TEST_COPY_ONLY, Verdict, is_test_copy, new_generation
from launchplane.instance import is_routine_lane as is_routine_lane
from launchplane.judge import Work
from launchplane.record import SITE_ARCHIVED, Kept, Refused, Request, Stands
from launchplane.secret_boundary import SECRET_REMOVED, JsonValue

from .executor import executor_running

# Only Launchplane's own code can hand this over. A caller can send its name, never the object.
SELF_RELEASE: Final = object()


def client_zone(client: models.BaseModel) -> str:
    return client.sudo()["tz"] or EASTERN


def client_time(client: models.BaseModel, value: datetime, *, compact: bool = False) -> str:
    utc = value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    zone = client_zone(client)
    pattern = "EEEE, MMM d 'at' h:mm a z"
    if compact:
        local = client.with_env(client.env(context={"tz": zone}))
        now = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
        current_year = fields.Datetime.context_timestamp(local, now).year
        year = fields.Datetime.context_timestamp(local, utc).year
        pattern = "MMM d, h:mm a" if year == current_year else "MMM d, y, h:mm a"
        if not client.sudo()["tz"]:
            pattern += " z"
    return format_datetime(client.env, utc, tz=zone, dt_format=pattern)


def values(row: models.BaseModel, names: Sequence[str]) -> dict[str, Any]:
    row.ensure_one()
    result = {name: row[name] or None for name in names}
    return {key: value.replace(tzinfo=UTC) if isinstance(value, datetime) else value for key, value in result.items()}


def records[T: models.BaseModel](env: api.Environment, model: type[T]) -> T:
    # noinspection PyProtectedMember,PyUnnecessaryCast
    return cast(T, env[model._name])  # pyright: ignore[reportPrivateUsage]


def generate_release(_records: models.BaseModel) -> str:
    return new_generation()


def wait_fingerprint(error: str) -> str:
    return sha256(error.encode()).hexdigest()


EXPECTED_WORK_SECONDS = 60
BACKING_UP = "Backing up."
# Our own backup takes a few minutes. The server's scheduled one covers every guest. One that hangs must still read as stuck.
EXPECTED_BACKUPS = {BACKING_UP: timedelta(minutes=10), OTHER_BACKUP: timedelta(hours=2)}
LATE_LIMIT = timedelta(hours=1)
LATE = "It didn't start within an hour of its time."
KEEPS_CRASHING = "The worker keeps stopping during this request. It tries again, with longer pauses. Check the worker's log."
EXPECTED_WORK_SETTING = "launchplane.expected_work_seconds"
ACTOR_GROUPS = "base.group_system,launchplane.group_director,launchplane.group_staff,launchplane.group_agent"
ACTOR_LINKS = ("asked_by_id", "cancel_asked_by_id")
REQUEST_LINKS = (
    "product_id",
    "lane_id",
    "blocked_by_id",
    *ACTOR_LINKS,
    "release_asked_by_id",
    "rollback_of_id",
    "rollback_to_id",
)


class LaneRegistration(models.Model):
    _name = "launchplane.lane.registration"
    _description = "Registered lane"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="restrict", index=True)
    host_id = fields.Many2one("launchplane.host", readonly=True, ondelete="restrict", index=True)
    name = fields.Char(required=True)
    purpose = fields.Char(compute="_compute_purpose")
    change_number = fields.Char(compute="_compute_purpose")
    hold_by_id = fields.Many2one("res.users", readonly=True, ondelete="set null")
    hold_since = fields.Datetime(readonly=True)
    settings = fields.Json(readonly=True)
    placement_only = fields.Boolean(readonly=True, copy=False)
    _unique_lane = models.Constraint("unique(product_id, name)", "This lane already belongs to the product.")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        self._require_internal_write()
        # noinspection PyTypeChecker
        return super().create(vals_list)

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        self._require_internal_write()
        return super().write(vals)

    def _require_internal_write(self) -> None:
        if not self.env.su:
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Change a testing hold through the testing lane's hold operation."))  # pyright: ignore[reportUnknownMemberType]

    def _set_testing_hold(self, product: int, keep: bool) -> datetime | None:
        lane = self.search([("product_id", "=", product), ("name", "=", "testing")], limit=1)
        if not lane:
            if not keep:
                return None
            host = self.env["launchplane.product"].sudo().browse(product)["host_id"]
            lane = super().create([{"product_id": product, "name": "testing", "host_id": host.id or False}])
        # noinspection PyUnresolvedReferences
        return lane._write_testing_hold(keep)

    def _write_testing_hold(self, keep: bool) -> datetime | None:
        self.ensure_one()
        since = self.hold_since
        if keep and not since:
            since = datetime.now(UTC).replace(tzinfo=None)
            super().write({"hold_since": since, "hold_by_id": self.env.uid})
        elif not keep and since:
            super().write({"hold_since": False, "hold_by_id": False})
        return since.replace(tzinfo=UTC) if keep and isinstance(since, datetime) else None

    @api.depends("name")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_purpose(self) -> None:
        for lane in self:
            lane.purpose = lane.name if lane.name in ("testing", "production") else "preview"
            change = PREVIEW.fullmatch(lane.name or "")
            lane.change_number = change[1] if change else False


class SavedHistory(models.AbstractModel):
    _name = "launchplane.saved.history"
    _description = "Masked request history"
    _diagnostics: ClassVar[tuple[str, ...]] = ()

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        return super().create([self._storage_values(vals) for vals in vals_list])

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        return super().write(self._storage_values(vals))

    def _storage_values(self, vals: dict[str, Any]) -> dict[str, Any]:
        return {f"saved_{name}" if name in self._diagnostics else name: value for name, value in vals.items()}

    @api.depends(lambda self: cast(SavedHistory, self)._diagnostic_dependencies())  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_diagnostics(self) -> None:
        from .boundary import HistoryChecks, mask_history

        checks: HistoryChecks = {}
        for record in self:
            raw = record.sudo()
            diagnostics = {name: raw[f"saved_{name}"] for name in self._diagnostics}
            if not self.env.su and any(diagnostics.values()):
                diagnostics = mask_history(record._history_request(), diagnostics, checks)
            for name in self._diagnostics:
                record[name] = diagnostics.get(name) if diagnostics.get(name) is not None else False

    def _history_request(self) -> MoveRequest:
        raise NotImplementedError

    def _diagnostic_dependencies(self) -> list[str]:
        return [f"saved_{name}" for name in self._diagnostics]


class MoveRequest(models.Model):
    _name = "launchplane.request"
    _description = "Lane request"
    _inherit = ("mail.thread", "mail.activity.mixin", "launchplane.saved.history")
    _mail_post_access = "read"
    _rec_name = "generation"
    _diagnostics: ClassVar[tuple[str, ...]] = (
        "override_reason",
        "release_changes",
        "release_source",
        "answer",
        "error",
        "cancel_refused",
    )

    product = fields.Char(string="Product name", required=True)
    product_id = fields.Many2one("launchplane.product", readonly=True, ondelete="restrict", index=True)
    lane = fields.Char(string="Lane name", required=True)
    build = fields.Char()
    delete_data_set = fields.Char()
    legacy_import = fields.Char(readonly=True, copy=False)
    override_reason = fields.Char(compute="_compute_diagnostics")
    saved_override_reason = fields.Char(groups=".")
    applied_settings = fields.Json(readonly=True)
    testing_settings_move = fields.Boolean(readonly=True, copy=False)
    displaced_data_set = fields.Char(readonly=True)
    accepted_backup_id = fields.Many2one("launchplane.backup", readonly=True, ondelete="restrict")
    # What a version's check passed on: this backup, with the settings Testing had then.
    passed_backup_id = fields.Many2one("launchplane.backup", readonly=True, ondelete="restrict", copy=False)
    passed_settings = fields.Char(readonly=True, copy=False)
    release_changes = fields.Text(compute="_compute_diagnostics")
    saved_release_changes = fields.Text(groups=".", copy=False)
    release_source = fields.Char(compute="_compute_diagnostics")
    saved_release_source = fields.Char(groups=".", copy=False)
    release_asked_by_id = fields.Many2one("res.users", string="Release requested by", readonly=True, ondelete="restrict", copy=False)
    release_production_use = fields.Char(readonly=True, copy=False, groups=".")
    release_client_id = fields.Many2one("res.partner", readonly=True, ondelete="restrict", copy=False)
    release_review_id = fields.Many2one("launchplane.release.review", readonly=True, ondelete="restrict", copy=False, index=True)
    settings_source_id = fields.Many2one(
        "launchplane.request", readonly=True, ondelete="restrict", copy=False, groups="base.group_system"
    )
    rollback_of_id = fields.Many2one("launchplane.request", readonly=True, ondelete="restrict", copy=False)
    rollback_to_id = fields.Many2one("launchplane.request", readonly=True, ondelete="restrict", copy=False)
    hotfix_hold_revision = fields.Char(readonly=True, copy=False, groups=fields.NO_ACCESS)
    release_at = fields.Datetime(string="Goes live", readonly=True, copy=False)
    failure_notified = fields.Boolean(readonly=True, copy=False, groups=".")
    release_retry = fields.Boolean(default=False, required=True, readonly=True, copy=False)
    accepted_build = fields.Char(readonly=True)
    invited_at = fields.Datetime(readonly=True)
    accepted_testing_settings = fields.Char(readonly=True)
    accepted_description = fields.Json(readonly=True)
    release_original = fields.Char(readonly=True)
    release_write_position = fields.Char(readonly=True)
    release_backup_refusal = fields.Char(readonly=True, copy=False)
    release_backup_task = fields.Char(readonly=True, copy=False, groups="base.group_system")
    release_backup_capture = fields.Char(readonly=True, copy=False)
    release_backup_reopened = fields.Boolean(readonly=True, copy=False)
    release_switch_sent = fields.Boolean(readonly=True, copy=False)
    release_pause_observed_at = fields.Datetime(readonly=True, copy=False, groups="base.group_system")
    release_pause_seconds = fields.Integer(readonly=True, copy=False)
    release_rollback_verified = fields.Boolean(readonly=True)
    run = fields.Char(string="Publishing run")
    # What the run was verified to have built its image from.
    build_commit = fields.Char(readonly=True, copy=False)
    preview_idle_before = fields.Datetime(readonly=True, copy=False)
    agent_move = fields.Boolean(readonly=True, copy=False)
    work = fields.Selection([(work.value, work.name.replace("_", " ").capitalize()) for work in Work], required=True)  # pyright: ignore[reportArgumentType]
    generation = fields.Char(required=True, default=generate_release)
    lane_id = fields.Many2one("launchplane.lane.registration", readonly=True, index=True)
    host_id = fields.Many2one("launchplane.host", readonly=True, index=True)
    asked_by_id = fields.Many2one("res.users", string="Requesting user", readonly=True, ondelete="set null", groups=ACTOR_GROUPS)
    cancel_asked_by_id = fields.Many2one(
        "res.users", string="Cancelling user", readonly=True, ondelete="set null", groups=ACTOR_GROUPS
    )
    asked_by = fields.Char(string="Requested by", readonly=True)
    retry_at = fields.Datetime(readonly=True, index=True)
    wait_error_digest = fields.Char(readonly=True, groups="base.group_no_one")
    needs_operator = fields.Boolean(readonly=True)
    waiting_since = fields.Datetime(readonly=True)
    waiting_for = fields.Char(readonly=True)
    client_progress = fields.Char(compute="_compute_client_progress")
    wait_reason = fields.Text(compute="_compute_wait")
    wait_since = fields.Datetime(compute="_compute_wait")
    blocked_by_id = fields.Many2one("launchplane.request", compute="_compute_wait")
    next_actor = fields.Char(compute="_compute_wait")
    expected_by = fields.Datetime(compute="_compute_wait")
    overdue = fields.Boolean(compute="_compute_wait")
    stands = fields.Selection(
        [(state.value, state.name.capitalize()) for state in Stands],  # pyright: ignore[reportArgumentType]
        required=True,
        default=Stands.WAITING.value,
        tracking=True,
    )
    ended_at = fields.Datetime()
    answer = fields.Json(compute="_compute_diagnostics")
    saved_answer = fields.Json(groups=".")
    error = fields.Text(compute="_compute_diagnostics")
    saved_error = fields.Text(groups=".")
    cancel_asked_at = fields.Datetime()
    cancel_asked_by = fields.Char(string="Cancelled by", readonly=True)
    cancel_refused = fields.Text(compute="_compute_diagnostics")
    saved_cancel_refused = fields.Text(groups=".")
    replaced_by_id = fields.Many2one("launchplane.request")
    release_verdict = fields.Char()
    attempt_ids = fields.One2many("launchplane.attempt", "request_id")

    _generation = models.Constraint("unique(generation)", "A release generation identifies one request.")
    _place = models.UniqueIndex(
        "(product, lane, stands) WHERE stands = 'working' OR "
        "(stands = 'waiting' AND work NOT IN ('refreshing', 'checking') AND hotfix_hold_revision IS NULL AND rollback_of_id IS NULL "
        "AND (lane <> 'production' OR saved_release_changes IS NULL OR release_review_id IS NOT NULL))"
    )
    _recovery_place = models.UniqueIndex(
        "(product, lane) WHERE stands = 'waiting' AND (hotfix_hold_revision IS NOT NULL OR rollback_of_id IS NOT NULL)"
    )
    _refresh_place = models.UniqueIndex("(product, lane, work) WHERE stands = 'waiting' AND work IN ('refreshing', 'checking')")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if is_test_copy():
            raise UserError(TEST_COPY_ONLY)
        releasing = self.env.context.get("self_release") is SELF_RELEASE  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        own = any(is_own_production(vals.get("product"), vals.get("lane")) for vals in vals_list)
        if own and not releasing:
            raise Refused(RELEASES_ITSELF)
        # A retry or a rollback finishes work the site already has.
        new = [vals for vals in vals_list if not (vals.get("release_retry") or vals.get("rollback_of_id"))]
        numbers = [vals["product_id"] for vals in new if vals.get("product_id")]
        if self.env["launchplane.product"].sudo().search_count([("id", "in", numbers), ("active", "=", False)], limit=1):
            raise Refused(SITE_ARCHIVED)
        # noinspection PyTypeChecker
        return super().create(vals_list)

    @api.private
    def record_end(self, stands: Stands, vals: dict[str, Any] | None = None, *, at: datetime | None = None) -> None:
        ended_at = at if at is not None else datetime.now(UTC).replace(tzinfo=None)
        self.write((vals or {}) | {"stands": stands.value, "ended_at": ended_at})

    @api.depends(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
        "stands",
        "ended_at",
        "retry_at",
        "next_actor",
        "waiting_for",
        "lane",
        "rollback_of_id",
        "release_verdict",
        "release_client_id.tz",
    )
    def _compute_client_progress(self) -> None:
        for row in self:
            row.client_progress = row._client_progress()

    def _client_progress(self) -> str:
        phase = self.stands or ""
        if was_set_aside(self):
            return f"{why_not_started(self)} Pick a new time."
        contact = self["release_client_id"] or self.env.user["partner_id"]
        if phase == Stands.DONE and self.lane == "production" and self.release_verdict == "committed":
            event = "Went back to the earlier version" if self["rollback_of_id"] else "This release went live"
            return f"{event} {client_time(contact, self.ended_at)}." if isinstance(self.ended_at, datetime) else f"{event}."
        if phase in (Stands.WAITING, Stands.WORKING):
            actor = self.next_actor or self.waiting_for
            if actor == "Release window" and isinstance(self.retry_at, datetime):
                ahead = self.retry_at > datetime.now(UTC).replace(tzinfo=None)
                return f"Goes live {client_time(contact, self.retry_at)}." if ahead else "Waiting its turn."
            if actor == "Client":
                return "Waiting for your decision."
            if actor == "Launchplane":
                return "Checking."
            if actor and actor != "Lane worker":
                return "Waiting for us."
        progress: dict[str, str] = {
            Stands.WAITING: "Waiting its turn.",
            Stands.WORKING: "Updating.",
            Stands.DONE: "Finished.",
            Stands.FAILED: "This update failed.",
            Stands.CANCELLED: "Cancelled.",
            Stands.REPLACED: "Replaced by a newer one.",
        }
        return progress.get(phase, "")

    def _history_request(self) -> MoveRequest:
        return self

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    @api.depends(  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
        "stands",
        "create_date",
        "waiting_since",
        "retry_at",
        "needs_operator",
        "error",
        "product",
        "lane",
        "waiting_for",
        "rollback_of_id",
        "replaced_by_id",
    )
    def _compute_wait(self) -> None:
        waiting = self.filtered(lambda row: row.stands == "waiting")
        active = (
            self.search(
                fields.Domain(
                    [
                        ("stands", "=", "working"),
                        ("product", "in", waiting.mapped("product")),
                        ("lane", "in", waiting.mapped("lane")),
                    ]
                )
            )
            if waiting
            else self.browse()
        )
        blocking = {(row.product, row.lane): row for row in active}
        running = executor_running() if any(row.stands in ("working", "waiting") for row in self) else False
        now = datetime.now(UTC).replace(tzinfo=None)
        # noinspection PyUnnecessaryCast,PyUnresolvedReferences
        seconds = cast(str, self.env["ir.config_parameter"].sudo().get_str(EXPECTED_WORK_SETTING, str(EXPECTED_WORK_SECONDS)))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        window = timedelta(seconds=int(seconds) if seconds.isdecimal() and 0 < int(seconds) <= 86_400 else EXPECTED_WORK_SECONDS)
        for row in self:
            reason = actor = ""
            deadline = since = None
            previous = None
            if row.stands in ("working", "waiting"):
                actor = "Lane worker"
                if not running:
                    reason = "Launchplane's worker is stopped."
                    actor = "Control administrator"
                elif row.stands == "waiting" and not row.waiting_for:
                    previous = blocking.get((row.product, row.lane))
                    reason = f"Waiting for request {previous.id}." if previous else "Waiting to start."
                elif keeps_crashing(row):
                    reason, actor = KEEPS_CRASHING, "Control administrator"
                else:
                    reason, actor = row._retry_reason()
                if reason:
                    since = row.waiting_since or row["create_date"] or now
                    ahead = previous["attempt_ids"][-1:]["create_date"] if previous and previous["attempt_ids"] else None
                    deadline = max(since, ahead) + window if ahead else since + window
                    if actor == "Release window" and isinstance(row.retry_at, datetime):
                        deadline = row.retry_at + LATE_LIMIT
                    elif reason in EXPECTED_BACKUPS:
                        deadline = since + max(window, EXPECTED_BACKUPS[reason])
                    elif was_set_aside(row) or (actor in ("Director", "Launchplane") and not row.retry_at):
                        deadline = None
            row.wait_reason = reason or False
            row.wait_since = since or False
            row.blocked_by_id = previous or False
            director = row.stands == Stands.FAILED and row["rollback_of_id"] and not row["replaced_by_id"]
            row.next_actor = "Director" if director else (actor if reason else False)
            row.expected_by = deadline or False
            row.overdue = deadline is not None and now > deadline

    def _retry_reason(self) -> tuple[str, str]:
        from .people import who_acts
        from .reviews import has_standing_acceptance

        if was_set_aside(self):
            return why_not_started(self), "Director" if has_standing_acceptance(self["product_id"]) else "Client"
        # The check keeps its own reason, for whoever can read it.
        if who_acts(actor := release_check(self).next_actor):
            return self.error or "", str(actor)
        reason = (self.error or "") if self.retry_at or self.waiting_for else ""
        return reason, self.waiting_for or ("Control administrator" if self.needs_operator else "Lane worker")

    def _notify_get_recipients(self, message: models.Model, **kwargs: object) -> list[dict[str, Any]]:
        # noinspection PyProtectedMember,PyUnnecessaryCast,PyUnresolvedReferences
        recipients = cast(list[dict[str, Any]], super()._notify_get_recipients(message, **kwargs))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        return [
            recipient
            for recipient in recipients
            if recipient.get("uid")
            and self.with_user(recipient["uid"]).has_access("read")
            and message.with_user(recipient["uid"]).has_access("read")
        ]

    def _compute_display_name(self) -> None:
        for row in self:
            # noinspection PyProtectedMember
            row.display_name = self.env._("Request %s", row.id) if row.id else self.env._("New request")  # pyright: ignore[reportUnknownMemberType]

    def _report_product(self) -> models.BaseModel:
        self.ensure_one()
        self.check_access("read")
        product: models.BaseModel = self["product_id"]
        if not product:
            # noinspection PyProtectedMember
            raise UserError(self.env._("This request has no registered product."))  # pyright: ignore[reportUnknownMemberType]
        product.check_access("read")
        return product

    def action_file_issue(self) -> dict[str, str]:
        self._report_product()
        return {"type": "ir.actions.act_url", "url": f"/new/ticket?move_request={self.id}", "target": "self"}

    def action_issues(self) -> dict[str, str]:
        self._report_product()
        return {"type": "ir.actions.act_url", "url": f"/my/tickets?search_in=request&search={self.id}", "target": "self"}


def applied_settings_request(request: MoveRequest) -> MoveRequest:
    is_preview = bool(PREVIEW.fullmatch(request.lane or ""))
    if request.work == Work.REFRESH or (is_preview and request.work == Work.MOVE):
        return request
    return last_settings_request(request["lane_id"], is_preview=is_preview)


def last_settings_request(lane: LaneRegistration, *, is_preview: bool = False) -> MoveRequest:
    source = fields.Domain("work", "=", Work.REFRESH)
    if is_preview:
        source |= fields.Domain("work", "=", Work.MOVE)
    elif lane.name == "testing":
        source |= fields.Domain("testing_settings_move", "=", True)
    committed = fields.Domain([("lane_id", "=", lane.id), ("release_verdict", "=", Verdict.COMMITTED)])
    return records(lane.env, MoveRequest).search(committed & source, order="ended_at desc nulls last, id desc", limit=1)


def applied_to_lane(request: MoveRequest) -> dict[str, object]:
    settings: dict[str, object] = applied_settings_request(request)["applied_settings"] or {}
    return settings


class RequestKey(models.Model):
    _name = "launchplane.request.key"
    _description = "Request idempotency key"
    _rec_name = "digest"

    digest = fields.Char(required=True)
    request_id = fields.Many2one("launchplane.request", required=True, ondelete="cascade")
    _unique_digest = models.Constraint("unique(digest)", "This key already identifies a request.")


def crashes_in_a_row(request: MoveRequest) -> int:
    ended = [attempt for attempt in reversed(request["attempt_ids"]) if attempt.ended]
    return len(list(takewhile(lambda attempt: attempt.ended == "interrupted", ended)))


def keeps_crashing(request: MoveRequest) -> bool:
    return request.stands == Stands.WORKING and crashes_in_a_row(request) > 1


class AttemptRecord(models.Model):
    _name = "launchplane.attempt"
    _description = "Request attempt"
    _rec_name = "request_id"
    _inherit = "launchplane.saved.history"
    _diagnostics: ClassVar[tuple[str, ...]] = ("ended",)

    request_id = fields.Many2one("launchplane.request", required=True, ondelete="cascade", index=True)
    ended = fields.Char(compute="_compute_diagnostics")
    saved_ended = fields.Char(groups=".")
    ended_at = fields.Datetime()
    event_ids = fields.One2many("launchplane.event", "attempt_id")

    def _history_request(self) -> MoveRequest:
        return self["request_id"]


class EventRecord(models.Model):
    _name = "launchplane.event"
    _description = "Host action"
    _rec_name = "did"
    _inherit = "launchplane.saved.history"
    _diagnostics: ClassVar[tuple[str, ...]] = ("did", "error", "action", "outcome")

    attempt_id = fields.Many2one("launchplane.attempt", required=True, ondelete="cascade", index=True)
    did = fields.Text(compute="_compute_diagnostics")
    saved_did = fields.Text(required=True, groups=".")
    error = fields.Text(compute="_compute_diagnostics")
    saved_error = fields.Text(groups=".")
    action = fields.Json(compute="_compute_diagnostics")
    saved_action = fields.Json(groups=".")
    outcome = fields.Json(compute="_compute_diagnostics")
    saved_outcome = fields.Json(groups=".")

    def _history_request(self) -> MoveRequest:
        return self["attempt_id"]["request_id"]

    @api.depends("did")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_display_name(self) -> None:
        for event in self:
            event.display_name = event.did or SECRET_REMOVED


def is_disposable_copy_operation(work: Work | str, lane: str) -> bool:
    return (work == Work.REFRESH and lane == "testing") or (work == Work.RETIRE and is_routine_lane(lane))


# Whether a release that can still open waits for this check, read from the releases so nothing outlives them.
def is_check_awaited(row: MoveRequest) -> bool:
    from .release_reviews import is_request_open, opening_refusal

    releases = records(row.env(su=True), MoveRequest).search(
        [("product_id", "=", row["product_id"].id), ("build", "=", row.build), ("saved_release_changes", "!=", False)]
    )
    return any(
        invitation_check(release).ids == row.ids
        and not opening_refusal(release, release["product_id"])
        and (is_unopened_release(release) or is_request_open(release))
        for release in releases
    )


def release_bound(row: MoveRequest) -> bool:
    return bool(
        row.sudo()["saved_release_changes"]
        or row["release_asked_by_id"]
        or row["release_review_id"]
        or row.sudo()["settings_source_id"]
        or row["accepted_backup_id"]
        or row.release_backup_reopened
        or (row.work == Work.CHECK.value and is_check_awaited(row))
    )


# A release that waits for its acceptance to be recorded. It has touched nothing and holds up no work on the lane.
UNOPENED_RELEASE = fields.Domain(
    [
        ("lane", "=", "production"),
        ("stands", "=", Stands.WAITING.value),
        ("saved_release_changes", "!=", False),
        ("release_review_id", "=", False),
    ]
)
LANE_WORK = fields.Domain(
    [
        *("|", "|", "|"),
        ("lane", "!=", "production"),
        ("stands", "!=", Stands.WAITING.value),
        ("saved_release_changes", "=", False),
        ("release_review_id", "!=", False),
    ]
)


def is_unopened_release(row: MoveRequest) -> bool:
    waiting = row.lane == "production" and row.stands == Stands.WAITING
    return bool(waiting and row.sudo()["saved_release_changes"] and not row["release_review_id"])


def invitation_check(row: MoveRequest) -> MoveRequest:
    answer: dict[str, Any] = row.sudo()["saved_answer"] or {}
    opening: dict[str, Any] = answer.get("release_review") or {}
    return row.sudo().browse(opening.get("check") or []).exists()


# Its time passed by more than an hour before it did any work, so a person picks a new one.
def was_set_aside(row: MoveRequest) -> bool:
    asked = row.sudo()
    waits = asked.lane == "production" and asked.stands == Stands.WAITING and asked.waiting_for == "Release window"
    return bool(waits and str(asked["saved_error"] or "").startswith(LATE))


# Launchplane's own words, so they need no masking and show while the servers can't be read.
def why_not_started(row: MoveRequest) -> str:
    return str(row.sudo()["saved_error"])


# Only while nobody has to act and nothing on the site has changed yet.
def waits_for_other_backup(row: MoveRequest) -> bool:
    asked = row.sudo()
    changed = asked.cancel_asked_at or asked.release_pause_observed_at or asked.release_switch_sent
    waits = asked.stands == Stands.WORKING and asked["saved_error"] == OTHER_BACKUP and not changed
    return bool(waits and asked.next_actor in (False, "Launchplane"))


def release_check(row: MoveRequest) -> MoveRequest:
    return invitation_check(row) if is_unopened_release(row) else row.sudo().browse()


def readable_ids(targets: models.BaseModel) -> set[int]:
    if not targets or targets.env.su:
        return set(targets.ids)
    try:
        return set(targets.with_context(active_test=False).search([("id", "in", targets.ids)]).ids)  # pyright: ignore[reportUnknownMemberType]
    except AccessError:
        return set()


def readable_links(rows: MoveRequest) -> dict[str, set[int]]:
    actors: set[int] = set()
    if rows.fields_get(["asked_by_id"], ["type"]):
        actors = readable_ids(rows["asked_by_id"] | rows["cancel_asked_by_id"])
    return {
        "product_id": readable_ids(rows["product_id"]),
        "lane_id": readable_ids(rows["lane_id"]),
        "blocked_by_id": readable_ids(rows["blocked_by_id"]),
        "rollback_of_id": readable_ids(rows["rollback_of_id"]),
        "rollback_to_id": readable_ids(rows["rollback_to_id"]),
        **dict.fromkeys(ACTOR_LINKS, actors),
        "release_asked_by_id": readable_ids(rows["release_asked_by_id"]),
    }


def as_request(row: MoveRequest, *, links: Mapping[str, set[int]] | None = None) -> Request:
    data = values(
        row,
        (
            "id",
            "product",
            "lane",
            "work",
            "build",
            "delete_data_set",
            "legacy_import",
            "override_reason",
            "release_changes",
            "release_source",
            "release_at",
            "run",
            "generation",
            "stands",
            "ended_at",
            "answer",
            "error",
            "cancel_asked_at",
            "asked_by",
            "cancel_asked_by",
            "cancel_refused",
            "wait_reason",
            "next_actor",
            "expected_by",
            "wait_since",
            "retry_at",
            "create_date",
        ),
    )
    answer: dict[str, JsonValue] = data["answer"] or {}
    if isinstance(invitation := answer.get("release_review"), dict):
        from .release_reviews import live_invitation

        data["answer"] = answer | {"release_review": live_invitation(row, invitation)}
    if not data["asked_by"]:
        data["asked_by"] = "Historical operator"
    data["overdue"] = bool(row.overdue)
    allowed = readable_links(row) if links is None else links
    for link in REQUEST_LINKS:
        target = row[link].id if allowed[link] else None
        data[link] = target if target in allowed[link] else None
    return Request.model_validate(data | {"asked_at": data["create_date"], "replaced_by": row["replaced_by_id"].id or None})


def with_history(row: MoveRequest, *, links: Mapping[str, set[int]] | None = None) -> Kept:
    attempts: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    history: AttemptRecord = row["attempt_ids"]
    for number, attempt in enumerate(history, 1):
        data = values(attempt, ("id", "create_date", "ended_at", "ended"))
        attempts.append(data | {"number": number, "began_at": data["create_date"]})
        lines: EventRecord = attempt["event_ids"]
        for event in lines:
            data = values(event, ("id", "create_date", "did", "error", "action", "outcome"))
            events.append(data | {"at": data["create_date"], "attempt": number, "did": data["did"] or SECRET_REMOVED})
    return Kept.model_validate(
        as_request(row, links=links).model_dump()
        | {"attempts": attempts, "events": events, "release_verdict": row.release_verdict or None}
    )


class Message(models.Model):
    _inherit = "mail.message"

    launchplane_request_id = document_link("launchplane_request_id", "model", "launchplane.request")

    def _get_with_access(self, mode: str = "read", **kwargs: object) -> models.BaseModel:
        if self and self.sudo()["launchplane_request_id"] and not self.sudo(False).has_access("read"):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_with_access(mode, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


class RequestFollower(models.Model):
    _inherit = "mail.followers"

    launchplane_request_id = document_link("launchplane_request_id", "res_model", "launchplane.request")


def is_request_file(attachment: models.BaseModel) -> bool:
    file = attachment.sudo()
    return bool(
        file["launchplane_request_id"]
        or file["helpdesk_scope_message_id"]["launchplane_request_id"]
        or file["helpdesk_scope_message_ids"]["launchplane_request_id"]
    )


class RequestAttachment(models.Model):
    _inherit = "ir.attachment"

    launchplane_request_id = document_link("launchplane_request_id", "res_model", "launchplane.request")

    def _access_domain(self, operation: str) -> fields.Domain:
        allowed = super()._access_domain(operation)
        if self.env.su or allowed.is_false():
            return allowed
        requests = fields.Domain("model", "=", "launchplane.request")
        return allowed & ~fields.Domain("id", "in", files_on_unread_messages(self, requests))

    def _has_attachments_ownership(self, attachment_tokens: list[str | None] | None) -> bool:
        if any(is_request_file(file) and not file.sudo(False).has_access("write") for file in self):
            return False
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._has_attachments_ownership(attachment_tokens)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


class RequestBinary(models.AbstractModel):
    _inherit = "ir.binary"

    def _find_record(
        self,
        xmlid: str | None = None,
        res_model: str = "ir.attachment",
        res_id: int | None = None,
        access_token: str | None = None,
        field: str | None = None,
    ) -> models.BaseModel:
        # noinspection PyProtectedMember,PyUnnecessaryCast,PyUnresolvedReferences
        record = cast(models.BaseModel, super()._find_record(xmlid, res_model, res_id, access_token, field))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if isinstance(record, RequestAttachment) and is_request_file(record):
            record = record.sudo(False)
            record.check_access("read")
            if http.request:
                http.request.future_response.headers["Cache-Control"] = "private, no-store"
        return record
