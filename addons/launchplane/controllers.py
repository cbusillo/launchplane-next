import os
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol, cast

from odoo import api, http
from odoo.http import request

from .inventory import HostUnreadable, read_running
from .requests import MoveRequest, as_request, records, with_history


class Credential(Protocol):
    type: str
    token: str | None


class IncomingHTTP(Protocol):
    authorization: Credential | None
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
        # noinspection PyProtectedMember,PyUnresolvedReferences
        current.env["ir.http"]._auth_method_bearer({"bearer_scope": "launchplane"})  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


class Launchplane(http.Controller):
    @http.route("/launchplane/build", type="http", auth="public", methods=["GET"], readonly=True, save_session=False)
    def serving_build(self) -> http.Response:
        if not (build := os.environ.get("LAUNCHPLANE_CONTROL_BUILD")):
            return json_response({"error": "This deployment has no control build binding."}, HTTPStatus.NOT_FOUND)
        slot = os.environ["LAUNCHPLANE_CONTROL_SLOT"]
        own = records(current.env, MoveRequest).sudo().search([("generation", "=", slot)], limit=1)
        if own and own.stands in ("cancelled", "failed", "replaced"):
            return json_response({"error": "This private control candidate is no longer needed."}, HTTPStatus.GONE)
        return json_response(
            {
                "build": build,
                "slot": os.environ.get("LAUNCHPLANE_CONTROL_SLOT"),
                "revision": Path("/opt/project/revision").read_text().strip(),
            }
        )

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
        credential = current.httprequest.authorization
        if credential is None or credential.type != "bearer" or not credential.token:
            return json_response({"error": "Sign in to see requests."}, HTTPStatus.UNAUTHORIZED)
        if not current.db:
            return json_response({"error": "Launchplane's record could not be reached."}, HTTPStatus.SERVICE_UNAVAILABLE)
        authenticate_reader()
        model = records(current.env, MoveRequest)
        if not current.env.uid or not model.has_access("read"):
            return json_response({"error": "You cannot read these requests."}, HTTPStatus.FORBIDDEN)
        unfinished = model.search([("stands", "in", ["waiting", "working"])])
        ended = model.search([("stands", "not in", ["waiting", "working"])], order="ended_at desc, id desc", limit=20)
        return json_response(
            {
                "unfinished": [with_history(row).model_dump(mode="json") for row in unfinished],
                "ended": [as_request(row).model_dump(mode="json") for row in ended],
            }
        )
