import logging
import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event
from typing import cast

from githubkit.exception import GitHubException
from odoo import api, http
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError
from pydantic import HttpUrl, ValidationError

from launchplane.act import Proxy, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, publish_preview_comment
from launchplane.instance import BACK_SOON, InstanceState, web_address_of
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import PROXY_NAME, preview_visits, public_lane_url
from launchplane.record import Asked, Gate, Refused, Stands
from launchplane.running import RunningAnswer
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from . import inventory
from .boundary import process_secrets
from .controllers import current, json_response
from .hosts import Host, lane_host
from .people import Configuration
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import RequestStore, lock_lane

IDLE_AGE = timedelta(minutes=15)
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


def latest_preview_move(env: api.Environment, product: int, lane: str) -> MoveRequest:
    return records(env, MoveRequest).search(
        [("product_id", "=", product), ("lane", "=", lane), ("stands", "=", Stands.DONE)], order="id desc", limit=1
    )


def is_idle_pause(move: MoveRequest) -> bool:
    return bool(move.preview_idle_before and move.work == Work.BEGIN_MAINTENANCE)


def check_source_preview_available(env: api.Environment, product: int, lane: str, route: str | None) -> None:
    if route == BACK_SOON and PREVIEW.fullmatch(lane) and is_idle_pause(latest_preview_move(env, product, lane)):
        raise Refused("Waiting for someone to open the paused preview.")


@contextmanager
def preview_journal(env: api.Environment, product: str, lane: str) -> Generator[api.Environment]:
    with env.registry.cursor() as guard:
        lock_lane(env(cr=guard), product, lane)
        with env.registry.cursor() as cursor:
            yield env(cr=cursor)


def queue_idle_pause(store: RequestStore, product: str, lane: str, cutoff: datetime) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("Idle pauses apply to numbered previews.")
    asked = Asked(product=product, lane=lane, work=Work.BEGIN_MAINTENANCE)
    with store.transaction() as env, preview_journal(env, product, lane) as journal:
        row = store.registration(journal, product)
        product_id = row.ids[0]
        latest = latest_preview_move(journal, product_id, lane)
        since = latest.ended_at
        if is_idle_pause(latest) or (isinstance(since, datetime) and since >= cutoff.replace(tzinfo=None)):
            return
        if is_in_review(journal, product_id, lane) or lane_is_working(journal, product_id, lane):
            return
        if not preview_product(journal, product, lane):
            return
        request = store.new_request(journal, asked, row, store.description(row), SUPERUSER_ID, None, event=False, agent_move=False)
        request.write({"preview_idle_before": cutoff.replace(tzinfo=None), "asked_by": "Preview idle policy"})


def lane_is_working(env: api.Environment, product: int, lane: str) -> bool:
    return bool(
        records(env, MoveRequest).search_count(
            [("product_id", "=", product), ("lane", "=", lane), ("stands", "in", [Stands.WAITING, Stands.WORKING])],
            limit=1,
        )
    )


def preview_hosts(registry: Registry) -> list[tuple[Host, set[tuple[str, str]]]]:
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
    return list(groups.values())


def idle_previews(registry: Registry, stopped: Event, published: dict[tuple[str, int], str]) -> None:
    cutoff = datetime.now(UTC) - IDLE_AGE
    comments: dict[tuple[str, int], str] = {}
    for target, registered in preview_hosts(registry):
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
        try:
            with registry.cursor() as cursor:
                env = api.Environment(cursor, SUPERUSER_ID, {})
                comments.update(preview_comments(env, target, registered))
        except inventory.InventoryUnavailable, ProductError, ValidationError:
            _logger.info("Could not read preview builds for pull request comments.")
    send_preview_comments(stopped, published, comments)


def send_preview_comments(stopped: Event, published: dict[tuple[str, int], str], comments: dict[tuple[str, int], str]) -> None:
    for key, body in comments.items():
        if stopped.is_set():
            return
        if published.get(key) == body:
            continue
        try:
            if publish_preview_comment(*key, body):
                published[key] = body
        except GitHostError, GitHubException, ValidationError:
            _logger.warning("Could not update the preview comment for %s#%s. The lane worker will retry.", *key)
    for key in published.keys() - comments.keys():
        del published[key]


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


