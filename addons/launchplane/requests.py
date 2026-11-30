from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import UserError

from launchplane.instance import new_generation
from launchplane.judge import Work
from launchplane.record import Kept, Request, Stands

from .description import Description


def values(row: models.BaseModel, names: Sequence[str]) -> dict[str, Any]:
    row.ensure_one()
    result = {name: row[name] or None for name in names}
    return {key: value.replace(tzinfo=UTC) if isinstance(value, datetime) else value for key, value in result.items()}


def records[T: models.BaseModel](env: api.Environment, model: type[T]) -> T:
    # noinspection PyProtectedMember,PyUnnecessaryCast
    return cast(T, env[model._name])  # pyright: ignore[reportPrivateUsage]


def generate_release(_records: models.BaseModel) -> str:
    return new_generation()


class MoveRequest(models.Model):
    _name = "launchplane.request"
    _description = "Lane request"
    _rec_name = "generation"

    product = fields.Char(required=True)
    product_id = fields.Many2one("launchplane.product", readonly=True, index=True)
    lane = fields.Char(required=True)
    build = fields.Char()
    delete_data_set = fields.Char()
    run = fields.Char(string="Publishing run")
    work = fields.Selection([(work.value, work.name.replace("_", " ").capitalize()) for work in Work], required=True)  # pyright: ignore[reportArgumentType]
    generation = fields.Char(required=True, default=generate_release)
    asked_by = fields.Char(required=True)
    stands = fields.Selection(
        [(state.value, state.name.capitalize()) for state in Stands],  # pyright: ignore[reportArgumentType]
        required=True,
        default=Stands.WAITING.value,
    )
    ended_at = fields.Datetime()
    answer = fields.Json()
    error = fields.Text()
    cancel_asked_at = fields.Datetime()
    cancel_asked_by = fields.Char()
    cancel_refused = fields.Text()
    replaced_by_id = fields.Many2one("launchplane.request")
    release_verdict = fields.Char()
    attempt_ids = fields.One2many("launchplane.attempt", "request_id")

    _generation = models.Constraint("unique(generation)", "A release generation identifies one request.")
    _place = models.UniqueIndex("(product, lane, stands) WHERE stands IN ('waiting', 'working')")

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

    def action_file_issue(self) -> dict[str, Any]:
        product = self._report_product()
        # noinspection PyUnresolvedReferences,PyUnnecessaryCast
        action = cast(dict[str, Any], product.action_start_report())  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.env[action["res_model"]].browse(action["res_id"]).write({"lane": self.lane, "release": self.generation})
        return action

    def action_issues(self) -> dict[str, Any]:
        product = self._report_product()
        actions = self.env["ir.actions.actions"]
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        action = cast(dict[str, Any], actions._for_xml_id("launchplane.action_client_reports"))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        action["domain"] = [
            ("launchplane_product_id", "=", product.id),
            ("report_lane", "=", self.lane),
            ("report_release", "=", self.generation),
        ]
        return action


class RequestKey(models.Model):
    _name = "launchplane.request.key"
    _description = "Request idempotency key"
    _rec_name = "digest"

    digest = fields.Char(required=True)
    request_id = fields.Many2one("launchplane.request", required=True, ondelete="cascade")
    _unique_digest = models.Constraint("unique(digest)", "This key already identifies a request.")


class AttemptRecord(models.Model):
    _name = "launchplane.attempt"
    _description = "Request attempt"
    _rec_name = "request_id"

    request_id = fields.Many2one("launchplane.request", required=True, ondelete="cascade", index=True)
    ended = fields.Char()
    ended_at = fields.Datetime()
    event_ids = fields.One2many("launchplane.event", "attempt_id")


class EventRecord(models.Model):
    _name = "launchplane.event"
    _description = "Host action"
    _rec_name = "did"

    attempt_id = fields.Many2one("launchplane.attempt", required=True, ondelete="cascade", index=True)
    did = fields.Text(required=True)
    error = fields.Text()
    action = fields.Json()
    outcome = fields.Json()


class ProductRecord(models.Model):
    _name = "launchplane.product"
    _description = "Product"

    name = fields.Char(required=True)
    description = Description()

    _unique_name = models.Constraint("unique(name)", "A product name identifies one product.")


def as_request(row: MoveRequest) -> Request:
    data = values(
        row,
        (
            "id",
            "product",
            "lane",
            "work",
            "build",
            "delete_data_set",
            "run",
            "generation",
            "asked_by",
            "stands",
            "ended_at",
            "answer",
            "error",
            "cancel_asked_at",
            "cancel_asked_by",
            "cancel_refused",
            "create_date",
        ),
    )
    return Request.model_validate(data | {"asked_at": data["create_date"], "replaced_by": row["replaced_by_id"].id or None})


def with_history(row: MoveRequest) -> Kept:
    attempts: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    history: AttemptRecord = row["attempt_ids"]
    for number, attempt in enumerate(history, 1):
        data = values(attempt, ("id", "create_date", "ended_at", "ended"))
        attempts.append(data | {"number": number, "began_at": data["create_date"]})
        lines: EventRecord = attempt["event_ids"]
        for event in lines:
            data = values(event, ("id", "create_date", "did", "error", "action", "outcome"))
            events.append(data | {"at": data["create_date"], "attempt": number})
    return Kept.model_validate(
        as_request(row).model_dump() | {"attempts": attempts, "events": events, "release_verdict": row.release_verdict or None}
    )
