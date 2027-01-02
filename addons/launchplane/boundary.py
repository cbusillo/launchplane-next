from __future__ import annotations

import json
import logging
import os
import re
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
from typing import TYPE_CHECKING, Any, cast, override

from docker.errors import DockerException
from odoo import api, http, models
from odoo.exceptions import AccessDenied, AccessError, MissingError, UserError
from odoo.http import request
from odoo.sql_db import ConnectionPool, PsycoConnection
from psycopg2 import OperationalError
from pydantic import TypeAdapter, ValidationError
from werkzeug.exceptions import HTTPException, NotFound, Unauthorized
from werkzeug.wrappers import Request

from launchplane.docker_answers import ContainerHostError
from launchplane.host_secrets import HostSecrets
from launchplane.instance import TEST_KEY, is_test_copy
from launchplane.record import Gate, Stands
from launchplane.seat_door import is_open_to_seats, seat_refusal
from launchplane.secret_boundary import SECRET_REMOVED, JsonValue, clean_logs, cleaned_body, cleaned_value
from launchplane.worker import UNANSWERED

from .operations import ApiKeys, OperationsUnavailable, call_operation
from .people import SEAT_SCOPE, can_work_on, has_only_a_key, is_for_own_sessions, is_seat, seat_scope

if TYPE_CHECKING:
    from .controllers import RoutedRequest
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
ONLY_TEST_KEYS = (
    "This copy doesn't take this key. Testing and previews take only a seat's test key, from the file that ends in .test. "
    "If you sent that one, either this copy was made before the key, or the key was replaced or its seat turned off. "
    "Ask the control operator to refresh Testing, or to delete this preview with its data so it opens again."
)
A_TEST_KEY = "This is a seat's test key. It works only on Testing and previews. Send the seat's own key here."
UNKNOWN_KEY = "Launchplane doesn't take this key. It was replaced, its seat was turned off, or it was never made here."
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
    if not can_work_on(env, product):
        raise AccessError(env._("This account cannot access the requested Launchplane record."))  # pyright: ignore[reportUnknownMemberType]
    target = lane_host(env, product, lane)
    if target is None or (target.id, target.address) != (arguments["host"], arguments["address"]):
        raise ContainerHostError("The lane's assigned host changed before the check.")
    return mask_answer(
        target, arguments["salt"], ADMISSION_READ_SECONDS, release=(env, product) if arguments.get("release") else None
    )


# A sign-in callback carries its tokens after the "?", and Odoo adds the start of a key or session. The rest names the page
# and the data call. A part of the path that isn't a plain word or number may be a secret, so it is hidden.
REQUEST_LINE = (
    '"%(page)s HTTP/?" %(http_response_status)s %(http_response_body)s %(query_count)s'
    " %(query_time).3f %(remaining_time).3f %(cursor_mode)s"
)
PLAIN_PART = re.compile(r"(?:[a-z][a-z_.-]{0,60}(?:-[0-9]{1,6})?|[0-9]{1,9})?")
DATA_CALL = re.compile(r"#[a-z_]+(?:[.][a-z0-9_]+)+$")


def page_of(request_line: str) -> str:
    method, target, *_ = [*request_line.split(" "), "-"]
    path = re.split("[?#]", target, maxsplit=1)[0]
    parts = [part if PLAIN_PART.fullmatch(part) else "*" for part in path.split("/")]
    called = DATA_CALL.search(target)
    return f"{method} {'/'.join(parts)}{called[0] if called else ''}"


def name_only_the_page(record: logging.LogRecord) -> bool:
    if hasattr(record, "http_request_line"):
        shown = vars(record) | {"page": page_of(vars(record)["http_request_line"])}
        record.msg = vars(record)["colored_message"] = f"- {REQUEST_LINE % shown}"
    return True


def install() -> None:
    process_secrets.note(os.environ.get(name, "") for name in ("PGPASSWORD", "LAUNCHPLANE_REGISTRY_PASSWORD"))
    requests = logging.getLogger("odoo.http.server")
    # The log layout every Odoo site starts with can't name the page, so here these lines go the ordinary way again.
    requests.handlers.clear()
    requests.propagate = True
    requests.addFilter(name_only_the_page)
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
    if not name:
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        if incoming.path.startswith(("/json/2/", "/web/dataset/call_kw/")):
            name = incoming.path.rsplit("/", 2)[-2]
    return name if isinstance(name, str) and name.startswith("launchplane.") else None