def preview_comments(env: api.Environment, target: Host, registered: set[tuple[str, str]]) -> dict[tuple[str, int], str]:
    from .event_intake import publisher_for

    rows = records(env, Product).search([("name", "in", sorted({product for product, _ in registered}))])
    products = {str(row.name): row for row in rows}
    sources: dict[str, Publisher] = {}
    for product, row in products.items():
        source = RequestStore.description(row).publishing_source
        if source and (configured := publisher_for(env, source.repository)) and configured[0] == row:
            sources[product] = source
    if not sources:
        return {}
    parameters = cast(Configuration, cast(object, env["ir.config_parameter"].sudo()))
    base = HttpUrl(parameters.get_str("web.base.url"))
    if base.username or base.password or base.query or base.fragment:
        return {}
    snapshot = inventory.read_inventory(env, {products[name].ids[0] for name in sources}, target)
    reading = RunningAnswer.model_validate_json(snapshot.body)
    comments: dict[tuple[str, int], str] = {}
    for key in sorted(registered):
        product, lane = key
        number = PREVIEW.fullmatch(lane)
        source = sources.get(product)
        if number is None or source is None or snapshot.lanes.get(key) != products[product].id:
            continue
        build = snapshot.serving_builds.get(key)
        state = "Awake"
        if build is None and paused_preview(env, reading, products[product].ids[0], key):
            stopped = [part for part in reading.instances if (part.product, part.lane) == key and not part.is_update]
            if len(stopped) == 1 and stopped[0].state == InstanceState.STOPPED:
                build = stopped[0].build
                state = "Paused"
        digest = (build or "").removeprefix(f"{source.image}@")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and build == f"{source.image}@{digest}":
            link = str(base).rstrip("/") + preview_link(product, int(number[1]))
            comments[source.repository, int(number[1])] = f"[Open the preview](<{link}>) · {state}\n\nBuild `{digest}`"
    return comments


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
    return bool(snapshot.serving_builds.get(key)), paused_preview(env, reading, product.ids[0], key)


def paused_preview(env: api.Environment, reading: RunningAnswer, product_id: int, key: tuple[str, str]) -> bool:
    return any((each.product, each.lane) == key and each.in_maintenance for each in reading.lanes) and is_idle_pause(
        latest_preview_move(env, product_id, key[1])
    )


def queue_wake(env: api.Environment, product: Product, lane: str) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("This wake applies to numbered previews.")
    name = str(product.name)
    target = lane_host(env, name, lane)
    if target is None:
        raise Refused("The preview needs its assigned host.")
    asked = Asked(product=name, lane=lane, work=Work.END_MAINTENANCE)
    with preview_journal(env(su=True), name, lane) as journal:
        row = preview_product(journal, name, lane)
        if row.id != product.id or not is_idle_pause(latest_preview_move(journal, product.ids[0], lane)):
            return
        if lane_is_working(journal, product.ids[0], lane):
            return
        store = RequestStore(env.registry, Gate(process_secrets), host_id=target.id, default=target.is_default)
        store.new_request(journal, asked, row, store.description(row), env.uid, None, event=False, agent_move=False)


class PreviewEntry(http.Controller):
    @http.route("/products/<product>/previews/<int:number>", type="http", auth="user", methods=["GET"])
    def open_preview(self, product: str, number: int, waking: str = "") -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return json_response({"error": "Preview unavailable."}, HTTPStatus.NOT_FOUND)
        try:
            serving, paused = preview_state(current.env, row, lane)
        except inventory.InventoryUnavailable:
            serving = paused = False
        if serving:
            return http.request.redirect(public_lane_url(web_address_of(product, lane)), local=False)  # pyright: ignore[reportUnknownMemberType]
        working = lane_is_working(current.env, row.ids[0], lane)
        return http.request.render(  # pyright: ignore[reportUnknownMemberType]
            "launchplane.preview_entry",
            {
                "product": row.display_name,
                "preview": number,
                "link": preview_link(product, number),
                "paused": paused and not working,
                "wake_on_visit": not waking,
                "working": working,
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
        return http.request.redirect(f"{preview_link(product, number)}?waking=1")  # pyright: ignore[reportUnknownMemberType]
