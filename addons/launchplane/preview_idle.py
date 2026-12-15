import logging
import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event
from typing import cast

from docker.errors import DockerException
from githubkit.exception import GitHubException
from odoo import api, http
from odoo.exceptions import ValidationError as OdooValidationError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError
from pydantic import HttpUrl, ValidationError

from launchplane.act import Proxy, RefreshWaiting, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, publish_preview_comment, published_build
from launchplane.instance import BACK_SOON, InstanceState, LaneReading, Reading, RunningInstance, WrittenRoute, web_address_of
from launchplane.judge import Work, is_loaded_as_written
from launchplane.product import ProductError
from launchplane.proxy import PREVIEW_ACCESS_LOG, PROXY_NAME, ProxyError, TraefikProxy, lane_visits, logs_visits, public_lane_url
from launchplane.record import Asked, CarriesASecret, Gate, RecordError, Refused, Stands
from launchplane.running import RunningAnswer
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from . import inventory
from .boundary import process_secrets
from .controllers import browser_problem, current, json_response, prefers_html
from .hosts import Host, lane_host
from .people import Configuration
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import PreviewPaused, RequestStore, lock_lane, reserved_previews

IDLE_AGE = timedelta(minutes=15)
VISIT_LOG_LINES = 2000
_logger = logging.getLogger(__name__)
type CommentReceipts = dict[tuple[str, int], tuple[str, datetime | None]]


@dataclass(frozen=True)
class PreviewComment:
    link: str
    source: Publisher
    build: str = ""
    run: int = 0
    paused: bool = False

    def body(self) -> str:
        link = f"[Open the preview](<{self.link}>)" if self.link else "Private preview"
        if not self.build:
            return f"{link} · Preview unavailable"
        status = "It was asleep when we last checked." if self.paused else "It was awake when we last checked."
        if self.paused and self.link:
            status += " Open it to wake it up."
        digest = self.build.partition("@")[2]
        return f"{link}\n\n{status}\n\n<details><summary>Technical details</summary>\n\nBuild `{digest}`\n\n</details>"


@dataclass(frozen=True)
class PreviewReading:
    build: str | None
    paused: bool = False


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


def is_paused_preview(env: api.Environment, product: int, lane: str) -> bool:
    return bool(PREVIEW.fullmatch(lane) and is_idle_pause(latest_preview_move(env, product, lane)))


def check_paused_preview(env: api.Environment, product: int, lane: LaneReading, build: str) -> None:
    if lane.route.written != BACK_SOON or not is_paused_preview(env, product, lane.lane):
        return
    parts = [part for part in lane.instances if not part.is_update]
    if lane.in_maintenance and len(parts) == 1 and parts[0].build == build and not parts[0].other_image:
        raise PreviewPaused()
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
        if pending_preview_move(journal, product_id, lane):
            return
        if not preview_product(journal, product, lane):
            return
        request = store.new_request(journal, asked, row, store.description(row), SUPERUSER_ID, None, event=False, agent_move=False)
        request.write({"preview_idle_before": cutoff.replace(tzinfo=None), "asked_by": "Preview idle policy"})


def pending_preview_move(env: api.Environment, product: int, lane: str) -> MoveRequest:
    return records(env, MoveRequest).search(
        [("product_id", "=", product), ("lane", "=", lane), ("stands", "in", [Stands.WAITING, Stands.WORKING])],
        order="id desc",
        limit=1,
    )


def preview_hosts(registry: Registry) -> list[tuple[Host, set[tuple[str, str]]]]:
    groups: dict[str, tuple[Host, set[tuple[str, str]]]] = {}
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        registrations = records(env, LaneRegistration).search([("name", "=like", "preview-%")])
        owners = {row["product_id"].ids[0] for row in registrations if row["product_id"]}
        reserved = {owner: reserved_previews(env, owner) for owner in owners}
        for registration in registrations:
            owner = registration["product_id"]
            product, lane = str(owner.name), str(registration.name)
            try:
                if lane in reserved.get(owner.id, set()) and (host := lane_host(env, product, lane)):
                    groups.setdefault(host.address, (host, set()))[1].add((product, lane))
            except ContainerHostError:
                _logger.info("An attached preview host could not be read for idle pauses.")
    return list(groups.values())


