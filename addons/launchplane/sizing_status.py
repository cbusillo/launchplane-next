from contextlib import closing, suppress

from docker.errors import DockerException
from odoo import api
from odoo.exceptions import AccessError
from odoo.http import request
from odoo.tools.translate import LazyTranslate

from launchplane.act import Lanes, Scope
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import InstanceState, LaneReading, Unread
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Gate
from launchplane.sizing import SIZE_SETTING, Limit, Size

from .backup_work import ProductionStorage
from .boundary import process_secrets
from .hosts import lane_host
from .operations import OperationsUnavailable, call_operation
from .people import can_operate
from .provenance import resolve
from .reports import Product
from .requests import LaneRegistration, records
from .store import RequestStore

_lt = LazyTranslate(__name__)


def sizing_lines(env: api.Environment, product: Product) -> str:
    rows = records(env, LaneRegistration).search([("product_id", "=", product.id)], order="name")
    if not rows or not request:
        return ""
    with suppress(OperationsUnavailable):
        reply = call_operation(env, "sizing", {"product": product.ids[0]}, seconds=12)
        if reply.status == 200 and isinstance(reply.body, str):
            return reply.body
    return "\n".join(f"{row.name} · Not enforced" for row in rows)


def read_sizing(env: api.Environment, number: int) -> str:
    if not env.is_admin() or not can_operate(env):
        raise AccessError(_lt("An administrator is required to read container sizing."))
    product = records(env, Product).browse(number).exists()
    if not product:
        return ""
    product.check_access("read")
    rows = records(env, LaneRegistration).search([("product_id", "=", product.id)], order="name")
    return "\n".join(line_for(env, product, row) for row in rows)


def line_for(env: api.Environment, product: Product, row: LaneRegistration) -> str:
    product_name, lane = str(product.name), str(row.name)
    settings: dict[str, object] = row["settings"] or {}
    pending = Size.model_validate(settings[SIZE_SETTING]) if SIZE_SETTING in settings else None
    try:
        if target := lane_host(env, product_name, lane):
            host = target.connect(process_secrets, reading=True)
            with closing(host.client):
                proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
                if lane == "production":
                    store = RequestStore(env.registry, Gate(host), env, host_id=target.id, default=target.is_default)
                    if connection := ProductionStorage.for_product(store, product_name):
                        with connection.open(host, reading=True) as production:
                            return lane_line(production, connection.proxy(production), product, lane, pending)
                return lane_line(host, proxy, product, lane, pending)
    except ContainerHostError, DockerException, OSError, ProxyError, ValueError:
        return f"{lane} · Not enforced"
    return f"{lane} · Not enforced"


def lane_line(host: ContainerHost, proxy: TraefikProxy, product: Product, lane: str, pending: Size | None) -> str:
    observed = serving_lane(host, proxy, product, lane)
    parts = lane_parts(observed)
    return sizing_label(observed, parts, host.observed_sizing(parts) if parts else {}, pending)


def serving_lane(host: ContainerHost, proxy: TraefikProxy, product: Product, lane: str) -> LaneReading:
    name = str(product.name)
    return (
        Lanes(host, proxy)
        .read(
            Scope(lane=(name, lane), storage=False),
            select=lambda reading: resolve(product.env, reading, {product.ids[0]}).reading,
        )
        .lane(name, lane)
    )


def lane_parts(lane: LaneReading) -> dict[str, str]:
    return {
        part.container: name
        for name, parts in (
            ("Web", [part for part in lane.instances if not part.is_update]),
            ("PostgreSQL", [db for pair in lane.data_sets for db in pair.databases]),
            ("Background service", lane.background_services),
        )
        for part in parts
        if part.state != InstanceState.STOPPED
    }


def serving_limits(lane: LaneReading, limits: dict[str, Limit | None]) -> tuple[Limit | None, ...]:
    active = lane.active
    if active is None:
        return ()
    web = limits.get(active.container)
    if active.data_set is None:
        return (web,)
    pair = lane.data_set(active.data_set)
    database = limits.get(pair.databases[0].container) if pair and len(pair.databases) == 1 else None
    return web, database


def expected_limits(size: Size, actual: tuple[Limit | None, ...]) -> tuple[Limit, ...]:
    app, database = size.parts(database=len(actual) == 2)
    return (app, database) if database is not None else (app,)


def sizing_label(lane: LaneReading, parts: dict[str, str], limits: dict[str, Limit | None], saved: Size | None) -> str:
    actual = serving_limits(lane, limits)
    active = lane.active
    applied = Size.from_mark(active.size_mark) if active else None
    uncapped = Limit(0, 0)
    if applied and len(limits) == len(actual) and actual == expected_limits(applied, actual):
        status = applied.label
    elif limits and all(value == uncapped for value in limits.values()) and None not in actual:
        status = "Uncapped"
    elif parts:
        status = " | ".join(
            f"{role} {limit.label if (limit := limits[name]) is not None else 'Not enforced'}" for name, role in parts.items()
        )
    else:
        status = "No running instance"
    if actual and None in actual and active and active.data_set and len(limits) < len(actual):
        status += " | PostgreSQL Not enforced"
    if isinstance(lane.route.file, Unread) or (lane.route.names and active is None):
        status += " | Serving container unverified"
    pending = (
        actual != expected_limits(saved, actual)
        if saved
        else applied is not None or any(value is not None and value != uncapped for value in actual)
    )
    when = "Pending until an accepted release changes the build ·" if lane.lane == "production" else "Next deploy"
    suffix = f" · {when} {saved.label if saved else 'Uncapped'}" if pending else ""
    return f"{lane.lane} · {status}{suffix}"
