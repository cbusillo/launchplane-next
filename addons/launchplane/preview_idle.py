import logging
import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from threading import Event
from typing import cast
from urllib.parse import urljoin

from docker.errors import DockerException
from githubkit.exception import GitHubException
from odoo import api, http
from odoo.exceptions import ValidationError as OdooValidationError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError
from pydantic import HttpUrl, ValidationError

from launchplane.act import Proxy, Stopped
from launchplane.container_host import ContainerHost, PreviewRoom
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import CannotComment, GitHostError, publish_preview_comment, published_build
from launchplane.instance import BACK_SOON, InstanceState, LaneReading, Reading, RunningInstance, web_address_of
from launchplane.judge import Work
from launchplane.power import UNLIMITED_START_MIB
from launchplane.product import ProductError
from launchplane.proxy import PROXY_NAME, VISITOR_GONE, ProxyError, TraefikProxy, has_open_page, lane_visits, public_lane_url
from launchplane.record import Asked, CarriesASecret, Gate, RecordError, Refused, Stands
from launchplane.sizing import MIB
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from . import inventory
from .boundary import process_secrets
from .controllers import browser_problem, client_home, current, json_response, prefers_html
from .hosts import Host, lane_host
from .people import Configuration
from .reports import Product, product_named
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import PreviewPaused, RequestStore, automatic_request, last_start, lock_lane, reserved_previews, waits_for_room

_logger = logging.getLogger(__name__)
type CommentReceipts = dict[tuple[str, int], tuple[str, datetime | None]]


@dataclass(frozen=True)
class PreviewComment:
    link: str
    source: Publisher
    build: str = ""
    run: int = 0
    failed_lane: str = ""

    def body(self) -> str:
        link = f"[Open the preview](<{self.link}>)"
        if self.failed_lane:
            ask = f'send `{{"run": {self.run}}}` to `POST /lanes/{self.failed_lane}/move`'
            failed = f"**The build of run {self.run} failed here and won't be tried again by itself.**"
            return f"{link}\n\n{failed} Push a new version, or {ask}."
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
    generation: str = ""
    data_age: str = ""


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
    if lane.route.in_maintenance and lane.instances and is_paused_preview(env, product, lane.lane):
        parts = [part for part in lane.instances if not part.is_update]
        if len(parts) == 1 and not parts[0].other_image:
            raise PreviewPaused(parts[0].build != build)


@contextmanager
def preview_journal(env: api.Environment, product: str, lane: str) -> Generator[api.Environment]:
    with env.registry.cursor() as guard:
        lock_lane(env(cr=guard), product, lane)
        with env.registry.cursor() as cursor:
            yield env(cr=cursor)


def queue_idle_pause(store: RequestStore, product: str, lane: str, cutoff: datetime) -> bool:
    if not PREVIEW.fullmatch(lane):
        raise Refused("Idle pauses apply to numbered previews.")
    asked = Asked(product=product, lane=lane, work=Work.BEGIN_MAINTENANCE)
    with store.transaction() as env, preview_journal(env, product, lane) as journal:
        row = store.registration(journal, product)
        product_id = row.ids[0]
        latest = latest_preview_move(journal, product_id, lane)
        since = latest.ended_at
        if is_idle_pause(latest) or (isinstance(since, datetime) and since >= cutoff.replace(tzinfo=None)):
            return False
        pending = pending_preview_move(journal, product_id, lane)
        if is_idle_pause(pending):
            return True
        # A newer version that waits for room does not keep the one that runs awake.
        gives_way = waits_for_room(pending) and automatic_request(pending)
        if (pending and not gives_way) or not preview_product(journal, product, lane):
            return False
        pending.record_end(Stands.REPLACED)
        pending.flush_recordset(["stands"])
        request = store.new_request(journal, asked, row, store.description(row), SUPERUSER_ID, None, event=False, agent_move=False)
        request.write({"preview_idle_before": cutoff.replace(tzinfo=None), "asked_by": "Preview idle policy"})
        return True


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
        registrations = records(env, LaneRegistration).search([("name", "=like", "preview-%"), ("product_id.active", "=", True)])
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
                give_sites_their_room(store, host, proxy)
                with registry.cursor() as cursor:
                    env = api.Environment(cursor, SUPERUSER_ID, {})
                    comments.update(preview_comments(env, host, proxy, registered))
        except ContainerHostError, OperationalError, ProductError, ProxyError, RecordError, ValidationError:
            _logger.info("Could not read preview builds for pull request comments.")
    send_preview_comments(stopped, published, comments)