def idle_previews(registry: Registry, stopped: Event, published: CommentReceipts) -> None:
    cutoff = datetime.now(UTC) - IDLE_AGE
    comments: dict[tuple[str, int], PreviewComment] = {}
    for target, registered in preview_hosts(registry):
        if stopped.is_set():
            return
        try:
            host = target.connect(process_secrets)
            with closing(host.client):
                store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
                queue_host_pauses(stopped, host, store, registered, cutoff)
                with registry.cursor() as cursor:
                    env = api.Environment(cursor, SUPERUSER_ID, {})
                    proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
                    comments.update(preview_comments(env, host, proxy, registered))
        except ContainerHostError, OperationalError, ProductError, ProxyError, RecordError, ValidationError:
            _logger.info("Could not read preview builds for pull request comments.")
    send_preview_comments(stopped, published, comments)


def queue_host_pauses(
    stopped: Event, host: ContainerHost, store: RequestStore, registered: set[tuple[str, str]], cutoff: datetime
) -> None:
    try:
        visits = lane_visits(host.read_log_tail(PROXY_NAME, lines=VISIT_LOG_LINES))
    except ContainerHostError:
        _logger.info("A preview host could not confirm its visits.")
        return
    for (product, lane), visited in visits.items():
        if not PREVIEW.fullmatch(lane) or (product, lane) not in registered or visited >= cutoff or stopped.is_set():
            continue
        try:
            queue_idle_pause(store, product, lane, cutoff)
        except OperationalError, ProductError, RecordError, Refused, IntegrityError, OdooValidationError:
            _logger.info("Could not queue an idle pause for %s/%s. The lane worker will retry.", product, lane)


def send_preview_comments(stopped: Event, published: CommentReceipts, comments: dict[tuple[str, int], PreviewComment]) -> None:
    from .event_intake import WAKE_RETRY

    now = datetime.now(UTC)
    for key, observed in comments.items():
        if stopped.is_set():
            return
        body = observed.body()
        prior, retry_at = published.get(key, ("", None))
        if prior == body and (retry_at is None or retry_at > now):
            continue
        published[key] = body, now + WAKE_RETRY
        try:
            if observed.build and published_build(observed.source, observed.run, preview=key[1]) != observed.build:
                continue
            if publish_preview_comment(*key, body, create=bool(observed.build)):
                published[key] = body, None
        except GitHostError, GitHubException, ValueError, OSError:
            _logger.warning("Could not update the preview comment for %s#%s. The lane worker will retry.", *key)
    for key in published.keys() - comments.keys():
        del published[key]


def refresh_idle_previews(registry: Registry, stopped: Event, published: CommentReceipts) -> None:
    try:
        idle_previews(registry, stopped, published)
    except ContainerHostError, DockerException, ProxyError, OSError, CarriesASecret, OperationalError:
        _logger.info("Could not refresh idle previews. The lane worker will retry.")


def confirm_idle_pause(store: RequestStore, host: ContainerHost, proxy: Proxy, product: str, lane: str, witness: Witness) -> None:
    if not PREVIEW.fullmatch(lane) or not witness.generation:
        return
    with store.transaction() as env:
        request = records(env, MoveRequest).search([("generation", "=", witness.generation)], limit=1)
        cutoff = request.preview_idle_before
        if not isinstance(cutoff, datetime):
            return
    address = web_address_of(product, lane)
    route = proxy.read().route_of(address)
    if route.written == BACK_SOON and route.installed_by.partition(" ")[0] == witness.generation:
        return
    last = lane_visits(host.read_log_tail(PROXY_NAME, lines=VISIT_LOG_LINES)).get((product, lane))
    if last is None or last >= cutoff.replace(tzinfo=UTC):
        raise Stopped("The preview's idle interval could not be confirmed. The pause did not start.")


