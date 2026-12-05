from __future__ import annotations

import json
import os
from collections import OrderedDict
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache, wraps
from hashlib import sha256
from http import HTTPStatus
from secrets import token_hex
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, cast, override

from docker.errors import DockerException
from odoo import api, http, models
from odoo.http import request
from odoo.sql_db import ConnectionPool, PsycoConnection
from psycopg2 import OperationalError
from pydantic import TypeAdapter, ValidationError
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Request

from launchplane.docker_answers import ContainerHostError
from launchplane.host_secrets import HostSecrets
from launchplane.record import Gate
from launchplane.secret_boundary import SECRET_REMOVED, JsonValue, clean_logs, cleaned_body

from .operations import OperationsUnavailable, call_operation

if TYPE_CHECKING:
    from .hosts import Host
    from .requests import MoveRequest

process_secrets = HostSecrets()
HISTORY_READ_SECONDS = 2
HISTORY_FRESH_SECONDS = 15
HISTORY_RECORDS = 256
type HistoryKey = tuple[str, int, int | None, str, str]
type Masks = frozenset[tuple[int, str]]
type HistoryChecks = dict[HistoryKey, bool]
MASK_LIST = TypeAdapter(frozenset[tuple[int, str]])
ADMISSION_READ_SECONDS = 15
HISTORY_MODELS = {"launchplane.request", "launchplane.attempt", "launchplane.event"}
MODEL_METADATA_METHODS = {"fields_get", "get_view", "get_views"}
REQUEST_LINK_METHODS = {"action_file_issue", "action_issues"}
RPC_DENIALS = {
    "odoo.exceptions.AccessError": "This account cannot access the requested Launchplane record.",
    "odoo.exceptions.AccessDenied": "This account cannot access the requested Launchplane record.",
    "odoo.exceptions.MissingError": "The requested Launchplane record is unavailable.",
}
HISTORY_DETAILS = {
    "action",
    "answer",
    "asked_by",
    "build",
    "cancel_asked_by",
    "cancel_refused",
    "command",
    "did",
    "display_name",
    "error",
    "name",
    "outcome",
}
HISTORY_STATE = {
    "at",
    "asked_at",
    "cancel_asked_at",
    "ended",
    "ended_at",
    "expected_by",
    "generation",
    "jsonrpc",
    "lane",
    "product",
    "release_verdict",
    "retry_at",
    "stands",
    "wait_since",
    "work",
}


@dataclass
class HistoryReading:
    salt: str = field(default_factory=lambda: token_hex(32))
    masks: Masks = frozenset()
    refresh_at: float = 0
    verified: OrderedDict[str, None] = field(default_factory=OrderedDict[str, None])
    lock: Lock = field(default_factory=Lock)


@lru_cache(maxsize=64)
def history_reading(_key: HistoryKey) -> HistoryReading:
    return HistoryReading()


def fingerprint(value: str, salt: str) -> tuple[int, str]:
    return len(value), sha256((salt + value).encode()).hexdigest()


def mask_text(text: str, masks: Masks, salt: str) -> str:
    lengths = sorted({length for length, _digest in masks if 0 < length <= len(text)}, reverse=True)
    for length in lengths:
        for start in range(len(text) - length, -1, -1):
            if fingerprint(text[start : start + length], salt) in masks:
                text = text[:start] + SECRET_REMOVED + text[start + length :]
    return text


def masked(value: JsonValue, masks: Masks, salt: str) -> JsonValue:
    if isinstance(value, str):
        return mask_text(value, masks, salt)
    if isinstance(value, dict):
        return {mask_text(key, masks, salt): masked(item, masks, salt) for key, item in value.items()}
    if isinstance(value, list):
        return [masked(item, masks, salt) for item in value]
    return value


class MaskedGate(Gate):
    def __init__(self, masks: Masks, salt: str) -> None:
        super().__init__(process_secrets)
        self.masks = masks
        self.salt = salt

    @override
    def clean(self, value: JsonValue) -> JsonValue:
        return masked(super().clean(value), self.masks, self.salt)


