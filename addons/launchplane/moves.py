import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from docker.errors import DockerException
from odoo import http
from pydantic import BaseModel

from launchplane.act import Lanes
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, NotABuild
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Asked, CarriesASecret, Gate, RecordError, Refused, Stands, why_not_cancelled

from .controllers import current, json_response
from .requests import MoveRequest, records, with_history
from .self_move import BedLanes
from .store import RequestStore

if TYPE_CHECKING:
    from odoo.http.routing_map import RoutingOpts

BEARER_POST = cast("RoutingOpts", {"type": "json2", "auth": "bearer", "methods": ["POST"], "bearer_scope": "launchplane"})
BEARER_GET = cast(
    "RoutingOpts", {"type": "http", "auth": "bearer", "methods": ["GET"], "bearer_scope": "launchplane", "readonly": True}
)
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")


def error_response(message: str, status: HTTPStatus) -> http.Response:
    return json_response({"error": message}, status)


@contextmanager
def execution() -> Generator[tuple[RequestStore, Lanes]]:
    registry = current.env.registry
    current.env.cr.rollback()
    host = ContainerHost.from_environment()
    with closing(host.client):
        store = RequestStore(registry, Gate(host))
        yield store, BedLanes(host, TraefikProxy(host), store.product)


def answer(body: BaseModel, status: HTTPStatus) -> http.Response:
    return json_response(body.model_dump(mode="json"), status)


def located(body: BaseModel, number: int, status: HTTPStatus = HTTPStatus.ACCEPTED) -> http.Response:
    response = answer(body, status)
    response.headers["Location"] = f"/requests/{number}"  # pyright: ignore[reportUnknownMemberType]
    return response


class Moves(http.Controller):
    @http.route("/lanes/<product>/<lane>/move", **BEARER_POST)
    def move(self, product: str, lane: str, build: str | None = None, run: int | None = None, **other: object) -> http.Response:
        literal = isinstance(build, str) and bool(build) and run is None
        published = type(run) is int and run > 0 and build is None
        if other or not (literal or published):
            return error_response("Supply one build or one positive publishing run number.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=Work.MOVE, build=build, run=run))

    @http.route("/lanes/<product>/<lane>/copy", **BEARER_POST)
    def copy(self, product: str, lane: str, **body: object) -> http.Response:
        if body:
            return error_response("A copy takes no build or other input.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=Work.COPY))

    @http.route("/lanes/<product>/<lane>/retire", **BEARER_POST)
    def retire(self, product: str, lane: str, delete_data_set: object = None, **other: object) -> http.Response:
        if other or (delete_data_set is not None and (not isinstance(delete_data_set, str) or not delete_data_set)):
            return error_response("Retire takes an optional data set name.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=Work.RETIRE, delete_data_set=delete_data_set))

    @http.route("/lanes/<product>/<lane>/maintenance/<action>", **BEARER_POST)
    def maintenance(self, product: str, lane: str, action: str, **other: object) -> http.Response:
        work = {"begin": Work.BEGIN_MAINTENANCE, "end": Work.END_MAINTENANCE}.get(action)
        if work is None:
            return error_response("The maintenance operation is unknown.", HTTPStatus.NOT_FOUND)
        if other:
            return error_response("Maintenance takes no arguments.", HTTPStatus.UNPROCESSABLE_CONTENT)
        return self._admit(Asked(product=product, lane=lane, work=work))

    @staticmethod
    def _admit(asked: Asked) -> http.Response:
        if not current.env.is_admin():
            return error_response("Only the administrator can operate a bed lane.", HTTPStatus.FORBIDDEN)
        if not SLUG.fullmatch(asked.product) or not SLUG.fullmatch(asked.lane):
            return error_response("Name a valid product and lane.", HTTPStatus.UNPROCESSABLE_CONTENT)
        if asked.lane == "production":
            return error_response("Production needs an accepted release.", HTTPStatus.FORBIDDEN)
        key = current.httprequest.headers.get("Idempotency-Key")
        if key is None:
            key = current.httprequest.environ.setdefault("launchplane.admission", str(uuid4()))
        actor = current.env.user["login"]
        try:
            with execution() as (store, _lanes):
                store.gate.secrets.read_secrets()
                admitted = store.admit(asked, actor, key)
                return located(admitted, admitted.id)
        except Refused as error:
            return error_response(str(error), HTTPStatus.CONFLICT)
        except (CarriesASecret, NotABuild, ProductError) as error:
            return error_response(str(error), HTTPStatus.UNPROCESSABLE_CONTENT)
        except GitHostError as error:
            return error_response(str(error), HTTPStatus.SERVICE_UNAVAILABLE)
        except RecordError, ContainerHostError, DockerException, OSError:
            return error_response("Could not confirm the request. Retry with the same key.", HTTPStatus.SERVICE_UNAVAILABLE)

    @http.route(
        ["/lanes/<path:operation>", "/requests/<path:operation>"], type="json2", auth="none", methods=["POST"], save_session=False
    )
    def unavailable(self, **_body: object) -> http.Response:
        if current.db:
            return error_response("The lane operation is unknown.", HTTPStatus.NOT_FOUND)
        return error_response(
            "Launchplane's record could not be reached while admitting the request.", HTTPStatus.SERVICE_UNAVAILABLE
        )

    @http.route("/requests/<path:resource>", type="http", auth="none", methods=["GET"], save_session=False)
    def record_unavailable(self, **_params: object) -> http.Response:
        if current.db:
            return error_response("The request URL is unknown.", HTTPStatus.NOT_FOUND)
        return error_response("Launchplane's record could not be reached while reading the request.", HTTPStatus.SERVICE_UNAVAILABLE)

    @http.route("/requests/<int:number>", **BEARER_GET)
    def detail(self, number: int) -> http.Response:
        if not current.env.is_admin():
            return error_response("Only the administrator can read bed requests.", HTTPStatus.FORBIDDEN)
        row = records(current.env, MoveRequest).browse(number).exists()
        if not row:
            return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
        return answer(with_history(row), HTTPStatus.OK)

    @http.route("/requests/<int:number>/cancel", **BEARER_POST)
    def cancel(self, number: int) -> http.Response:
        if not current.env.is_admin():
            return error_response("Only the administrator can cancel a bed request.", HTTPStatus.FORBIDDEN)
        if not records(current.env, MoveRequest).browse(number).exists():
            return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
        actor = current.env.user["login"]
        try:
            with execution() as (store, lanes):
                row = store.cancel(number, actor)
                if row is None:
                    return error_response(f"Launchplane's record holds no request {number}.", HTTPStatus.NOT_FOUND)
                if row.work == Work.MOVE and row.stands == Stands.WORKING and not row.cancel_refused:
                    reason = lanes.abandon(row.product, row.lane, row.generation)
                    if reason:
                        store.refuse_cancel(row.id, reason)
                kept = store.read(number)
                if kept is None:
                    raise RecordError(f"Could not confirm the status of request {number}.")
        except ContainerHostError, DockerException, ProxyError, RecordError, OSError:
            return error_response("Could not confirm the cancellation. Read the request and retry.", HTTPStatus.SERVICE_UNAVAILABLE)
        if reason := why_not_cancelled(kept):
            return error_response(reason, HTTPStatus.CONFLICT)
        return located(kept, number, HTTPStatus.OK if kept.stands == Stands.CANCELLED else HTTPStatus.ACCEPTED)
