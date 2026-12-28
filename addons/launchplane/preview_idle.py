import logging
import re
from collections.abc import Collection, Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Event
from typing import NamedTuple, cast

from docker.errors import DockerException
from githubkit.exception import GitHubException
from odoo import api, http
from odoo.exceptions import ValidationError as OdooValidationError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError
from pydantic import HttpUrl, ValidationError

from launchplane.act import SERVER_OPERATOR, SERVER_ROOM, Proxy, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import GitHostError, publish_preview_comment, published_build
from launchplane.instance import BACK_SOON, InstanceState, LaneReading, Reading, RunningInstance, web_address_of
from launchplane.judge import Work
from launchplane.preview_room import NOTHING, Lane, ServerUse, added, fits, longest_unused, named_previews
from launchplane.product import ProductError
from launchplane.proxy import PROXY_NAME, ProxyError, TraefikProxy, lane_visits, public_lane_url
from launchplane.record import Asked, CarriesASecret, Gate, RecordError, Refused, Stands
from launchplane.sizing import MIB, MILLICPU, Limit, unclaimed
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from . import inventory
from .boundary import process_secrets
from .controllers import browser_problem, client_home, current, json_response, prefers_html
from .hosts import Host, lane_host
from .people import Configuration
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import (
    EventUnchanged,
    RequestStore,
    RoomWait,
    active_lane_request_domain,
    automatic_request,
    lock_lane,
    lock_requests,
    reserved_previews,
    waits_for_room,
)

# How long work waits for something only an event or a person changes.
WAKE_RETRY = timedelta(minutes=5)
_logger = logging.getLogger(__name__)
type CommentReceipts = dict[tuple[str, int], tuple[str, datetime | None]]


@dataclass(frozen=True)
class PreviewComment:
    link: str
    source: Publisher
    build: str = ""
    run: int = 0

    def body(self) -> str:
        link = f"[Open the preview](<{self.link}>)"
        if not self.build:
            return f"{link} · Preview unavailable"
        digest = self.build.partition("@")[2]
        return f"{link}\n\n<details><summary>Details</summary>\n\nBuild `{digest}`\n\n</details>"


@dataclass(frozen=True)
class PreviewReading:
    build: str | None
    paused: bool = False
    address: str = ""
    has_server: bool = True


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


def check_paused_preview(env: api.Environment, product: int, lane: LaneReading) -> None:
    if lane.route.in_maintenance and lane.instances and is_paused_preview(env, product, lane.lane):
        parts = [part for part in lane.instances if not part.is_update]
        if len(parts) == 1 and not parts[0].other_image:
            raise EventUnchanged()


@contextmanager
def preview_journal(env: api.Environment, product: str, lane: str) -> Generator[api.Environment]:
    with env.registry.cursor() as guard:
        lock_lane(env(cr=guard), product, lane)
        with env.registry.cursor() as cursor:
            yield env(cr=cursor)


def queue_idle_pause(store: RequestStore, product: str, lane: str, unused_since: datetime) -> None:
    if not PREVIEW.fullmatch(lane):
        raise Refused("Idle pauses apply to numbered previews.")
    asked = Asked(product=product, lane=lane, work=Work.BEGIN_MAINTENANCE)
    with store.transaction() as env, preview_journal(env, product, lane) as journal:
        row = store.registration(journal, product)
        active = active_preview_work(journal, product, lane)
        lock_requests(active)
        if is_idle_pause(latest_preview_move(journal, row.ids[0], lane)) or active.filtered(lambda each: not gives_way(each)):
            return
        if not preview_product(journal, product, lane):
            return
        active.record_end(Stands.REPLACED)
        active.flush_recordset(["stands"])
        request = store.new_request(journal, asked, row, store.description(row), SUPERUSER_ID, None, event=False, agent_move=False)
        request.write({"preview_idle_before": unused_since.replace(tzinfo=None, microsecond=0), "asked_by": "Preview idle policy"})
        active.replaced_by_id = request