def read_admission_gate(env: api.Environment, product: str, lane: str, target: Host, *, release: bool = False) -> MaskedGate:
    salt = token_hex(32)
    try:
        answer = call_operation(
            env,
            "admission_masks",
            {"product": product, "lane": lane, "host": target.id, "address": target.address, "salt": salt, "release": release},
            seconds=ADMISSION_READ_SECONDS * (2 if release else 1) + 1,
        )
        if answer.status == 200:
            return MaskedGate(MASK_LIST.validate_python(answer.body), salt)
    except (OperationsUnavailable, ValidationError) as error:
        raise ContainerHostError("The host's admission check did not answer.") from error
    raise ContainerHostError("The host's admission check did not answer.")


def masks_for_admission(env: api.Environment, arguments: dict[str, JsonValue]) -> JsonValue:
    from .hosts import lane_host

    product, lane = arguments["product"], arguments["lane"]
    if not isinstance(product, str) or not isinstance(lane, str):
        raise ValueError("The host check needs a product and lane.")
    target = lane_host(env, product, lane)
    if target is None or (target.id, target.address) != (arguments["host"], arguments["address"]):
        raise ContainerHostError("The lane's assigned host changed before the check.")
    return mask_answer(
        target, arguments["salt"], ADMISSION_READ_SECONDS, release=(env, product) if arguments.get("release") else None
    )


def install() -> None:
    process_secrets.note(os.environ.get(name, "") for name in ("PGPASSWORD", "LAUNCHPLANE_REGISTRY_PASSWORD"))
    clean_logs(process_secrets)
    install_pool_check()


@lru_cache(maxsize=1)
def install_pool_check() -> None:
    borrow = cast(
        Callable[[ConnectionPool, dict[str, object]], PsycoConnection],
        ConnectionPool.borrow,  # pyright: ignore[reportUnknownMemberType]
    )

    @wraps(borrow)
    def ready(self: ConnectionPool, connection_info: dict[str, object]) -> PsycoConnection:
        while True:
            connection = borrow(self, connection_info)
            # A new connection has already completed its PostgreSQL handshake.
            # noinspection PyProtectedMember
            if not connection._pool_last_used:  # pyright: ignore[reportPrivateUsage]
                return connection
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                connection.rollback()
            except OperationalError:
                self.give_back(connection, keep_in_pool=False)
            else:
                return connection

    ConnectionPool.borrow = ready


def launchplane_model() -> str | None:
    params = cast(dict[str, object], request.params)  # pyright: ignore[reportUnknownMemberType]
    name = (params or {}).get("model")
    return name if isinstance(name, str) and name.startswith("launchplane.") else None


def history_for_request(row: MoveRequest, body: JsonValue, checks: HistoryChecks | None = None) -> JsonValue:
    from .moves import request_host
    from .release_reviews import project_review_answer

    if isinstance(body, dict) and isinstance(answer := body.get("answer"), dict):
        body = dict(body)
        body["answer"] = project_review_answer(row.env, row.ids[0], answer)
    try:
        target = request_host(row)
    except ContainerHostError:
        target = None
    if target:
        answer = checked_history(row, target, body, checks if checks is not None else {})
        if answer is not None:
            return answer
    safe = safe_history(body)
    return saved_history(row, body, safe) if isinstance(safe, dict) and isinstance(body, dict) else safe


def saved_history(row: MoveRequest, body: dict[str, JsonValue], safe: dict[str, JsonValue]) -> dict[str, JsonValue]:
    for key in ("asked_by", "cancel_asked_by"):
        if isinstance(actor := body.get(key), str) and actor == row[key]:
            safe[key] = actor
    if (error := body.get("error")) == SECRET_REMOVED or (isinstance(error, str) and error in process_secrets.secrets_seen()):
        safe["error"] = SECRET_REMOVED
    if row.stands in ("working", "waiting"):
        keep_wait(row, body, safe)
    if body.get("next_actor") in ("Lane worker", "Control administrator"):
        safe["next_actor"] = body["next_actor"]
    return safe


def keep_wait(row: MoveRequest, body: dict[str, JsonValue], safe: dict[str, JsonValue]) -> None:
    from .requests import wait_fingerprint

    error = row.error
    saved = isinstance(error, str) and row.sudo()["wait_error_digest"] == wait_fingerprint(error)
    if saved and body.get("error") == error:
        safe["error"] = error
    if (reason := body.get("wait_reason")) and reason == row.wait_reason and (saved or reason != error):
        safe["wait_reason"] = reason


