from datetime import UTC, datetime
from http import HTTPStatus

from odoo import http
from odoo.http import request

from .inventory import HostUnreadable, read_running


def json_response(body: object, status: HTTPStatus = HTTPStatus.OK) -> http.Response:
    return request.make_json_response(body, status=status, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]


class Launchplane(http.Controller):
    @http.route("/running", type="http", auth="public", methods=["GET"], readonly=True, save_session=False)
    def running(self) -> http.Response:
        try:
            body = read_running()
        except HostUnreadable as error:
            return json_response({"read_at": datetime.now(UTC).isoformat(), "error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
        return http.Response(body, content_type="application/json", headers=[("Cache-Control", "no-store")])

    @http.route("/requests", type="http", auth="public", methods=["GET"], readonly=True, save_session=False)
    def requests(self) -> http.Response:
        return json_response({"error": "This addon cannot read the request record yet."}, HTTPStatus.NOT_IMPLEMENTED)

    @http.route(
        "/requests/<int:request_id>/cancel", type="json2", auth="public", methods=["POST"], readonly=True, save_session=False
    )
    def cancel(self, request_id: int) -> http.Response:
        return json_response({"error": f"This addon cannot cancel request {request_id} yet."}, HTTPStatus.NOT_IMPLEMENTED)