def active_preview_work(env: api.Environment, product: str, lane: str) -> MoveRequest:
    return records(env, MoveRequest).search(active_lane_request_domain(product, lane), order="id")


# A newer version that waits for room does not keep the version that runs awake.
def gives_way(row: MoveRequest) -> bool:
    return waits_for_room(row) and automatic_request(row)


def can_sleep(store: RequestStore, product: str, lane: str) -> bool:
    with store.transaction() as env:
        row, active = preview_product(env, product, lane), active_preview_work(env, product, lane)
        try:
            described = bool(row and store.description(row))
        except ProductError:
            return False
        return described and all(is_idle_pause(each) or gives_way(each) for each in active)


# When each preview nobody uses now was last used, read from the server. Opening one, or having it started, is using it.
def last_uses(host: ContainerHost, proxy: TraefikProxy, server: ServerUse, lanes: Collection[Lane]) -> dict[Lane, datetime]:
    if not lanes:
        return {}
    routes = proxy.read()
    log = host.read_log_since(PROXY_NAME, min(server.sites[lane].started for lane in lanes))
    visits = lane_visits(log, routes.lanes_by_public_host())
    began = host.log_began(PROXY_NAME)
    left_before = datetime.now(UTC) - proxy.keeps_visitors_for()
    found: dict[Lane, datetime] = {}
    for lane in lanes:
        use = server.sites[lane]
        last = max(use.started, began, visits.get(lane, began))
        if last < left_before and not proxy.has_open_page(web_address_of(*lane), routes):
            found[lane] = last
    return found


class PreviewStart(NamedTuple):
    lane: Lane
    work: Work
    size: Limit | None
    background: bool
    release: str = ""

    # Its containers count for themselves from then on.
    def has_started(self, server: ServerUse) -> bool:
        use = server.sites.get(self.lane)
        return use is not None and (self.work == Work.END_MAINTENANCE or self.release in use.releases)


# What a preview's request brings to its server, or nothing for work that brings no more than it finds there.
def preview_start(row: MoveRequest) -> PreviewStart | None:
    if not PREVIEW.fullmatch(str(row.lane)) or row.work not in (Work.MOVE, Work.END_MAINTENANCE):
        return None
    try:
        description = RequestStore.description(row["product_id"]).with_lane_size(row["applied_settings"] or {})
    except ProductError:
        return None
    parts = description.sizing.parts(database=description.database is not None) if description.sizing else ()
    size = added(part for part in parts if part is not None) if parts else None
    background = description.background_service is not None
    return PreviewStart((str(row.product), str(row.lane)), Work(row.work), size, background, str(row.generation))


def previews_at_work(store: RequestStore) -> list[PreviewStart]:
    with store.transaction() as env:
        rows = records(env, MoveRequest).search([*store.on_host(), ("stands", "=", Stands.WORKING), ("lane", "=like", "preview-%")])
        return [start for row in rows if (start := preview_start(row))]


def size_of(host: ContainerHost, server: ServerUse, start: PreviewStart) -> Limit:
    own = host.limits_of(start.lane) if start.work == Work.END_MAINTENANCE else start.size
    return own or server.size_of_preview(start.lane[0], background=start.background)


class ServerUnread(ContainerHostError):
    pass


# An error can name another product, and this product's Client can read what its own request says.
@contextmanager
def kept_from_clients(doing: str) -> Generator[None]:
    try:
        yield
    except (ContainerHostError, ProxyError, DockerException, ValidationError) as error:
        _logger.warning("%s failed: %s", doing, error)
        reason = f"{doing} failed. Trying again."
        raise ServerUnread(reason) from None


# Why this preview cannot start yet. Other previews go to sleep first where that makes the room it needs.
def wait_for_room(store: RequestStore, host: ContainerHost, proxy: TraefikProxy, start: PreviewStart) -> RoomWait | None:
    try:
        with kept_from_clients("Reading the room on the server"):
            return find_room(store, host, proxy, start)
    except ServerUnread as unread:
        return RoomWait(str(unread))


