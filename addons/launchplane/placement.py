from __future__ import annotations

from contextlib import closing

from docker.errors import DockerException
from odoo import api, fields

from launchplane.container_host import ContainerHost, Lane
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import LANE_LABEL, PRODUCT_LABEL, ContainerHostError, container_summaries
from launchplane.instance import web_address_of
from launchplane.product import ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import SITE_ARCHIVED
from launchplane.secret_boundary import JsonValue

from .boundary import process_secrets
from .hosts import Host, HostRecord, default_host_record, host_connection, lane_host
from .operations import Reply
from .people import can_work_on, is_seat, visible_products
from .reports import ARCHIVED_TOO, LIVE, Product, product_named
from .requests import LaneRegistration, MoveRequest, is_routine_lane, records
from .store import RequestStore, active_lane_request_domain, lock_lane, try_lane_turn, writer_hosts


def placement_host(env: api.Environment, name: str) -> HostRecord:
    hosts = records(env(su=True), HostRecord)
    destination = hosts.search([("name", "=", name)], limit=1)
    if not destination or not is_seat(env) or destination.sudo(False).has_access("read"):
        return destination
    effective_ids: list[int | bool] = [destination.ids[0]]
    if destination == default_host_record(env):
        effective_ids.append(False)
    assignments = fields.Domain("host_id", "in", effective_ids)
    defaults = records(env(su=True), Product).search(assignments)
    if set(defaults.ids) & (visible_products(env) or set()):
        return destination
    registrations = records(env(su=True), LaneRegistration)
    if defaults or registrations.search_count(assignments, limit=1):
        return hosts.browse()
    return destination


def placement(env: api.Environment, arguments: dict[str, JsonValue]) -> Reply:
    subject, lane, host = (arguments.get(key) for key in ("product", "lane", "host"))
    if not isinstance(subject, (int, str)) or not isinstance(lane, str) or not isinstance(host, str):
        return Reply(status=422, body={"error": "Name a product, lane and attached host."})
    if not is_routine_lane(lane):
        return Reply(status=422, body={"error": "Only testing and numbered preview lanes can change hosts."})

    product = product_named(env, subject) if isinstance(subject, str) else records(env, Product).browse(subject).exists()
    if not product or not can_work_on(env, product.ids[0]):
        return Reply(status=403, body={"error": "This account cannot assign a host for that product."})
    if not product.active:
        return Reply(status=409, body={"error": SITE_ARCHIVED})
    destination = placement_host(env, host)
    if not destination:
        return Reply(status=422, body={"error": "Choose an attached host."})

    return place_registered_lane(env, product, lane, destination)


def place_registered_lane(env: api.Environment, product: Product, lane: str, destination: HostRecord) -> Reply:
    name = str(product.name)
    lock_lane(env, name, lane)
    requests = records(env(su=True), MoveRequest)
    if pending := requests.search(active_lane_request_domain(name, lane), order="id", limit=1):
        problem = (
            f"Request {pending.id} is unfinished. Finish it before changing hosts."
            if pending.sudo(False).has_access("read")
            else "An operation is unfinished on this lane. Finish it before changing hosts."
        )
        return Reply(status=409, body={"error": problem})
    if not try_lane_turn(env, name, lane):
        return Reply(status=409, body={"error": "The lane is being readied. Try again after the current work."})
    registrations = records(env(su=True), LaneRegistration)
    registered = registrations.search([("product_id", "=", product.id), ("name", "=", lane)], limit=1)
    try:
        description = RequestStore.description(product)
    except ProductError:
        return Reply(status=422, body={"error": "Correct the product's runtime declaration before assigning a host."})
    try:
        target = host_connection(destination)
        if not (target.credentials.parent / "approved").is_file():
            return Reply(status=422, body={"error": "The chosen host is detached. Attach it before assigning a lane."})
        allowed = {destination.id, False} if target.is_default else {destination.id}
        if description.single_instance and (lane != "testing" or not writer_hosts(product.sudo(), replacing=lane) <= allowed):
            return Reply(
                status=409, body={"error": "A single-instance product keeps testing on its production host and has no previews."}
            )
        unchanged = bool(registered and registered["host_id"] == destination)
        source = lane_host(env, name, lane) or target
        if reason := placement_blocker(env, (name, lane), destination, target, source, unchanged=unchanged):
            return Reply(status=409, body={"error": reason})
    except ContainerHostError, DockerException, OSError, ProxyError:
        return Reply(status=503, body={"error": "Could not verify that the current and chosen hosts are ready for placement."})

    if not registered:
        registrations.create(
            {
                "product_id": product.id,
                "name": lane,
                "host_id": destination.id,
                "settings": description.lane_settings(),
                "placement_only": lane != "testing",
            }
        )
    elif not unchanged:
        registered.write({"host_id": destination.id})
    return Reply(status=200, body={"host": str(destination.name)})


def placement_blocker(
    env: api.Environment, lane: Lane, destination: HostRecord, target: Host, source: Host, *, unchanged: bool
) -> str | None:
    with closing(target.connect(process_secrets, reading=True)) as connection:
        if not env.is_admin() and host_is_live(env, destination, connection):
            return "An agent cannot assign a lane to a host that serves Live production."
        if unchanged:
            return None
        if reason := occupied_lane(connection, lane):
            return reason
    if source == target:
        return None
    with closing(source.connect(process_secrets, reading=True)) as connection:
        return occupied_lane(connection, lane)


def occupied_lane(host: ContainerHost, lane: Lane) -> str | None:
    observed = host.read_for_move(lane)
    if observed.instances or observed.background_services:
        return "The lane still has an instance or background service. Retire it before changing hosts."
    if observed.data_sets:
        return "The lane still has a data set. Clear it before changing hosts."
    route = TraefikProxy(host).read().route_of(web_address_of(*lane))
    if route.loaded is not None or route.file is not None:
        return "The lane still has a route. Retire it before changing hosts."
    return None


def host_is_live(env: api.Environment, destination: HostRecord, host: ContainerHost) -> bool:
    registrations = records(env(su=True), LaneRegistration)
    # A site without a server of its own is on the default one. Launchplane's own site never is.
    unassigned = [False] if destination == default_host_record(env) else []
    if registrations.search_count(
        [
            ("host_id", "in", [destination.id, *unassigned]),
            ("name", "=", "production"),
            ("product_id.production_use", "=", LIVE),
            ("product_id.name", "!=", CONTROL_PRODUCT),
        ],
        limit=1,
    ):
        return True
    production = {
        part.labels[PRODUCT_LABEL]
        for part in container_summaries(host.list_marked("containers", None))
        if PRODUCT_LABEL in part.labels and part.labels.get(LANE_LABEL) == "production"
    }
    products = records(env(su=True), Product)
    return bool(
        production
        and products.search_count([("name", "in", sorted(production)), ("production_use", "=", LIVE), ARCHIVED_TOO], limit=1)
    )