def checked_history(row: MoveRequest, target: Host, body: JsonValue, checks: HistoryChecks) -> JsonValue:
    key = (row.env.cr.dbname, row.env.uid, target.id, target.address, str(row.product) if row.release_changes else "")
    reading = history_reading(key)
    revision = sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    with reading.lock:
        if revision in reading.verified and monotonic() < reading.refresh_at:
            return masked(body, reading.masks, reading.salt)
        if key not in checks:
            refreshed = refresh_masks(row, target, reading.salt)
            checks[key] = refreshed is not None
            reading.refresh_at = monotonic() + HISTORY_FRESH_SECONDS
            if refreshed is not None:
                reading.masks |= refreshed
        if checks[key]:
            reading.verified[revision] = None
            reading.verified.move_to_end(revision)
            if len(reading.verified) > HISTORY_RECORDS:
                reading.verified.popitem(last=False)
        if revision in reading.verified:
            return masked(body, reading.masks, reading.salt)
    return None


def refresh_masks(row: MoveRequest, target: Host, salt: str) -> Masks | None:
    try:
        answer = call_operation(
            row.env,
            "history",
            {"number": row.ids[0], "host": target.id, "address": target.address, "salt": salt},
            seconds=HISTORY_READ_SECONDS * (2 if row.release_changes else 1) + 0.5,
        )
        return MASK_LIST.validate_python(answer.body) if answer.status == 200 else None
    except OperationsUnavailable, ValidationError:
        return None


def history_masks_for(env: api.Environment, arguments: dict[str, JsonValue]) -> JsonValue:
    from .moves import request_host
    from .requests import MoveRequest as RequestModel
    from .requests import records

    number = arguments["number"]
    if type(number) is not int:
        raise ValueError("History needs a request.")
    model = records(env, RequestModel)
    model.check_access("read")
    row = model.search([("id", "=", number)], limit=1)
    target = request_host(row) if row else None
    if target is None or (target.id, target.address) != (arguments["host"], arguments["address"]):
        raise ContainerHostError("The request's assigned host changed before the check.")
    return mask_answer(
        target, arguments["salt"], HISTORY_READ_SECONDS, release=(env, str(row.product)) if row.release_changes else None
    )


def mask_answer(target: Host, salt: JsonValue, seconds: int, *, release: tuple[api.Environment, str] | None = None) -> JsonValue:
    if not isinstance(salt, str) or len(salt) != 64 or len(bytes.fromhex(salt)) != 32:
        raise ValueError("Redaction needs a salt.")
    masks = read_host_masks(target, salt, seconds)
    if release is not None:
        masks |= production_masks(*release, target, salt, seconds)
    return [list(mask) for mask in sorted(masks)]


def production_masks(env: api.Environment, product: str, target: Host, salt: str, seconds: int) -> Masks:
    from .backup_work import ProductionStorage
    from .hosts import lane_host
    from .store import RequestStore

    host = target.connect(HostSecrets(), reading=True)
    with closing(host.client):
        source = ProductionStorage.for_product(RequestStore(env.registry, Gate(host)), product)
        if source is not None:
            with source.open(host, maintenance=True) as production:
                production.client.api.timeout = seconds
                production.inventory_deadline = monotonic() + seconds
                return frozenset(fingerprint(secret, salt) for secret in production.read_secrets() if secret)
    other = lane_host(env, product, "production")
    if other is not None and other.address != target.address:
        return read_host_masks(other, salt, seconds)
    return frozenset()


def read_host_masks(target: Host, salt: str, seconds: int) -> Masks:
    try:
        host = target.connect(HostSecrets(), reading=True)
        with closing(host.client):
            host.client.api.timeout = seconds
            host.inventory_deadline = monotonic() + seconds
            return frozenset(fingerprint(secret, salt) for secret in host.read_secrets() if secret)
    except (DockerException, OSError) as error:
        raise ContainerHostError("Launchplane could not check this host for history redaction.") from error