def history_for_request(row: MoveRequest, body: JsonValue, checks: HistoryChecks | None = None) -> JsonValue:
    from .release_reviews import project_review_answer

    if isinstance(body, dict) and isinstance(answer := body.get("answer"), dict):
        body = dict(body)
        body["answer"] = project_review_answer(row.env, row.ids[0], answer)
    return mask_history(row, body, checks if checks is not None else {}) if isinstance(body, dict) else safe_history(body)


def mask_history(row: MoveRequest, body: dict[str, JsonValue], checks: HistoryChecks) -> dict[str, JsonValue]:
    from .moves import request_host

    # A copy has no server to ask what to hide. The key scan passed before it opened.
    if is_test_copy():
        return cast(dict[str, JsonValue], cleaned_value(body, process_secrets.secrets_seen()))
    try:
        target = request_host(row)
    except ContainerHostError:
        target = None
    if target:
        answer = checked_history(row, target, body, checks)
        if isinstance(answer, dict):
            return cast(dict[str, JsonValue], cleaned_value(answer, process_secrets.secrets_seen()))
    safe = cast(dict[str, JsonValue], safe_history(body))
    return cast(dict[str, JsonValue], cleaned_value(saved_history(row, body, safe), process_secrets.secrets_seen()))


def saved_history(row: MoveRequest, body: dict[str, JsonValue], safe: dict[str, JsonValue]) -> dict[str, JsonValue]:
    for key in ("asked_by", "cancel_asked_by"):
        if isinstance(actor := body.get(key), str) and actor == row[key]:
            safe[key] = actor
    if (error := body.get("error")) == SECRET_REMOVED or (isinstance(error, str) and error in process_secrets.secrets_seen()):
        safe["error"] = SECRET_REMOVED
    elif isinstance(error, str) and UNANSWERED in error:
        safe["error"] = UNANSWERED
    if row.stands in ("working", "waiting"):
        keep_wait(row, body, safe)
    if body.get("next_actor") in ("Lane worker", "Control administrator"):
        safe["next_actor"] = body["next_actor"]
    return safe


def keep_wait(row: MoveRequest, body: dict[str, JsonValue], safe: dict[str, JsonValue]) -> None:
    from .requests import wait_fingerprint

    error = row.sudo()["saved_error"]
    saved = isinstance(error, str) and row.sudo()["wait_error_digest"] == wait_fingerprint(error)
    if saved and body.get("error") == error:
        safe["error"] = error
    if (reason := body.get("wait_reason")) and reason == row.wait_reason and (saved or reason != row.error):
        safe["wait_reason"] = reason


def checked_history(row: MoveRequest, target: Host, body: JsonValue, checks: HistoryChecks) -> JsonValue:
    key = (
        row.env.cr.dbname,
        row.env.uid,
        target.id,
        target.address,
        str(row.product) if row.sudo()["saved_release_changes"] else "",
    )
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
            seconds=HISTORY_READ_SECONDS * (2 if row.sudo()["saved_release_changes"] else 1) + 0.5,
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
        target,
        arguments["salt"],
        HISTORY_READ_SECONDS,
        release=(env, str(row.product)) if row.sudo()["saved_release_changes"] else None,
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
            with source.open(host, reading=True) as production:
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
        return value if name in HISTORY_STATE or (name == "ended" and value in (*Stands, "unfinished")) else None
    if not isinstance(value, dict):
        return value
    answer = {key: None if key in HISTORY_DETAILS else safe_history(item, key) for key, item in value.items()}
    if value.get("wait_reason"):
        answer["wait_reason"] = "Launchplane could not check this request's host details."
    if value.get("next_actor"):
        answer["next_actor"] = "Control administrator"
    return answer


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


def clean_rpc_response(response: http.Response, model: str) -> None:
    media_type = response.headers.get("Content-Type", "")  # pyright: ignore[reportUnknownMemberType]
    if not media_type.startswith("application/json"):
        return
    if model in HISTORY_MODELS:
        body: JsonValue = json.loads(response.get_data())  # pyright: ignore[reportUnknownMemberType]
        if isinstance(body, dict) and "error" in body:
            response.set_data(json.dumps(safe_rpc_error(body)).encode())  # pyright: ignore[reportUnknownMemberType]
    secrets = process_secrets.secrets_seen()
    if secrets:
        response.set_data(cleaned_body(response.get_data(), media_type, secrets))  # pyright: ignore[reportUnknownMemberType]


