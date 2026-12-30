from contextlib import closing, suppress

from docker.errors import DockerException
from odoo import api
from odoo.exceptions import AccessError, UserError
from odoo.http import request
from odoo.tools.translate import LazyTranslate

from launchplane.act import Lanes, Scope
from launchplane.container_host import ContainerHost
from launchplane.control_release import RELEASES_ITSELF, is_own_production
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import TEST_COPY_ONLY, InstanceState, LaneReading, Unread, is_test_copy
from launchplane.judge import Work
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import SITE_ARCHIVED, Gate
from launchplane.restart import Restart
from launchplane.sizing import SIZE_SETTING, Limit, OdooSize, Size, WebSize

from .backup_work import ProductionStorage
from .boundary import process_secrets
from .hosts import lane_host
from .operations import OperationsUnavailable, call_operation
from .people import can_operate, is_director
from .provenance import resolve
from .reports import LIVE, Product
from .requests import LaneRegistration, MoveRequest, records
from .store import RequestStore, active_lane_request_domain, lock_lane, try_lane_turn

_lt = LazyTranslate(__name__)


def request_restart(product: Product, workers: int | None, memory_mib: int | None) -> int:
    env, name = product.env, str(product.name)
    if not is_director(env):
        raise AccessError(_lt("Only the Director can do this."))
    if is_own_production(name, "production"):
        raise UserError(_lt(RELEASES_ITSELF))
    if (workers is None) != (memory_mib is None):
        raise UserError(_lt("Choose both the HTTP worker count and web memory in MiB, or leave both unchanged."))
    try:
        plan = Restart(workers=workers, memory_mib=memory_mib)
    except ValueError as error:
        raise UserError(_lt("Choose whole numbers for workers and memory above the Odoo master reserve.")) from error
    lock_lane(env, name, "production")
    lane = records(env, LaneRegistration).search([("product_id", "=", product.id), ("name", "=", "production")], limit=1)
    if not product.active:
        raise UserError(_lt(SITE_ARCHIVED))
    if product.production_use != LIVE or not lane or not RequestStore.description(product).odoo:
        raise UserError(_lt("Restart needs a Live Odoo website."))
    requests = records(env, MoveRequest).sudo()
    active = requests.search(active_lane_request_domain(name, "production"))
    if len(active) == 1 and active.work == Work.RESTART and active.needs_operator and workers is None:
        active.write({"needs_operator": False, "waiting_for": False, "retry_at": False})
        return active.ids[0]
    if active or not try_lane_turn(env, name, "production"):
        raise UserError(_lt("Another change is running. Try again after it."))
    row = requests.create(
        {
            "product": name,
            "product_id": product.id,
            "lane": "production",
            "lane_id": lane.id,
            "host_id": lane["host_id"].id,
            "work": Work.RESTART,
            "asked_by_id": env.uid,
            "asked_by": env.user["name"],
            "applied_settings": plan.model_dump(),
        }
    )
    return row.ids[0]


def sizing_lines(env: api.Environment, product: Product) -> str:
    rows = records(env, LaneRegistration).search([("product_id", "=", product.id)], order="name")
    if not rows or not request:
        return ""
    if is_test_copy():
        return TEST_COPY_ONLY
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
    if isinstance(applied, Size) and len(limits) == len(actual) and actual == expected_limits(applied, actual):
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
    if lane.lane == "production":
        if isinstance(applied, WebSize) and actual and (web := actual[0]):
            suggested = OdooSize.within(web, applied.database).workers
            status += f" | HTTP workers {applied.workers} (suggested {suggested})"
        return f"{lane.lane} · {status}"
    pending = (
        actual != expected_limits(saved, actual)
        if saved
        else applied is not None or any(value is not None and value != uncapped for value in actual)
    )
    suffix = f" · Next deploy {saved.label if saved else 'Uncapped'}" if pending else ""
    return f"{lane.lane} · {status}{suffix}"
