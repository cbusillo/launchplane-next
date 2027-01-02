import json
import re
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol, cast

from odoo import api, http, models
from odoo.http import request
from werkzeug.datastructures import MIMEAccept
from werkzeug.exceptions import NotFound, Unauthorized

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import CONTROL_PRODUCT_PAGE
from launchplane.secret_boundary import JsonValue, cleaned_value

from .boundary import HistoryChecks, bearer_key, history_for_request, process_secrets, refused_key
from .client import is_client
from .inventory import InventoryUnavailable, read_running
from .people import has_only_a_key, is_director
from .reports import product_named
from .requests import MoveRequest, as_request, readable_links, records, with_history

RELEASE_REVISION = Path("/opt/project/revision")


class IncomingHTTP(Protocol):
    path: str
    headers: Mapping[str, str]
    accept_mimetypes: MIMEAccept
    environ: MutableMapping[str, Any]
    content_length: int | None
    method: str

    def get_data(self) -> bytes: ...


class ReaderSession(Protocol):
    uid: int | None
    sid: str


class RoutedRequest(Protocol):
    session: ReaderSession

    def update_env(self, *, user: int) -> None: ...

    def csrf_token(self) -> str: ...

    db: str | None
    env: api.Environment
    httprequest: IncomingHTTP


current = cast(RoutedRequest, cast(object, request))


def json_response(body: object, status: HTTPStatus = HTTPStatus.OK) -> http.Response:
    safe = cleaned_value(cast(JsonValue, body), process_secrets.secrets_seen())
    if not request:
        return http.Response(
            json.dumps(safe), status=status, content_type="application/json", headers=[("Cache-Control", "no-store")]
        )
    return request.make_json_response(safe, status=status, headers=[("Cache-Control", "no-store")])  # pyright: ignore[reportUnknownMemberType]


def allow_reader(response: http.Response, origin: str) -> http.Response:
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Vary"] = "Origin"
    return response


_bearer_route = partial(http.route, auth="bearer", bearer_scope="launchplane")  # pyright: ignore[reportArgumentType]
bearer_get = partial(_bearer_route, type="http", methods=["GET"], readonly=True)
bearer_post = partial(_bearer_route, type="json2", methods=["POST"])
# The call is the file, and a key is no browser's sign-in that another page could borrow.
bearer_file = partial(_bearer_route, type="http", methods=["POST"], csrf=False)


def prefers_html() -> bool:
    return current.httprequest.accept_mimetypes.best_match(("application/json", "text/html")) == "text/html"