def confirm_quiet_production(host: ContainerHost, lane: LaneReading) -> None:
    route = lane.route
    if not isinstance(route.file, WrittenRoute) or not is_loaded_as_written(route):
        raise Stopped("Confirm the Prelaunch route before retirement.")
    if not logs_visits(route.file, lane.web_address):
        raise Stopped("Request a new Prelaunch build to enable visit logging before retirement.")
    cutoff = datetime.now(UTC) - IDLE_AGE
    if route.file.written_at > cutoff:
        raise RefreshWaiting(
            "Waiting for 15 quiet minutes on the current Prelaunch route before retiring production.", "Launchplane"
        )
    log = host.read_log_since(PROXY_NAME, cutoff, PREVIEW_ACCESS_LOG)
    if log is None:
        raise Stopped("Check proxy visit logging and wait for 15 minutes of history before retiring production.")
    last = lane_visits(log).get((lane.product, lane.lane))
    if last is not None and last >= cutoff:
        raise RefreshWaiting(
            "Waiting for 15 quiet minutes after the last Prelaunch visit before retiring production.", "Launchplane"
        )


def preview_link(product: str, number: int) -> str:
    return f"/products/{product}/previews/{number}"


def preview_comments(
    env: api.Environment, host: ContainerHost, proxy: Proxy, registered: set[tuple[str, str]]
) -> dict[tuple[str, int], PreviewComment]:
    from .event_intake import publisher_for

    rows = records(env, Product).search([("name", "in", sorted({product for product, _ in registered}))])
    products = {str(row.name): row for row in rows}
    sources: dict[str, Publisher] = {}
    private: set[str] = set()
    for product, row in products.items():
        description = RequestStore.description(row)
        if description.single_instance:
            private.add(product)
        source = description.publishing_source
        if source and (configured := publisher_for(env, source.repository)) and configured[0] == row:
            sources[product] = source
    if not sources:
        return {}
    parameters = cast(Configuration, cast(object, env["ir.config_parameter"].sudo()))
    base = HttpUrl(parameters.get_str("web.base.url"))
    if base.username or base.password or base.query or base.fragment:
        return {}
    routes = proxy.read()
    comments: dict[tuple[str, int], PreviewComment] = {}
    for key in sorted(registered):
        product, lane = key
        number = PREVIEW.fullmatch(lane)
        source = sources.get(product)
        if number is None or source is None:
            continue
        try:
            lane_reading = Reading(datetime.now(UTC), routes, host.read_for_move(key)).lane(*key)
        except ContainerHostError:
            continue
        change = int(number[1])
        link = "" if product in private else str(base).rstrip("/") + preview_link(product, change)
        comments[source.repository, change] = preview_comment(env, products[product].ids[0], source, link, lane_reading)
    return comments


def preview_comment(env: api.Environment, product: int, source: Publisher, link: str, lane: LaneReading) -> PreviewComment:
    active, paused = preview_part(env, product, lane)
    if active is not None and (build := active.build) and not active.other_image and isinstance(active.generation, str):
        digest = build.removeprefix(f"{source.image}@")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and build == f"{source.image}@{digest}":
            move = records(env, MoveRequest).search(
                [
                    ("product_id", "=", product),
                    ("lane", "=", lane.lane),
                    ("generation", "=", active.generation),
                    ("stands", "=", Stands.DONE),
                ],
                limit=1,
            )
            if move.run and str(move.run).isdigit():
                return PreviewComment(link, source, build, int(move.run), paused)
    return PreviewComment(link, source)


