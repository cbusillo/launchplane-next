from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import ValidationError
from pydantic import ValidationError as InvalidDescription

from launchplane.instance import new_generation
from launchplane.judge import Work
from launchplane.product import Product, ProductError
from launchplane.record import Kept, Request, Stands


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
    lane = fields.Char(required=True)
    build = fields.Char()
    delete_data_set = fields.Char()
    run = fields.Char(string="Publishing run")
    work = fields.Selection([(work.value, work.name) for work in Work], required=True)  # pyright: ignore[reportArgumentType]
    generation = fields.Char(required=True, default=generate_release)
    asked_by = fields.Char(required=True)
    stands = fields.Selection(
        [(state.value, state.name) for state in Stands],  # pyright: ignore[reportArgumentType]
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


def product_description(value: object) -> Product:
    try:
        return Product.model_validate({} if value is False or value is None else value)
    except InvalidDescription as error:
        problems = [
            f"{'.'.join(map(str, entry['loc'])) or 'description'}: {entry['msg']}" for entry in error.errors(include_input=False)
        ]
        raise ProductError(". ".join(problems)) from None


class Description(fields.Json):
    def convert_to_cache(self, value: object, records: models.BaseModel, validate: bool = True) -> Any:  # noqa: ANN401
        if validate:
            try:
                product_description(value)
            except ProductError as error:
                raise ValidationError(records.env._("Invalid product description. %(error)s", error=str(error))) from None  # pyright: ignore[reportUnknownMemberType]
        return super().convert_to_cache(value, records, validate)  # pyright: ignore[reportUnknownMemberType]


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