def safe_history(value: JsonValue, name: str = "") -> JsonValue:
    if isinstance(value, list):
        return [safe_history(item, name) for item in value]
    if isinstance(value, str):
        return value if name in HISTORY_STATE else None
    if not isinstance(value, dict):
        return value
    answer = {key: None if key in HISTORY_DETAILS else safe_history(item, key) for key, item in value.items()}
    if value.get("wait_reason"):
        answer["wait_reason"] = "Launchplane could not check this request's host details."
    if value.get("next_actor"):
        answer["next_actor"] = "Control administrator"
    return answer


def rpc_history(body: JsonValue, env: api.Environment, model: str, method: object) -> JsonValue:
    if not isinstance(body, dict) or "result" not in body:
        return safe_rpc_error(body)
    if isinstance(method, str) and (
        method in MODEL_METADATA_METHODS or (model == "launchplane.request" and method in REQUEST_LINK_METHODS)
    ):
        return body
    result = body["result"]
    return body | {"result": rpc_history_rows(result, env, model)}


def safe_rpc_error(body: JsonValue) -> JsonValue:
    base = safe_history(body)
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or not isinstance(base, dict):
        return base
    details = error.get("data")
    name = details.get("name") if isinstance(details, dict) else None
    code = error.get("code")
    if not isinstance(name, str) or name not in RPC_DENIALS:
        name = "odoo.exceptions.UserError"
    message = RPC_DENIALS.get(name, "Launchplane could not complete this request.")
    base["error"] = {"code": code if type(code) is int else 200, "message": message, "data": {"name": name, "message": message}}
    return base


def rpc_history_rows(result: JsonValue, env: api.Environment, model: str) -> JsonValue:
    if isinstance(result, dict) and "records" in result:
        return result | {"records": rpc_history_rows(result["records"], env, model)}
    if not isinstance(result, list):
        return safe_history(result)
    ids = [row["id"] for row in result if isinstance(row, dict) and type(row.get("id")) is int]
    records = env[model].search([("id", "in", ids)]) if ids else env[model]
    origins: dict[int, MoveRequest] = {}
    checks: HistoryChecks = {}
    for row in records:
        origin = row if model == "launchplane.request" else row.sudo()
        if model == "launchplane.event":
            origin = origin["attempt_id"]
        if model != "launchplane.request":
            origin = origin["request_id"]
        origins[row.ids[0]] = cast("MoveRequest", origin)
    return [
        history_for_request(origin, row, checks)
        if isinstance(row, dict) and isinstance(number := row.get("id"), int) and (origin := origins.get(number))
        else safe_history(row)
        for row in result
    ]


def clean_rpc_response(response: http.Response, model: str) -> None:
    media_type = response.headers.get("Content-Type", "")  # pyright: ignore[reportUnknownMemberType]
    if not media_type.startswith("application/json"):
        return
    if model in HISTORY_MODELS:
        body = json.loads(response.get_data())  # pyright: ignore[reportUnknownMemberType]
        params = cast(dict[str, object], request.params)  # pyright: ignore[reportUnknownMemberType]
        body = rpc_history(body, request.env, model, params.get("method")) if request.env is not None else safe_history(body)
        response.set_data(json.dumps(body).encode())  # pyright: ignore[reportUnknownMemberType]
    secrets = process_secrets.secrets_seen()
    if secrets:
        response.set_data(cleaned_body(response.get_data(), media_type, secrets))  # pyright: ignore[reportUnknownMemberType]


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    @classmethod
    def _post_dispatch(cls, response: http.Response) -> None:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        super()._post_dispatch(response)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        model = launchplane_model()
        if model:
            clean_rpc_response(response, model)

    @classmethod
    def _handle_error(cls, exception: Exception) -> http.Response | HTTPException:
        # noinspection PyUnnecessaryCast
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        if incoming.path.lstrip("/").partition("/")[0] in {"lanes", "launchplane", "requests", "running"}:
            status = getattr(exception, "code", None) or getattr(exception, "http_status", HTTPStatus.INTERNAL_SERVER_ERROR)
            return request.make_json_response(  # pyright: ignore[reportUnknownMemberType]
                {"error": "Launchplane could not complete this request."}, status=status, headers=[("Cache-Control", "no-store")]
            )
        # noinspection PyProtectedMember,PyUnresolvedReferences
        response = super()._handle_error(exception)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(response, http.Response) and (model := launchplane_model()):
            clean_rpc_response(response, model)
        return response  # pyright: ignore[reportUnknownVariableType]