SEAT_RPC_READ_MODELS = {
    "launchplane.product",
    "launchplane.lane",
    "launchplane.lane.registration",
    "launchplane.instance",
    "launchplane.data.set",
    "launchplane.host",
    "launchplane.backup",
    "launchplane.request",
    "launchplane.attempt",
    "launchplane.event",
    "launchplane.question",
    "launchplane.decision",
    "launchplane.turn",
}
SEAT_RPC_READ = {"search", "search_count", "search_read", "read", "fields_get"}
SEAT_RPC_WRITE = {
    ("launchplane.product", "assign_lane_host"),
    ("launchplane.assistant.wait", "read_chat"),
    ("launchplane.assistant.wait", "answer"),
    ("launchplane.question", "create"),
    ("launchplane.question", "message_post"),
    ("launchplane.question", "withdraw"),
    ("launchplane.decision", "create"),
}


def check_seat_rpc(env: api.Environment, params: dict[str, object]) -> None:
    model, method = params.get("__model__"), params.get("__method__")
    if not isinstance(model, str) or not isinstance(method, str):
        raise AccessDenied()
    if (model, method) not in SEAT_RPC_WRITE and (model not in SEAT_RPC_READ_MODELS or method not in SEAT_RPC_READ):
        raise AccessDenied()
    ids = params.get("ids", ())
    context: object = params.get("context", dict[str, object]())
    if not isinstance(ids, (list, tuple)) or not isinstance(context, dict):
        raise AccessDenied()
    requested = cast(list[object], ids)
    if any(type(number) is not int or number < 1 for number in requested):
        raise AccessDenied()
    numbers = set(cast(list[int], requested))
    # noinspection PyUnnecessaryCast
    rows = env[model].with_context(cast(dict[str, object], context))  # pyright: ignore[reportUnknownMemberType]
    if numbers and rows.search_count([("id", "in", sorted(numbers))]) != len(numbers):
        raise AccessDenied()


# The door asks here first whether it may pass a call on, and says which.
def asked_through_the_door(incoming: Request) -> str:
    return incoming.headers.get("X-Asked-For", "") if incoming.path == "/launchplane/seat" else incoming.path


def opens_to_own_sessions(path: str) -> bool:
    return path in {"/agent-session/connect", "/agent-session/line"} or path.startswith(("/seat-files/chat-", "/session-pictures/"))


# Launchplane calls itself too, and no door sees that. The proxy in front always says whom it asks for.
def comes_from_outside(incoming: Request) -> bool:
    return "HTTP_X_FORWARDED_FOR" in incoming.environ or incoming.environ.get("REMOTE_ADDR") not in ("127.0.0.1", "::1")