def find_room(store: RequestStore, host: ContainerHost, proxy: TraefikProxy, start: PreviewStart) -> RoomWait | None:
    others = [other for other in previews_at_work(store) if other.lane != start.lane]
    server = host.server_use()
    if start.has_started(server):
        return None
    if server.stopped:
        return RoomWait("A production or Testing site on this server is stopped just now. It gets its room back first.")
    at_work = [other for other in others if not other.has_started(server)]
    unused = previews_in_the_way(store, host, proxy, start, server, at_work)
    if isinstance(unused, RoomWait):
        return unused
    if start.work == Work.MOVE and (wait := wait_for_disk(host, server, start.lane, at_work)):
        return wait
    if not unused:
        return None
    put_to_sleep(store, unused)
    return RoomWait(f"Making room on the server first. Going to sleep: {named_previews(start.lane[0], unused)}.")


# A deploy of another site was refused for want of room. Unused previews go to sleep only where that lets it fit.
def make_way(store: RequestStore, host: ContainerHost, proxy: TraefikProxy, demand: Limit) -> bool:
    with kept_from_clients("Reading the room on the server"):
        server, left = host.server_use(), unclaimed(*host.deployment_capacity())
        unused = last_uses(host, proxy, server, [lane for lane in server.awake if can_sleep(store, *lane)])
    held = {lane: server.sites[lane].total for lane in unused}
    chosen, enough = longest_unused(demand, left, held, unused)
    if enough:
        put_to_sleep(store, {lane: unused[lane] for lane in chosen})
    return enough


def previews_in_the_way(
    store: RequestStore,
    host: ContainerHost,
    proxy: TraefikProxy,
    start: PreviewStart,
    server: ServerUse,
    at_work: list[PreviewStart],
) -> dict[Lane, datetime] | RoomWait:
    lane, need = start.lane, size_of(host, server, start)
    starting = {other.lane: size_of(host, server, other) for other in at_work}
    free = server.free_for_previews(starting.values())
    if fits(need, free):
        return {}
    held = starting | {other: server.held_by(other) for other in server.awake if other != lane and other not in starting}
    unused = last_uses(host, proxy, server, [other for other in held if other not in starting and can_sleep(store, *other)])
    chosen, enough = longest_unused(need, free, held, unused)
    if enough:
        return {other: unused[other] for other in chosen}
    most = added((free, *held.values()))
    if held and fits(need, most):
        why = f"There is no room for this preview on the server yet. The room is held by {named_previews(lane[0], held)}."
        return RoomWait(f"{why} It starts when enough of them close or are no longer in use.")
    return RoomWait(too_large(need, most, updates=lane in server.awake), SERVER_OPERATOR)


def too_large(need: Limit, left: Limit, *, updates: bool) -> str:
    what = "The new version does not fit beside the one that runs" if updates else "This preview does not fit on the server"
    needs, has = (f"{max(0, each.memory) / 1024**3:.1f} GB" for each in (need, left))
    if need.memory < 1024**3:
        needs, has = (f"{max(0, each.memory) // MIB} MB" for each in (need, left))
    if need.memory <= left.memory:
        needs, has = (f"{max(0, each.cpu_millis) / MILLICPU:g} CPU" for each in (need, left))
    return f"{what}. It needs about {needs}, and the other sites leave {has}."


# A preview adds as much as its product's Testing site keeps. Sleeping frees no disk, so nothing goes to sleep for it.
def wait_for_disk(host: ContainerHost, server: ServerUse, lane: Lane, at_work: list[PreviewStart]) -> RoomWait | None:
    if host.storage is None:
        return None
    free, copies = host.disk_use(server)
    starting = [lane, *(other.lane for other in at_work if other.work == Work.MOVE)]
    new = [copies[product, "testing"].preview for product, _ in starting if (product, "testing") in copies]
    if free >= sum(new) + sum(each.refresh for each in copies.values()):
        return None
    why, held = "The server's disk has no room for this preview yet.", host.previews_kept() - {lane}
    if held:
        why += f" Previews keep their data until their change closes: {named_previews(lane[0], held)}."
    # Reading every file is slow on a large site, and only a closed change or a person frees disk.
    return RoomWait(why, SERVER_ROOM if held else SERVER_OPERATOR, WAKE_RETRY)


