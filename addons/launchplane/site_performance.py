from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, time
from zoneinfo import ZoneInfo

from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.tools import SQL

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import EASTERN, eastern_time
from launchplane.instance import InstanceState, LaneReading
from launchplane.performance import INTERVAL, STEP, IncompleteReadingError, Performance, Reading, read_period, sample
from launchplane.proxy import TraefikProxy

from .backup_work import ProductionStorage
from .boundary import process_secrets
from .description import product_description
from .hosts import Host, lane_host
from .reports import LIVE, Product
from .requests import LaneRegistration, records
from .sizing_status import serving_lane

type History = dict[int, list[dict[str, Reading]]]
WEEK = timedelta(days=7)
PERIOD = timedelta(seconds=INTERVAL)


def describe(data: Performance, *, brief: bool = False) -> str:
    parts = [f"{name} {load.description()}" for name, load in data.parts.items()]
    if requests := data.traffic:
        response = f"{requests.requests} completed requests · {requests.log_errors} log errors"
        if requests.requests:
            response += (
                f" · {requests.average} ms average ({requests.sql / requests.requests:.0f} ms SQL)"
                f" · {requests.slow} over 2 s · {requests.client_errors} HTTP 4xx · {requests.server_errors} HTTP 5xx"
            )
        if requests.slow_elapsed:
            response += f" · SQL took {requests.slow_sql / requests.slow_elapsed:.0%} of slow request time"
        if brief:
            return response
        parts.insert(0, response)
    return " · ".join(parts)


class SiteWindow(models.Model):
    _name = "launchplane.site.window"
    _description = "Five minutes of site performance"
    _order = "started desc"
    _log_access = False

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    started = fields.Datetime(required=True, index=True)
    measurements = fields.Json(readonly=True)
    failed_at = fields.Datetime(readonly=True)
    summary = fields.Text(compute="_compute_summary")
    _one_period = models.Constraint("unique(product_id, started)")

    def _compute_summary(self) -> None:
        for row in self:
            row.summary = describe(Performance.model_validate(row["measurements"])) if row["measurements"] else "Incomplete reading"


def summary(history: Iterable[SiteWindow], now: datetime) -> str:
    latest: datetime | None = None
    failed: datetime | None = None
    days: dict[str, tuple[datetime, Performance]] = {}
    lines: list[str] = []
    for row in history:
        if not row["measurements"]:
            if latest is None:
                failed = row["failed_at"].replace(tzinfo=UTC)
            continue
        start: datetime = row["started"].replace(tzinfo=UTC)
        data = Performance.model_validate(row["measurements"])
        if latest is None:
            end = start + PERIOD
            latest = end
            age = max(0, int((now - end).total_seconds())) // 60
            lines.append(f"Five minutes ending {eastern_time(end, now)} ({age} min ago)\n{describe(data)}")
        day = start.astimezone(ZoneInfo(EASTERN)).date().isoformat()
        if day not in days or data.severity > days[day][1].severity:
            days[day] = start, data
    if latest and (failed or now - latest > PERIOD + timedelta(seconds=STEP)):
        failed = latest
    if failed:
        lines.insert(0, f"No complete readings since {eastern_time(failed, now, show_date=True)}.")
    if any(data.traffic for _, data in days.values()):
        lines.append("Worst five minutes each day by total time beyond two seconds per request")
        lines.extend(f"{eastern_time(start, now, show_date=True)} · {describe(data, brief=True)}" for start, data in days.values())
    return "\n".join(lines) or f"No measurements recorded since {eastern_time(now - WEEK, now, show_date=True)}."


def components(lane: LaneReading) -> dict[str, str]:
    web = lane.active
    if not web or web.state != InstanceState.RUNNING or web.is_update:
        raise IncompleteReadingError
    names = {"Web": web.container}
    if web.data_set:
        pair = lane.data_set(web.data_set)
        if not pair:
            raise IncompleteReadingError
        [database] = pair.databases
        names["Database"] = database.container
    if lane.background_services:
        [jobs] = lane.background_services
        if jobs.instance != web.container:
            raise IncompleteReadingError
        names["Jobs"] = jobs.container
    return names