def browser_problem(title: str, message: str, status: HTTPStatus, *, link: str = "", label: str = "") -> http.Response:
    response = request.render(  # pyright: ignore[reportUnknownMemberType]
        "launchplane.client_problem",
        {"title": title, "message": message, "link": link, "label": label},
        status=status.value,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def has_browser_session() -> bool:
    return current.session.uid == current.env.uid and "Authorization" not in current.httprequest.headers


# Authentik is asked again each day, so a Client taken out of the group is shut out within one.
def signed_in_lately(user: models.BaseModel) -> bool:
    at = user["login_date"]
    return isinstance(at, datetime) and datetime.now(UTC).replace(tzinfo=None) - at < timedelta(days=1)


def product_form_path(env: api.Environment, number: int) -> str:
    action = env.ref("launchplane.action_products").sudo()
    return f"/odoo/{action['path']}/{number}"


# A Client with one site starts on it. With more, the list says which one waits for them.
def client_home(env: api.Environment) -> str:
    sites = env["launchplane.product"].search([], limit=2)
    if len(sites) == 1:
        return product_form_path(env, sites.ids[0])
    return f"/odoo/{env.ref('launchplane.action_products').sudo()['path']}"


# Under its site, so Odoo's own way back leads there.
def question_path(product: models.BaseModel, number: int) -> str:
    action = product.env.ref("launchplane.action_client_questions").sudo()
    return f"{product_form_path(product.env, product.ids[0])}/{action['path']}/{number}"


def open_question(number: int) -> http.Response:
    env = current.env
    question = env["launchplane.client.question"].search([("id", "=", number)])
    if not question and not prefers_html():
        return json_response({"error": "Review unavailable."}, HTTPStatus.NOT_FOUND)
    path = question_path(question["product_id"], number) if question else client_home(env)
    return http.Response(status=HTTPStatus.SEE_OTHER, headers={"Location": path})


class Launchplane(http.Controller):
    # Links to the lists that were here before are still in people's messages.
    @http.route(["/release-reviews", "/change-reviews"], type="http", auth="user", methods=["GET"])
    def open_home(self) -> http.Response:
        return http.Response(status=HTTPStatus.SEE_OTHER, headers={"Location": client_home(current.env)})

    @http.route(CONTROL_PRODUCT_PAGE, type="http", auth="user", methods=["GET"], readonly=True)
    def control_product(self) -> http.Response:
        env = current.env
        products = env["launchplane.product"]
        if not products.has_access("read"):
            raise NotFound()
        product = product_named(env, CONTROL_PRODUCT)
        if not product:
            raise NotFound()
        return http.Response(status=303, headers={"Location": product_form_path(env, product.ids[0])})

    @http.route("/launchplane/release-status", type="http", auth="none", methods=["GET"], save_session=False)
    def release_revision(self, revision: str = "") -> http.Response:
        if revision != "1":
            raise NotFound
        try:
            found = RELEASE_REVISION.read_text().strip()
        except OSError:
            found = ""
        if not re.fullmatch(r"[0-9a-f]{40}", found):
            return http.Response("The serving revision could not be read.", status=HTTPStatus.SERVICE_UNAVAILABLE)
        return http.Response(found, content_type="text/plain", headers={"Cache-Control": "no-store"})

    @http.route("/launchplane/session", type="http", auth="public", methods=["GET"], readonly=True, save_session=False)
    def check_session(self) -> http.Response:
        env = current.env
        status = HTTPStatus.UNAUTHORIZED
        if current.session.uid and current.session.uid == env.uid:
            client = is_client(env)
            if not client or signed_in_lately(env.user):
                welcome = client or is_director(env)
                status = HTTPStatus.NO_CONTENT if welcome else HTTPStatus.FORBIDDEN
        return http.Response(status=status, headers=[("Cache-Control", "no-store")])

    # The seat address asks this before it passes a call on.
    @bearer_get("/launchplane/seat")
    def check_seat(self) -> http.Response:
        status = HTTPStatus.NO_CONTENT if has_only_a_key(current.env) else HTTPStatus.FORBIDDEN
        return http.Response(status=status, headers=[("Cache-Control", "no-store")])

    @http.route("/<any(decisions,running,requests):_collection>", type="http", auth="none", methods=["GET"], save_session=False)
    def unavailable(self, _collection: str) -> http.Response:
        return json_response({"error": "Launchplane cannot check which products you can see."}, HTTPStatus.SERVICE_UNAVAILABLE)

    @bearer_get("/running")
    def running(self) -> http.Response:
        if not current.env["launchplane.product"].has_access("read"):
            return json_response({"error": "You cannot read Launchplane status."}, HTTPStatus.FORBIDDEN)
        try:
            body = read_running(current.env)
        except InventoryUnavailable as error:
            return json_response({"read_at": datetime.now(UTC).isoformat(), "error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
        return http.Response(body, content_type="application/json", headers=[("Cache-Control", "no-store")])

    @http.route("/requests", type="http", auth="none", methods=["GET"], readonly=True, save_session=False)
    def requests(self) -> http.Response:
        if not current.db:
            return self.unavailable("requests")
        try:
            if current.session.uid:
                current.update_env(user=current.session.uid)
            # noinspection PyProtectedMember,PyUnresolvedReferences
            current.env["ir.http"]._authenticate_explicit({"auth": "bearer", "bearer_scope": "launchplane"})  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        except Unauthorized:
            if key := bearer_key(current.httprequest.headers.get("Authorization", "")):
                return refused_key(current.env, key)
            return json_response({"error": "Sign in to see requests."}, HTTPStatus.UNAUTHORIZED)
        model = records(current.env, MoveRequest)
        if not model.has_access("read"):
            return json_response({"error": "You cannot read Launchplane requests."}, HTTPStatus.FORBIDDEN)
        unfinished = model.search([("stands", "in", ["waiting", "working"])])
        ended = model.search([("stands", "not in", ["waiting", "working"])], order="ended_at desc nulls last, id desc", limit=20)
        links = readable_links(unfinished | ended)
        checks: HistoryChecks = {}
        body = {
            "unfinished": [
                history_for_request(row, with_history(row, links=links).model_dump(mode="json"), checks) for row in unfinished
            ],
            "ended": [history_for_request(row, as_request(row, links=links).model_dump(mode="json"), checks) for row in ended],
        }
        return json_response(body)
