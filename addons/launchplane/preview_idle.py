import logging
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event

from odoo import api, http
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError

from launchplane.act import Proxy, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import BACK_SOON, web_address_of
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import PROXY_NAME, preview_visits, public_lane_url
from launchplane.record import Asked, Gate, Refused, Stands
from launchplane.running import RunningAnswer
from launchplane.telling import Witness

from . import inventory
from .boundary import process_secrets
from .controllers import current, json_response
from .hosts import Host, lane_host
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import RequestStore, lock_admission

IDLE_AGE = timedelta(hours=24)
VISIT_LOG_LINES = 2000
_logger = logging.getLogger(__name__)


def is_in_review(env: api.Environment, product: int, lane: str) -> bool:
    change = PREVIEW.fullmatch(lane)
    if not change:
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    return bool(
        env["launchplane.merge.receipt"]
        .sudo()
        .search_count(
            [
                ("product_id", "=", product),
                ("change", "=", int(change[1])),
                ("review_until", ">", now),
                ("review_ended", "=", False),
                ("finished", "=", False),
            ],
            limit=1,
        )
    )


def pending_idle_pause(env: api.Environment, product: int, lane: str) -> bool:
    return bool(
        records(env, MoveRequest).search_count(
            [
                ("product_id", "=", product),
                ("lane", "=", lane),
                ("preview_idle_before", "!=", False),
                ("stands", "in", [Stands.WAITING, Stands.WORKING]),
            ],
            limit=1,
        )
    )


def latest_idle_pause(env: api.Environment, product: int, lane: str) -> MoveRequest:
    moves = records(env, MoveRequest)
    latest = moves.search(
        [("product_id", "=", product), ("lane", "=", lane), ("stands", "=", Stands.DONE)], order="id desc", limit=1
    )
    return latest if latest.preview_idle_before and latest.work == Work.BEGIN_MAINTENANCE else moves.browse()


def queue_idle_pause(store: RequestStore, product: str, lane: str, cutoff: datetime) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("Idle pauses apply to numbered previews.")
    asked = Asked(product=product, lane=lane, work=Work.BEGIN_MAINTENANCE)
    with store.transaction() as env:
        row = store.registration(env, product)
        lock_admission(env, row, asked, protect_testing=False)
        if is_in_review(env, row.ids[0], lane) or latest_idle_pause(env, row.ids[0], lane):
            return
        if lane_is_working(env, row.ids[0], lane):
            return
        request = store.new_request(env, asked, row, store.description(row), SUPERUSER_ID, None, event=False, agent_move=False)
        request.write({"preview_idle_before": cutoff.replace(tzinfo=None), "asked_by": "Preview idle policy"})


def lane_is_working(env: api.Environment, product: int, lane: str) -> bool:
    return bool(
        records(env, MoveRequest).search_count(
            [("product_id", "=", product), ("lane", "=", lane), ("stands", "in", [Stands.WAITING, Stands.WORKING])],
            limit=1,
        )
    )


def idle_previews(registry: Registry, stopped: Event) -> None:
    groups: dict[str, tuple[Host, set[tuple[str, str]]]] = {}
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        registrations = records(env, LaneRegistration).search([("name", "=like", "preview-%")])
        for registration in registrations:
            product, lane = str(registration["product_id"].name), str(registration.name)
            try:
                if PREVIEW.fullmatch(lane) and (host := lane_host(env, product, lane)):
                    groups.setdefault(host.address, (host, set()))[1].add((product, lane))
            except ContainerHostError:
                _logger.info("An attached preview host could not be read for idle pauses.")
    cutoff = datetime.now(UTC) - IDLE_AGE
    for target, registered in groups.values():
        if stopped.is_set():
            return
        try:
            host = target.connect(process_secrets)
            with closing(host.client):
                store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
                for (product, lane), visited in preview_visits(host.read_log_tail(PROXY_NAME, lines=VISIT_LOG_LINES)).items():
                    if (product, lane) in registered and visited < cutoff and not stopped.is_set():
                        queue_idle_pause(store, product, lane, cutoff)
        except ContainerHostError, OperationalError, ProductError, Refused:
            _logger.info("A preview host could not confirm its visits. No idle preview was selected there.")


