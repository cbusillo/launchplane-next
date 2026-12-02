from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http import HTTPStatus
from time import monotonic
from typing import TYPE_CHECKING, cast

from docker.errors import DockerException
from odoo import api, http, models
from odoo.http import request
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Request

from launchplane.docker_answers import ContainerHostError
from launchplane.host_secrets import HostSecrets
from launchplane.secret_boundary import JsonValue, clean_logs, cleaned_body

if TYPE_CHECKING:
    from .hosts import Host

process_secrets = HostSecrets()
HISTORY_MODELS = {"launchplane.request", "launchplane.attempt", "launchplane.event"}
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


def install() -> None:
    process_secrets.note(os.environ.get(name, "") for name in ("PGPASSWORD", "LAUNCHPLANE_REGISTRY_PASSWORD"))
    clean_logs(process_secrets)


def launchplane_model() -> str | None:
    params = cast(dict[str, object], request.params)  # pyright: ignore[reportUnknownMemberType]
    name = (params or {}).get("model")
    return name if isinstance(name, str) and name.startswith("launchplane.") else None


def history_for(env: api.Environment, body: JsonValue) -> JsonValue:
    if history_secrets_read(env):
        return body
    return safe_history(body)


def history_for_host(body: JsonValue, target: Host | None) -> JsonValue:
    return body if target and read_host_secrets(target) else safe_history(body)


def history_secrets_read(env: api.Environment) -> bool:
    from .hosts import attached_hosts, host_connection
    from .people import visible_products

    try:
        hosts = [host_connection(row) for row in attached_hosts(env, visible_products(env))]
    except ContainerHostError:
        return False

    if not hosts:
        return False
    with ThreadPoolExecutor(max_workers=4) as workers:
        return all(list(workers.map(read_host_secrets, hosts)))


def read_host_secrets(target: Host) -> bool:
    try:
        host = target.connect(process_secrets)
        with closing(host.client):
            host.client.api.timeout = 2
            host.inventory_deadline = monotonic() + 2
            host.read_secrets()
        return True
    except ContainerHostError, DockerException, OSError:
        return False


def safe_history(value: JsonValue, field: str = "") -> JsonValue:
    if isinstance(value, list):
        return [safe_history(item, field) for item in value]
    if isinstance(value, str):
        return value if field in HISTORY_STATE else None
    if not isinstance(value, dict):
        return value
    answer = {key: None if key in HISTORY_DETAILS else safe_history(item, key) for key, item in value.items()}
    if value.get("wait_reason"):
        answer["wait_reason"] = "Launchplane cannot reach a host to check its request details."
    if value.get("next_actor"):
        answer["next_actor"] = "Control administrator"
    return answer


def clean_rpc_response(response: http.Response, model: str) -> None:
    media_type = response.headers.get("Content-Type", "")  # pyright: ignore[reportUnknownMemberType]
    if not media_type.startswith("application/json"):
        return
    if model in HISTORY_MODELS:
        body = json.loads(response.get_data())  # pyright: ignore[reportUnknownMemberType]
        body = history_for(request.env, body) if request.env is not None else safe_history(body)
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
