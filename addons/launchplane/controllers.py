from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Protocol, cast

from odoo import api, http
from odoo.http import request

from .inventory import HostUnreadable, read_running
from .requests import MoveRequest, as_request, records, with_history


class IncomingHTTP(Protocol):
    headers: Mapping[str, str]
    args: Mapping[str, str]
    environ: MutableMapping[str, Any]


class RoutedRequest(Protocol):
    db: str | None
    env: api.Environment
    httprequest: IncomingHTTP


current = cast(RoutedRequest, cast(object, request))


def json_response(body: object, status: HTTPStatus = HTTPStatus.OK) -> http.Response:
    return request.make_json_response(body, status=status, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]


def authenticate_reader() -> None:
    if current.httprequest.headers.get("Authorization"):
        current.env["ir.http"]._auth_method_bearer({"bearer_scope": "launchplane"})  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


class Launchplane(http.Controller):
    @http.route("/running", type="http", auth="none", methods=["GET"], readonly=True, save_session=False)
    def running(self) -> http.Response:
        try:
            if current.db:
                authenticate_reader()
            body = read_running(current.env if current.db else None)
        except HostUnreadable as error:
            return json_response({"read_at": datetime.now(UTC).isoformat(), "error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
        return http.Response(body, content_type="application/json", headers=[("Cache-Control", "no-store")])

    @http.route("/requests", type="http", auth="none", methods=["GET"], readonly=True, save_session=False)
    def requests(self) -> http.Response:
        if not current.db:
            return json_response({"error": "Launchplane's record could not be reached."}, HTTPStatus.SERVICE_UNAVAILABLE)
        authenticate_reader()
        model = records(current.env, MoveRequest)
        if not current.env.uid or not model.has_access("read"):
            return json_response({"unfinished": [], "ended": []})
        unfinished = model.search([("stands", "in", ["waiting", "working"])])
        ended = model.search([("stands", "not in", ["waiting", "working"])], order="ended_at desc, id desc", limit=20)
        return json_response(
            {
                "unfinished": [with_history(row).model_dump(mode="json") for row in unfinished],
                "ended": [as_request(row).model_dump(mode="json") for row in ended],
            }
        )
