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
from launchplane.sizing import SIZE_SETTING, Size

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
                        with connection.open(host, maintenance=True) as production:
                            return lane_line(production, connection.proxy(production), product, lane, pending)
                return lane_line(host, proxy, product, lane, pending)
    except ContainerHostError, DockerException, OSError, ProxyError, ValueError:
        return f"{lane} · Not enforced"
    return f"{lane} · Not enforced"


def lane_line(host: ContainerHost, proxy: TraefikProxy, product: Product, lane: str, pending: Size | None) -> str:
    name = str(product.name)
    observed = (
        Lanes(host, proxy)
        .read(
            Scope(lane=(name, lane), storage=False),
            select=lambda reading: resolve(product.env, reading, {product.ids[0]}).reading,
        )
        .lane(name, lane)
    )
    if isinstance(observed.route.file, Unread) or (observed.route.names and observed.active is None):
        return f"{lane} · Not enforced"
    stamp = observed.active.size_mark if observed.active else None
    applied = Size.from_mark(stamp)
    current = applied_label(host, observed, applied)
    if pending != applied:
        return f"{lane} · {current} · Next deploy {pending.label if pending else 'Uncapped'}"
    return f"{lane} · {current}"


def applied_label(host: ContainerHost, lane: LaneReading, size: Size | None) -> str:
    active = lane.active
    if active is None:
        return "No running instance"
    if active.state != InstanceState.RUNNING:
        return "Not enforced"
    if size is None:
        return "Uncapped"
    data = lane.data_set(active.data_set)
    app, database = size.parts(database=active.data_set is not None)
    names = [(active.container, app)]
    if database is not None:
        if data is None or len(data.databases) != 1:
            return f"{size.label} · Not enforced"
        names.append((data.databases[0].container, database))
    return size.label if host.enforces_sizing(names) else f"{size.label} · Not enforced"