# A copy has no front door, so it refuses by itself what the live site's door refuses, in the same words.
def is_closed_to_this_seat(env: api.Environment, incoming: Request) -> bool:
    key = bearer_key(incoming.headers.get("Authorization", ""))
    if not (key and is_test_copy() and comes_from_outside(incoming)):
        return False
    if is_open_to_seats(incoming.method, incoming.environ.get("REQUEST_URI") or incoming.path):
        return False
    keys = cast(ApiKeys, cast(object, env["res.users.apikeys"].sudo()))  # pyright: ignore[reportUnknownMemberType]
    # noinspection PyProtectedMember
    return has_only_a_key(env(user=keys._check_credentials(scope=TEST_KEY, key=key) or 0))  # pyright: ignore[reportPrivateUsage]


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    # Before Odoo looks for a page, so that one that doesn't exist gets the door's answer too.
    @classmethod
    def _match(cls, path_info: str) -> object:
        # noinspection PyUnnecessaryCast
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        if is_closed_to_this_seat(cast(api.Environment, request.env), incoming):
            answer = request.make_json_response(seat_refusal(), status=HTTPStatus.NOT_FOUND, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]
            raise HTTPException(response=answer)
        return super()._match(path_info)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    @classmethod
    def _authenticate_explicit(cls, routing: dict[str, Any]) -> None:
        super()._authenticate_explicit(routing)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if cast("RoutedRequest", cast(object, request)).session.uid and has_only_a_key(request.env):
            raise AccessDenied()

    @classmethod
    def _auth_method_bearer(cls, routing: dict[str, Any]) -> None:
        # noinspection PyUnnecessaryCast
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        json2 = routing.get("bearer_scope") == "rpc" and incoming.path.startswith("/json/2/")
        for_seats = dict(routing, bearer_scope=seat_scope())
        try:
            super()._auth_method_bearer(for_seats if routing.get("bearer_scope") == SEAT_SCOPE else routing)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        except Unauthorized:
            if not json2 or "Authorization" not in incoming.headers:
                raise
            super()._auth_method_bearer(for_seats)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            if not is_seat(request.env):
                raise
        if is_seat(request.env) and not json2 and routing.get("bearer_scope") != SEAT_SCOPE:
            raise AccessDenied()
        if is_for_own_sessions(request.env) and not opens_to_own_sessions(asked_through_the_door(incoming)):
            raise AccessDenied()

    @classmethod
    def _dispatch(cls, endpoint: Callable[..., object]) -> object:
        # noinspection PyUnnecessaryCast
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        env = request.env
        if env and incoming.path.startswith("/json/2/") and is_seat(env):
            check_seat_rpc(env, cast(dict[str, object], request.params))  # pyright: ignore[reportUnknownMemberType]
        return super()._dispatch(endpoint)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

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
        if incoming.path.startswith("/json/2/") and is_seat(request.env):
            return seat_rpc_error(exception, incoming.path)
        ours = incoming.path.lstrip("/").partition("/")[0] in {
            "decisions",
            "lanes",
            "launchplane",
            "people",
            "requests",
            "running",
            "seat-files",
            "session-pictures",
        }
        key = bearer_key(incoming.headers.get("Authorization", "")) if ours or incoming.path.startswith("/json/2/") else ""
        if key and isinstance(exception, Unauthorized):
            return refused_key(cast(api.Environment, request.env), key)
        if ours:
            status = getattr(exception, "code", None) or getattr(exception, "http_status", HTTPStatus.INTERNAL_SERVER_ERROR)
            return request.make_json_response(  # pyright: ignore[reportUnknownMemberType]
                {"error": "Launchplane could not complete this request."}, status=status, headers=[("Cache-Control", "no-store")]
            )
        # noinspection PyProtectedMember,PyUnresolvedReferences
        response = super()._handle_error(exception)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(response, http.Response) and (model := launchplane_model()):
            clean_rpc_response(response, model)
        return response  # pyright: ignore[reportUnknownVariableType]


def bearer_key(authorization: str) -> str:
    kind, _, key = authorization.partition(" ")
    return key.strip() if kind.lower() == "bearer" else ""


def refused_key(env: api.Environment, key: str) -> http.Response:
    keys = cast(ApiKeys, cast(object, env["res.users.apikeys"].sudo()))  # pyright: ignore[reportUnknownMemberType]
    if is_test_copy():
        message = ONLY_TEST_KEYS
    # noinspection PyProtectedMember
    elif keys._check_credentials(scope=TEST_KEY, key=key):  # pyright: ignore[reportPrivateUsage]
        message = A_TEST_KEY
    else:
        message = UNKNOWN_KEY
    body = {"error": message}
    return request.make_json_response(body, status=HTTPStatus.UNAUTHORIZED, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]


def seat_rpc_error(error: Exception, path: str) -> http.Response:
    if isinstance(error, (AccessError, AccessDenied, MissingError, NotFound)):
        status = HTTPStatus.FORBIDDEN
        message = "This account cannot access the requested Launchplane record."
    elif isinstance(error, UserError) and (
        path.startswith(("/json/2/launchplane.question/", "/json/2/launchplane.decision/", "/json/2/launchplane.assistant.wait/"))
        or path == "/json/2/launchplane.product/assign_lane_host"
    ):
        status = HTTPStatus.UNPROCESSABLE_CONTENT
        message = str(error)
    else:
        status = getattr(error, "code", None) or getattr(error, "http_status", HTTPStatus.INTERNAL_SERVER_ERROR)
        message = "Launchplane could not complete this request."
    safe = cleaned_value(message, process_secrets.secrets_seen())
    return request.make_json_response({"message": safe}, status=status, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]