def measure(product: Product, history: History, tick: int) -> Performance | None:
    number = product.ids[0]
    previous = history.pop(number, []) if not tick % INTERVAL else []
    target = lane_host(product.env, str(product.name), "production")
    if target is None:
        raise IncompleteReadingError
    with closing(target.connect(process_secrets, reading=True)) as host:
        host.inventory_deadline = monotonic() + STEP / 2
        storage = ProductionStorage.for_registration(product)
        proxy = (
            storage.proxy(host) if storage else TraefikProxy(host, attached_address=None if target.is_default else target.address)
        )
        lane = serving_lane(host, proxy, product, "production")
        containers = {role: host.client.containers.get(name) for role, name in components(lane).items()}
        point = {role: sample(container) for role, container in containers.items()}
        history.setdefault(number, []).append(point)
        if not previous:
            return None
        odoo = product_description(product["description"]).odoo is not None
        return read_period(containers["Web"], tick - INTERVAL, [*previous, point], odoo=odoo)


def collect(env: api.Environment, numbers: list[int], history: History, tick: int, stopped: Event) -> None:
    windows = records(env, SiteWindow)
    start = datetime.fromtimestamp((tick - 1) // INTERVAL * INTERVAL, UTC).replace(tzinfo=None)
    for product in records(env, Product).browse(numbers):
        if stopped.is_set():
            return
        number = product.ids[0]
        # noinspection PyBroadException
        try:
            with env.cr.savepoint():
                result = measure(product, history, tick)
                if result is None:
                    continue
                values = {"measurements": result.model_dump(mode="json")}
        except Exception:  # noqa: BLE001 a failed guest must not prevent reads of other sites
            # Host errors can contain request text. Keep only when collection failed.
            previous = windows.search([("product_id", "=", number)], limit=1)
            values = {"failed_at": previous.failed_at or start}
        if not windows.search_count([("product_id", "=", number), ("started", "=", start)], limit=1):
            windows.create([{"product_id": number, "started": start, **values}])


def expire(env: api.Environment, tick: int) -> None:
    before = datetime.fromtimestamp(tick, UTC).replace(tzinfo=None) - WEEK
    records(env, SiteWindow).search([("started", "<", before)]).unlink()


def sweep(registry: Registry, target: Host, history: History, tick: int, stopped: Event) -> None:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        cursor.execute(SQL("SELECT pg_try_advisory_xact_lock(4, %s)", target.id or 0))  # pyright: ignore[reportUnknownMemberType]
        if cursor.fetchone() != (True,):
            return
        hosts = [target.id, False] if target.is_default else [target.id]
        lanes = records(env, LaneRegistration).search(
            [
                ("host_id", "in", hosts),
                ("name", "=", "production"),
                ("product_id.production_use", "=", LIVE),
                ("product_id.name", "!=", CONTROL_PRODUCT),
            ]
        )
        numbers = {
            lane["product_id"].id
            for lane in lanes
            if not lane["product_id"]["description"] or not lane["product_id"]["description"].get("single_instance")
        }
        for removed in history.keys() - numbers:
            del history[removed]
        collect(env, sorted(numbers), history, tick, stopped)
    if not tick % INTERVAL:
        with registry.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(3, 3)")  # pyright: ignore[reportUnknownMemberType]
            if cursor.fetchone() == (True,):
                expire(api.Environment(cursor, SUPERUSER_ID, {}), tick)


def run_measurements(registry: Registry, target: Host, stopped: Event) -> None:
    history: History = {}
    previous = 0
    while not stopped.is_set():
        tick = int(time()) // STEP * STEP
        if tick != previous + STEP:
            history.clear()
        previous = tick
        # noinspection PyBroadException
        try:
            sweep(registry, target, history, tick, stopped)
        except Exception:  # noqa: BLE001 never let the optional reader stop the worker or log raw host errors
            history.clear()
        stopped.wait(max(0, tick + STEP - time()))


class SitePerformance(models.Model):
    _inherit = "launchplane.product"

    performance_lines = fields.Text(compute="_compute_performance", groups="base.group_system")
    performance_ids = fields.One2many("launchplane.site.window", "product_id", readonly=True, groups="base.group_system")

    def _compute_performance(self) -> None:
        now = datetime.now(UTC)
        for product in self:
            windows = records(self.env, SiteWindow).search(
                [
                    ("product_id", "=", product.id),
                    ("started", ">=", (now - WEEK).replace(tzinfo=None)),
                ]
            )
            product.performance_lines = summary(iter(windows), now)