def preview_part(env: api.Environment, product: int, lane: LaneReading) -> tuple[RunningInstance | None, bool]:
    if (active := lane.active) and active.state == InstanceState.RUNNING and not active.is_update:
        return active, False
    if lane.in_maintenance and is_paused_preview(env, product, lane.lane):
        instances = [part for part in lane.instances if not part.is_update]
        if len(instances) == 1:
            return instances[0], True
    return None, False


def preview_product(env: api.Environment, product: str, lane: str) -> Product:
    rows = records(env, Product)
    row = rows.search([("name", "=", product)], limit=1)
    if (
        not row
        or RequestStore.description(row).single_instance
        or not records(env, LaneRegistration).sudo().search_count([("product_id", "=", row.id), ("name", "=", lane)], limit=1)
    ):
        return rows.browse()
    return row


def preview_state(env: api.Environment, product: Product, lane: str) -> tuple[bool, bool]:
    observed = describe_preview(env, product, lane, inventory.read_snapshot(env))
    return bool(observed.build), observed.paused


def describe_preview(env: api.Environment, product: Product, lane: str, snapshot: inventory.Snapshot) -> PreviewReading:
    key = str(product.name), lane
    if snapshot.lanes.get(key) != product.id:
        return PreviewReading("")
    build = snapshot.serving_builds.get(key, "")
    if build:
        return PreviewReading(build)
    reading = RunningAnswer.model_validate_json(snapshot.body)
    return PreviewReading("", paused_preview(env, reading, product.ids[0], key))


def paused_preview(env: api.Environment, reading: RunningAnswer, product_id: int, key: tuple[str, str]) -> bool:
    return any((each.product, each.lane) == key and each.in_maintenance for each in reading.lanes) and is_paused_preview(
        env, product_id, key[1]
    )


def queue_wake(env: api.Environment, product: Product, lane: str) -> bool:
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
            return False
        if pending := pending_preview_move(journal, product.ids[0], lane):
            return pending.work == Work.END_MAINTENANCE
        store = RequestStore(env.registry, Gate(process_secrets), host_id=target.id, default=target.is_default)
        store.new_request(journal, asked, row, store.description(row), env.uid, None, event=False, agent_move=False)
        return True


def preview_problem(status: HTTPStatus, body: dict[str, str], *, link: str = "") -> http.Response:
    if not prefers_html():
        return json_response(body, status)
    return browser_problem(
        "Preview unavailable",
        "We couldn't find that preview."
        if status == HTTPStatus.NOT_FOUND
        else "The preview isn't available right now. Try again in a few minutes. If it's still unavailable, tell us in Helpdesk.",
        status,
        link=link or "/change-reviews",
        label="Try the preview again" if link else "Changes to look at",
    )


class PreviewEntry(http.Controller):
    @http.route("/products/<product>/previews/<int:number>", type="http", auth="user", methods=["GET"])
    def open_preview(self, product: str, number: int, waking: str = "") -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        try:
            serving, paused = preview_state(current.env, row, lane)
        except inventory.InventoryUnavailable:
            serving = paused = False
        if serving:
            return http.request.redirect(public_lane_url(web_address_of(product, lane)), local=False)  # pyright: ignore[reportUnknownMemberType]
        from .merges import client_review, note_title, review_note

        review = client_review(current.env, preview=(row.ids[0], number))[:1]
        working = bool(pending_preview_move(current.env, row.ids[0], lane))
        return http.request.render(  # pyright: ignore[reportUnknownMemberType]
            "launchplane.preview_entry",
            {
                "product": row.display_name,
                "title": note_title(review_note(review)) if review else "",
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
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        try:
            _, paused = preview_state(current.env, row, lane)
            if paused:
                queue_wake(current.env, row, lane)
        except (Refused, ContainerHostError, inventory.InventoryUnavailable) as error:
            return preview_problem(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"waiting": str(error), "next_actor": "Control administrator"},
                link=preview_link(product, number),
            )
        return http.request.redirect(f"{preview_link(product, number)}?waking=1")  # pyright: ignore[reportUnknownMemberType]