def put_to_sleep(store: RequestStore, unused: Mapping[Lane, datetime]) -> None:
    for (product, lane), last in unused.items():
        try:
            queue_idle_pause(store, product, lane, last)
        except OperationalError, ProductError, RecordError, Refused, IntegrityError, OdooValidationError:
            _logger.info("Could not queue an idle pause for %s/%s. The lane worker will retry.", product, lane)


# A site may have grown since the previews beside it started.
def give_sites_their_room(store: RequestStore, host: ContainerHost, proxy: TraefikProxy) -> None:
    server = host.server_use()
    short = Limit(0, server.kept_for_sites.memory - server.room.memory)
    if fits(short, NOTHING):
        return
    held = {lane: use.total for lane, use in server.awake.items()}
    unused = last_uses(host, proxy, server, [lane for lane in held if can_sleep(store, *lane)])
    chosen, _ = longest_unused(short, NOTHING, held, unused)
    put_to_sleep(store, {lane: unused[lane] for lane in chosen})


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
    comments: dict[tuple[str, int], PreviewComment] = {}
    for target, registered in preview_hosts(registry):
        if stopped.is_set():
            return
        try:
            host = target.connect(process_secrets)
            with closing(host.client):
                store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
                proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
                try:
                    give_sites_their_room(store, host, proxy)
                except ContainerHostError, ProxyError:
                    _logger.info("A preview host could not say how much room it has.")
                with registry.cursor() as cursor:
                    env = api.Environment(cursor, SUPERUSER_ID, {})
                    comments.update(preview_comments(env, host, proxy, registered))
        except ContainerHostError, OperationalError, ProductError, ProxyError, RecordError, ValidationError:
            _logger.info("Could not read preview builds for pull request comments.")
    send_preview_comments(stopped, published, comments)


def send_preview_comments(stopped: Event, published: CommentReceipts, comments: dict[tuple[str, int], PreviewComment]) -> None:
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


def confirm_idle_pause(
    store: RequestStore, host: ContainerHost, proxy: TraefikProxy, product: str, lane: str, witness: Witness
) -> None:
    if not PREVIEW.fullmatch(lane) or not witness.generation:
        return
    with store.transaction() as env:
        unused_since = records(env, MoveRequest).search([("generation", "=", witness.generation)], limit=1).preview_idle_before
    if not isinstance(unused_since, datetime):
        return
    with kept_from_clients("Reading this preview's route"):
        route = proxy.read().route_of(web_address_of(product, lane))
    if route.written == BACK_SOON and route.installed_by.partition(" ")[0] == witness.generation:
        return
    chosen = product, lane
    with kept_from_clients("Reading who uses this preview"):
        server = host.server_use()
        if chosen not in server.sites:
            return
        last = last_uses(host, proxy, server, [chosen]).get(chosen)
    if last is None or last.replace(tzinfo=None, microsecond=0) > unused_since:
        raise Stopped("Someone used this preview again, so it stays awake.")


def preview_link(product: str, number: int) -> str:
    return f"/products/{product}/previews/{number}"


def preview_comments(
    env: api.Environment, host: ContainerHost, proxy: Proxy, registered: set[tuple[str, str]]
) -> dict[tuple[str, int], PreviewComment]:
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
        link = str(base).rstrip("/") + preview_link(product, change)
        comments[source.repository, change] = preview_comment(env, products[product].ids[0], source, link, lane_reading)
    return comments