def preview_start(row: MoveRequest) -> bool:
    return bool(row.stands == Stands.WAITING and PREVIEW.fullmatch(row.lane or "") and row.work in (Work.MOVE, Work.END_MAINTENANCE))


# Without a limit, a preview takes what its Testing site does. Where nothing says, it counts as the largest site here,
# and on an empty server as any site without a limit does.
def memory_needed(store: RequestStore, row: MoveRequest, room: PreviewRoom) -> int:
    settings = row["lane_id"]["settings"] if row.work == Work.END_MAINTENANCE else row["applied_settings"]
    if size := store.description(row["product_id"]).with_lane_size(settings or {}).sizing:
        return size.memory_mib * MIB
    known = [*room.sites.values(), *(held for held, _ in room.awake.values())]
    return room.sites.get((str(row.product), "testing")) or max(known, default=UNLIMITED_START_MIB * MIB)


# Whether this preview can start now. Where it cannot, the preview used longest ago goes to sleep, and the next try reads again.
def has_room(store: RequestStore, host: ContainerHost, proxy: Proxy, request: int) -> bool:
    try:
        with store.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            key, wakes = (str(row.product), str(row.lane)), row.work == Work.END_MAINTENANCE
            # What a start takes shows once it is done. One that ran into an error holds nobody up.
            starting = [
                *store.on_host(),
                ("stands", "=", Stands.WORKING),
                ("lane", "=like", "preview-%"),
                ("saved_error", "=", False),
            ]
            if row.search_count([*starting, ("work", "in", [Work.MOVE, Work.END_MAINTENANCE])], limit=1):
                return False
        room = host.room_for_previews()
        with store.transaction() as env:
            need = memory_needed(store, records(env, MoveRequest).browse(request), room)
        if wakes and key in room.awake:
            return True
        others = {lane: use for lane, use in room.awake.items() if lane != key}
        own = room.awake[key][0] if key in room.awake else 0
        if need <= room.free + own + sum(held for held, _ in others.values()):
            # Sleeping frees no disk and no network.
            if not wakes and host.storage is not None and host.storage.is_nearly_full():
                _logger.warning("%s/%s waits because the disk of its server is nearly full.", *key)
                return False
            if not wakes:
                # Two for the preview, and two for the next version of a site.
                host.network_room(4)
            if need <= room.free:
                return True
            if need <= room.free + own:
                return not is_looked_at(host, proxy, key)
            sleep_longest_unused(store, host, proxy, room._replace(awake=others))
        else:
            _logger.warning("%s/%s needs %s MiB, and its server has %s MiB for previews.", *key, need // MIB, room.free // MIB)
    except ProductError:
        return True  # The start itself says what is wrong with the description.
    except (ContainerHostError, DockerException, ProxyError, ValidationError) as error:
        _logger.warning("Could not read the room for request %s: %s", request, error)
    return False


def is_looked_at(host: ContainerHost, proxy: Proxy, lane: tuple[str, str]) -> bool:
    routes = proxy.read()
    log = host.read_log_since(PROXY_NAME, datetime.now(UTC) - VISITOR_GONE)
    return lane in lane_visits(log, routes.lanes_by_public_host()) or has_open_page(host, web_address_of(*lane), routes)


# Whether a new version takes the place of the old one, because both do not fit.
def takes_its_place(store: RequestStore, host: ContainerHost, generation: str) -> bool:
    room = host.room_for_previews()
    with store.transaction() as env:
        row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
        return memory_needed(store, row, room) > room.free


# A site may have grown since the previews beside it started. While one of them is being changed, its two versions count for both.
def give_sites_their_room(store: RequestStore, host: ContainerHost, proxy: Proxy) -> None:
    try:
        if all(PREVIEW.fullmatch(lane) for _, lane in store.working()) and (room := host.room_for_previews()).free < 0:
            sleep_longest_unused(store, host, proxy, room)
    except (ContainerHostError, DockerException, ProxyError, ValidationError) as error:
        _logger.info("A preview host could not say how much room it has: %s", error)


# Opening a preview, or having it started, is using it.
def sleep_longest_unused(store: RequestStore, host: ContainerHost, proxy: Proxy, room: PreviewRoom) -> None:
    if not room.awake:
        return
    now, routes = datetime.now(UTC), proxy.read()
    log = host.read_log_since(PROXY_NAME, min(started for _, started in room.awake.values()))
    visits = lane_visits(log, routes.lanes_by_public_host())
    used = {lane: max(started, visits.get(lane, started)) for lane, (_, started) in room.awake.items()}
    for lane in sorted(used, key=lambda each: (used[each], each)):
        if used[lane] > now - VISITOR_GONE:
            return
        try:
            if not has_open_page(host, web_address_of(*lane), routes) and queue_idle_pause(store, *lane, now):
                return
        except (
            ContainerHostError,
            OperationalError,
            ProductError,
            ProxyError,
            RecordError,
            Refused,
            IntegrityError,
            OdooValidationError,
        ):
            _logger.info("Could not queue an idle pause for %s/%s. The lane worker will retry.", *lane)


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
            if observed.build and published_build(observed.source, observed.run, preview=key[1]).image != observed.build:
                continue
            if publish_preview_comment(*key, body, create=bool(observed.build)):
                published[key] = body, None
        except CannotComment:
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
    routes = proxy.read()
    route = routes.route_of(web_address_of(product, lane))
    if route.written == BACK_SOON and route.installed_by.partition(" ")[0] == witness.generation:
        return
    visits = lane_visits(host.read_log_since(PROXY_NAME, cutoff.replace(tzinfo=UTC)), routes.lanes_by_public_host())
    if (product, lane) in visits or has_open_page(host, web_address_of(product, lane), routes):
        raise Stopped("Someone opened this preview, so it stays awake.")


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
    start = last_start(env, product, lane.lane)
    if start.stands == Stands.FAILED and start.build and start.run and (active is None or active.build != start.build):
        return PreviewComment(link, source, str(start.build), int(start.run), f"{lane.product}/{lane.lane}")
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
    row = product_named(env, product)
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
    age = inventory.copy_age_line(snapshot.copy_ages, key, datetime.now(UTC))
    if build := snapshot.serving_builds.get(key, ""):
        address = web_address_of(*key)
        serves = next((each.sends_to_container for each in reading.web_addresses if each.web_address == address), None)
        runs = next((own_generation(each) for each in reading.instances if each.container == serves), "")
        return PreviewReading(build, address=serving_address(reading, address), generation=runs, data_age=age)
    return PreviewReading("", paused_preview(env, reading, product.ids[0], key), data_age=age)


# A copy made with another image than its label says tells nothing about the request that made it.
def own_generation(part: RunningInstance) -> str:
    return part.generation if isinstance(part.generation, str) and not part.other_image else ""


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
    @http.route(
        ["/products/<product>/previews/<int:number>", "/products/<product>/previews/<int:number>/<any(details):view>"],
        type="http",
        auth="user",
        methods=["GET"],
    )
    def open_preview(self, product: str, number: int, waking: str = "", view: str = "") -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        from .merges import client_review, note_title, page_to_look_at, read_preview, review_note

        preview = read_preview(current.env, row, number)
        if preview.build and view != "details":
            page = urljoin(public_lane_url(preview.address), page_to_look_at(row, number))
            return http.request.redirect(page, local=False)  # pyright: ignore[reportUnknownMemberType]
        review = client_review(current.env, preview=(row.ids[0], number))[:1] if view != "details" else None
        pending = pending_preview_move(current.env, row.ids[0], lane) if not preview.build else None
        return http.request.render(  # pyright: ignore[reportUnknownMemberType]
            "launchplane.preview_entry",
            {
                "product": row.display_name,
                "title": note_title(review_note(review)) if review else "",
                "preview": number,
                "link": preview_link(product, number),
                "data_age": preview.data_age,
                "running": bool(preview.build),
                "paused": preview.paused and not pending,
                "wake_on_visit": not waking and view != "details",
                "working": bool(pending),
                "needs_room": bool(pending and waits_for_room(pending)),
                "failed": preview.build == "" and last_start(current.env, row.ids[0], lane).stands == Stands.FAILED,
            },
        )

    @http.route("/products/<product>/previews/<int:number>/wake", type="http", auth="user", methods=["POST"], csrf=True)
    def wake_preview(self, product: str, number: int) -> http.Response:
        lane = f"preview-{number}"
        if not (row := preview_product(current.env, product, lane)):
            return preview_problem(HTTPStatus.NOT_FOUND, {"error": "Preview unavailable."})
        from .merges import read_preview

        try:
            preview = read_preview(current.env, row, number)
            if preview.build is None:
                raise ContainerHostError(
                    "The preview's server could not be read." if preview.has_server else "The preview needs a server."
                )
            if preview.paused:
                queue_wake(current.env, row, lane)
        except (Refused, ContainerHostError) as error:
            return preview_problem(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"waiting": str(error), "next_actor": "Control administrator"},
                link=preview_link(product, number),
            )
        return http.request.redirect(f"{preview_link(product, number)}?waking=1")  # pyright: ignore[reportUnknownMemberType]