def confirm_idle_pause(store: RequestStore, host: ContainerHost, proxy: Proxy, product: str, lane: str, witness: Witness) -> None:
    if not PREVIEW.fullmatch(lane) or not witness.generation:
        return
    with store.transaction() as env:
        request = records(env, MoveRequest).search([("generation", "=", witness.generation)], limit=1)
        cutoff = request.preview_idle_before
        if not isinstance(cutoff, datetime):
            return
        if is_in_review(env, request["product_id"].id, lane):
            raise Stopped("The Client is reviewing this preview. The idle pause did not start.")
    address = web_address_of(product, lane)
    route = proxy.read().route_of(address)
    if route.written == BACK_SOON and route.installed_by.partition(" ")[0] == witness.generation:
        return
    last_visit = preview_visits(host.read_log_tail(PROXY_NAME, lines=VISIT_LOG_LINES)).get((product, lane))
    if last_visit is None or last_visit >= cutoff.replace(tzinfo=UTC):
        raise Stopped("The preview's idle interval could not be confirmed. The pause did not start.")


def preview_link(product: str, number: int) -> str:
    return f"/products/{product}/previews/{number}"


def preview_product(env: api.Environment, product: str, lane: str) -> Product:
    rows = records(env, Product)
    row = rows.search([("name", "=", product)], limit=1)
    if not row or not records(env, LaneRegistration).sudo().search_count(
        [("product_id", "=", row.id), ("name", "=", lane)], limit=1
    ):
        return rows.browse()
    return row


def preview_state(env: api.Environment, product: Product, lane: str) -> tuple[bool, bool]:
    snapshot = inventory.read_snapshot(env)
    key = str(product.name), lane
    if snapshot.lanes.get(key) != product.id:
        return False, False
    reading = RunningAnswer.model_validate_json(snapshot.body)
    paused = any((each.product, each.lane) == key and each.in_maintenance for each in reading.lanes)
    return bool(snapshot.serving_builds.get(key)), paused and bool(latest_idle_pause(env, product.ids[0], lane))


def queue_wake(env: api.Environment, product: Product, lane: str) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("This wake applies to numbered previews.")
    name = str(product.name)
    target = lane_host(env, name, lane)
    if target is None:
        raise Refused("The preview needs its assigned host.")
    asked = Asked(product=name, lane=lane, work=Work.END_MAINTENANCE)
    with env.registry.cursor() as cursor:
        journal = env(cr=cursor, su=True)
        row = RequestStore.registration(journal, name, product.ids[0])
        lock_admission(journal, row, asked, protect_testing=False)
        if not latest_idle_pause(journal, row.ids[0], lane) or lane_is_working(journal, row.ids[0], lane):
            return
        store = RequestStore(env.registry, Gate(process_secrets), host_id=target.id, default=target.is_default)
        store.new_request(journal, asked, row, store.description(row), env.uid, None, event=False, agent_move=False)


class PreviewEntry(http.Controller):
    @http.route("/products/<product>/previews/<int:number>", type="http", auth="user", methods=["GET"])
    def open_preview(self, product: str, number: int) -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return json_response({"error": "Preview unavailable."}, HTTPStatus.NOT_FOUND)
        try:
            serving, paused = preview_state(current.env, row, lane)
        except inventory.InventoryUnavailable:
            serving = paused = False
        if serving:
            return http.request.redirect(public_lane_url(web_address_of(product, lane)), local=False)  # pyright: ignore[reportUnknownMemberType]
        return http.request.render(  # pyright: ignore[reportUnknownMemberType]
            "launchplane.preview_entry",
            {
                "product": row.display_name,
                "preview": number,
                "link": preview_link(product, number),
                "paused": paused,
                "working": lane_is_working(current.env, row.ids[0], lane),
            },
        )

    @http.route("/products/<product>/previews/<int:number>/wake", type="http", auth="user", methods=["POST"], csrf=True)
    def wake_preview(self, product: str, number: int) -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return json_response({"error": "Preview unavailable."}, HTTPStatus.NOT_FOUND)
        try:
            _, paused = preview_state(current.env, row, lane)
            if paused:
                queue_wake(current.env, row, lane)
        except (Refused, ContainerHostError, inventory.InventoryUnavailable) as error:
            return json_response({"waiting": str(error), "next_actor": "Control administrator"}, HTTPStatus.SERVICE_UNAVAILABLE)
        return http.request.redirect(preview_link(product, number))  # pyright: ignore[reportUnknownMemberType]