def preview_comment(env: api.Environment, product: int, source: Publisher, link: str, lane: LaneReading) -> PreviewComment:
    active = preview_part(env, product, lane)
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
                return PreviewComment(link, source, build, int(move.run))
    return PreviewComment(link, source)


def preview_part(env: api.Environment, product: int, lane: LaneReading) -> RunningInstance | None:
    if (active := lane.active) and active.state == InstanceState.RUNNING and not active.is_update:
        return active
    if lane.in_maintenance and is_paused_preview(env, product, lane.lane):
        instances = [part for part in lane.instances if not part.is_update]
        if len(instances) == 1:
            return instances[0]
    return None


def preview_product(env: api.Environment, product: str, lane: str) -> Product:
    rows = records(env, Product)
    row = rows.search([("name", "=", product)], limit=1)
    if not row or not records(env, LaneRegistration).sudo().search_count(
        [("product_id", "=", row.id), ("name", "=", lane)], limit=1
    ):
        return rows.browse()
    return row


def describe_preview(env: api.Environment, product: Product, lane: str, snapshot: inventory.Snapshot) -> PreviewReading:
    key = str(product.name), lane
    if snapshot.lanes.get(key) != product.id:
        return PreviewReading("")
    reading = inventory.LaneInventory.model_validate_json(snapshot.body)
    if build := snapshot.serving_builds.get(key, ""):
        return PreviewReading(build, address=serving_address(reading, web_address_of(*key)))
    return PreviewReading("", paused_preview(env, reading, product.ids[0], key))


def serving_address(reading: inventory.LaneInventory, web_address: str) -> str:
    named = (each.public_host for each in reading.web_addresses if each.web_address == web_address)
    return next(named, None) or web_address


def paused_preview(env: api.Environment, reading: inventory.LaneInventory, product_id: int, key: tuple[str, str]) -> bool:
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
        "Preview not found" if status == HTTPStatus.NOT_FOUND else "Preview not available",
        "" if status == HTTPStatus.NOT_FOUND else "Try again in a few minutes, or tell us in Helpdesk.",
        status,
        link=link or client_home(current.env),
        label="Try again" if link else "Your site",
    )


class PreviewEntry(http.Controller):
    @http.route("/products/<product>/previews/<int:number>", type="http", auth="user", methods=["GET"])
    def open_preview(self, product: str, number: int, waking: str = "") -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        try:
            preview = describe_preview(current.env, row, lane, inventory.read_snapshot(current.env))
        except inventory.InventoryUnavailable:
            preview = PreviewReading(None)
        if preview.build:
            return http.request.redirect(public_lane_url(preview.address), local=False)  # pyright: ignore[reportUnknownMemberType]
        from .merges import client_review, note_title, review_note

        review = client_review(current.env, preview=(row.ids[0], number))[:1]
        pending = pending_preview_move(current.env, row.ids[0], lane)
        return http.request.render(  # pyright: ignore[reportUnknownMemberType]
            "launchplane.preview_entry",
            {
                "product": row.display_name,
                "title": note_title(review_note(review)) if review else "",
                "preview": number,
                "link": preview_link(product, number),
                "paused": preview.paused and not pending,
                "wake_on_visit": not waking,
                "working": bool(pending),
                "needs_room": pending.waiting_for == SERVER_ROOM,
                "too_large": pending.waiting_for == SERVER_OPERATOR,
            },
        )

    @http.route("/products/<product>/previews/<int:number>/wake", type="http", auth="user", methods=["POST"], csrf=True)
    def wake_preview(self, product: str, number: int) -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        try:
            if describe_preview(current.env, row, lane, inventory.read_snapshot(current.env)).paused:
                queue_wake(current.env, row, lane)
        except (Refused, ContainerHostError, inventory.InventoryUnavailable) as error:
            return preview_problem(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"waiting": str(error), "next_actor": "Control administrator"},
                link=preview_link(product, number),
            )
        return http.request.redirect(f"{preview_link(product, number)}?waking=1")  # pyright: ignore[reportUnknownMemberType]
