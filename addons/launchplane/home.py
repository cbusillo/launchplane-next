import asyncio
import json
import logging
from ast import literal_eval
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from os import getenv
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any, cast

from odoo import api, fields, models
from odoo.exceptions import AccessError, MissingError
from odoo.http import request
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import ProgrammingError
from psycopg2.errors import QueryCanceled

from launchplane.backup import CONTROL_FRESHNESS, read_control_backup_status
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.instance import InstanceState, web_address_of
from launchplane.judge import Condition, Kind, Standing, Work
from launchplane.proxy import public_lane_url
from launchplane.public_check import Outcome, Result, Target, check_products
from launchplane.record import Stands
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer, WebAddressJudged

from . import inventory
from .controllers import current as current_request
from .decisions import Question, is_director_session
from .description import product_description
from .hosts import default_host_record
from .models import DataHealth, data_health, human_age, latest_moves
from .people import has_group
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records

type LaneKey = tuple[int, str]
CONTROL_STATUS = Path("/run/launchplane-control-backup/status.json")
PUBLIC_CHECK_INTERVAL = 30
_logger = logging.getLogger(__name__)


class PublicCheck(models.Model):
    _name = "launchplane.public.check"
    _description = "Public production check"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade", index=True)
    address = fields.Char(required=True)
    health_path = fields.Char(required=True)
    outcome = fields.Selection([(value.value, value.value) for value in Outcome], required=True)  # pyright: ignore[reportArgumentType]
    reason = fields.Char()
    observed = fields.Datetime(required=True)
    previous_observed = fields.Datetime()
    checked = fields.Datetime()
    latest = fields.Boolean()

    _one_latest = models.UniqueIndex("(product_id) WHERE latest")


def latest_public_checks(env: api.Environment, products: list[int]) -> dict[int, PublicCheck]:
    rows = records(env, PublicCheck).sudo().search([("latest", "=", True), ("product_id", "in", products)])
    return {row["product_id"].id: row for row in rows}


def public_targets(env: api.Environment) -> dict[int, Target]:
    products = records(env, Product).search([("public_address", "!=", False), ("host_id", "=", False)])
    registrations = records(env, LaneRegistration).search([("product_id", "in", products.ids)])
    managed = set(registrations["product_id"].ids)
    return {
        row.ids[0]: Target(row["public_address"], product_description(row["description"]).health_path)
        for row in products
        if row.ids[0] not in managed
    }


def same_target(row: PublicCheck | None, target: Target) -> bool:
    return bool(row and row.address == target.address and row.health_path == target.health_path)


def save_public_checks(env: api.Environment, targets: dict[int, Target], results: dict[int, Result]) -> None:
    model = records(env, PublicCheck)
    latest = latest_public_checks(env, list(results))
    current = public_targets(env)
    new: list[dict[str, Any]] = []
    for number, result in results.items():
        target = targets[number]
        if current.get(number) != target:
            continue
        row = latest.get(number)
        at = result.at.replace(tzinfo=None)
        previous = row.observed if row else False
        if previous and previous >= at:
            continue
        same = same_target(row, target)
        previous_check = row.checked if row and same else False
        values = {
            "product_id": number,
            "address": target.address,
            "health_path": target.health_path,
            "outcome": result.outcome.value,
            "reason": result.reason,
            "observed": at,
            "checked": previous_check if result.outcome is Outcome.STUCK else at,
        }
        gap = bool(previous and at - previous > timedelta(seconds=2 * PUBLIC_CHECK_INTERVAL))
        if not row or not same or row.outcome != result.outcome or (gap and row.outcome != Outcome.STUCK):
            new.append(values | {"previous_observed": previous if same else False})
        if row:
            row.write(values)
        else:
            new.append(values | {"latest": True})
    if new:
        model.create(new)


def sweep_public_checks(registry: Registry, stopped: Event) -> None:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        targets = public_targets(env)
        last_attempt = {
            number: at.replace(tzinfo=UTC)
            for number, row in latest_public_checks(env, list(targets)).items()
            if (at := row.observed)
        }
        order = sorted(targets, key=lambda number: last_attempt.get(number, datetime.min.replace(tzinfo=UTC)))
    if not targets or stopped.is_set():
        return
    try:
        results = asyncio.run(check_products({number: targets[number] for number in order}))
    except Exception:
        _logger.exception("The public production sweep failed.")
        results = {number: Result(Outcome.STUCK, "Public check unavailable") for number in targets}
    if results and not stopped.is_set():
        with registry.cursor() as cursor:
            save_public_checks(api.Environment(cursor, SUPERUSER_ID, {}), targets, results)


def run_public_checks(registry: Registry, stopped: Event) -> None:
    while not stopped.is_set():
        next_sweep = monotonic() + PUBLIC_CHECK_INTERVAL
        try:
            sweep_public_checks(registry, stopped)
        except Exception:
            _logger.exception("Could not read or save public production checks.")
        stopped.wait(max(0, next_sweep - monotonic()))


@dataclass(frozen=True)
class LaneCheck:
    lane: LaneAnswer
    address: WebAddressJudged | None
    active: InstanceAnswer | None
    at: datetime
    serving: bool
    paused: bool


@dataclass(frozen=True)
class Surface:
    label: str
    reason: str = ""


@dataclass
class Observed:
    checks: dict[LaneKey, LaneCheck] = field(default_factory=dict[LaneKey, LaneCheck])
    failed_hosts: set[str] = field(default_factory=set[str])
    unavailable: bool = False


def observe(snapshot: inventory.Snapshot | None) -> Observed:
    if snapshot is None:
        return Observed(unavailable=True)
    body = json.loads(snapshot.body)
    answer = RunningAnswer.model_validate(body)
    result = Observed(failed_hosts=set(body.get("host_errors", {})))
    addresses = {row.web_address: row for row in answer.web_addresses}
    instances = {row.container: row for row in answer.instances}
    for lane in answer.lanes:
        key = lane.product, lane.lane
        if (owner := snapshot.lanes.get(key)) is None:
            continue
        address = addresses.get(web_address_of(*key))
        active = instances.get(address.sends_to_container or "") if address else None
        serving = bool(
            active
            and address
            and snapshot.owners.get((*key, str(active.generation))) == owner
            and address.standing is Standing.GOOD
            and snapshot.serving_builds.get(key)
        )
        paused = (
            lane.lane.startswith("preview-")
            and any(finding.kind is Kind.ROUTE_DISABLED for finding in lane.findings)
            and any(
                part.state is InstanceState.PAUSED and snapshot.owners.get((*key, str(part.generation))) == owner
                for part in instances.values()
            )
        )
        result.checks[owner, lane.lane] = LaneCheck(
            lane, address, active, snapshot.lane_read_at.get(key, answer.read_at), serving, paused
        )
    return result


def failed_over_previous(check: LaneCheck | None, last: MoveRequest, serving: MoveRequest) -> bool:
    if not check or not check.serving or not check.active or not last or last.stands != Stands.FAILED:
        return False
    if last.release_original:
        return check.active.container == last.release_original
    return bool(serving and serving.ids[0] < last.ids[0] and serving.stands == Stands.DONE and serving.lane == last.lane)


def lane_surface(check: LaneCheck | None, unread: bool, move: MoveRequest, data: DataHealth, failed: bool) -> Surface:
    address = check.address if check else None
    if check and check.paused:
        return Surface("Paused")
    if address and address.answers is False and not address.shows_back_soon_page:
        return Surface("Down", "Site unreachable")
    if move and (move.overdue or move.needs_operator):
        return Surface("Stuck", "Move overdue" if move.overdue else "Operator needed")
    if move and move.stands == Stands.WORKING and move.work in (Work.MOVE, Work.REFRESH):
        return Surface("Deploying")
    if unread:
        return Surface("Stuck", "Host check unavailable")
    if failed:
        return Surface("Release failed") if check and check.lane.lane == "production" else Surface("Stuck", "Update failed")
    if data.status:
        return Surface(data.status)
    if check and (not check.serving or check.lane.condition != Condition.GOOD):
        return Surface("Stuck", "Check unconfirmed" if not check.serving else "Lane check failed")
    if data.held:
        return Surface("Staff testing")
    return Surface("Healthy" if check else "")


def lane_card(name: str, check: LaneCheck | None, surface: Surface, serving: MoveRequest, repository: str) -> dict[str, Any]:
    address = check.address if check else None
    match = PREVIEW.fullmatch(name)
    server = check.active if check and check.serving else None
    return {
        "name": f"PR #{match[1]}" if match else name.capitalize(),
        "label": surface.label,
        "reason": surface.reason,
        "checked": check.at.isoformat() if address and address.answers is not None and check else None,
        "observed": check.at.isoformat() if check else None,
        "serving": serving.display_name if serving and server else "",
        "url": public_lane_url(address.web_address) if address and address.sends_to_container else "",
        "pr": f"https://github.com/{repository}/pull/{match[1]}" if match and repository else "",
        "detail": address.error or "" if address else "",
    }


def public_card(card: dict[str, Any], target: Target, check: PublicCheck | None) -> dict[str, Any]:
    if not check or not same_target(check, target):
        return card | {"url": target.address}
    return card | {
        "label": check.outcome,
        "reason": check.reason or "",
        "checked": check.checked.replace(tzinfo=UTC).isoformat() if check.checked else None,
        "observed": check.observed.replace(tzinfo=UTC).isoformat() if check.observed else None,
        "url": target.address,
    }


def control_backup_age() -> str:
    status = read_control_backup_status(CONTROL_STATUS)
    if status is None:
        return "Backup overdue · No off-host copy yet"
    parts: list[str] = []
    if not status.captured_at or datetime.now(UTC) - status.captured_at > CONTROL_FRESHNESS:
        parts.append("Backup overdue")
    if status.deferred:
        parts.append("Backup deferred for upgrade")
    elif not status.intact:
        parts.append("Backup check failed")
    if status.guid and status.captured_at:
        parts.append(f"Data from {human_age(status.captured_at)}")
        if verified_at := status.last_verified_at:
            parts.append(f"Verified {human_age(verified_at)}")
    else:
        parts.append("No off-host copy yet")
    return " · ".join(parts)


def product_row(
    product: Product,
    observed: Observed,
    registered: dict[str, str],
    moves: dict[LaneKey, MoveRequest],
    latest: dict[LaneKey, MoveRequest],
    generations: dict[tuple[int, str], MoveRequest],
    data: DataHealth,
    public: PublicCheck | None,
) -> dict[str, Any]:
    product_id = product.ids[0]
    description = product_description(product["description"])
    kind = "Odoo" if description.odoo or product.name == CONTROL_PRODUCT else "Website" if product["description"] else ""
    publisher = description.odoo or description.publisher
    repository = publisher.repository if publisher else ""
    checks = {name: value for (owner, name), value in observed.checks.items() if owner == product_id}
    current = {name for owner, name in moves if owner == product_id}
    fallback = records(product.env, MoveRequest)
    cards: dict[str, dict[str, Any]] = {}
    lanes: set[str] = {"testing", "production", *checks, *registered, *current}
    for name in sorted(lanes):
        key = product_id, name
        check = checks.get(name)
        active = check.active if check else None
        last = latest.get(key, fallback)
        unread = name in registered and (observed.unavailable or registered[name] in observed.failed_hosts) and check is None
        lane_data = data if name == "testing" and (check or name in registered) else DataHealth(False, "", "")
        serving = generations.get((product_id, str(active.generation)), fallback) if active else fallback
        surface = lane_surface(check, unread, moves.get(key, fallback), lane_data, failed_over_previous(check, last, serving))
        cards[name] = lane_card(name, check, surface, serving, repository)

    last_production = latest.get((product_id, "production"))
    testing, production = cards.pop("testing"), cards.pop("production")
    host = product["host_id"]
    if not host and not registered and not checks and (address := product["public_address"]):
        production = public_card(production, Target(address, description.health_path), public)
    previews_unread = not cards and host and (observed.unavailable or host.name in observed.failed_hosts)
    control_backup = product.name == CONTROL_PRODUCT and getenv("LAUNCHPLANE_CONTROL_BACKUP") == "1"
    product_backup = data.backup_age or ("Backup unread" if data.status == "Backup unread" else "")
    return {
        "id": product_id,
        "name": product.display_name,
        "kind": kind,
        "client": product["client_id"].name or "",
        "testing": testing,
        "production": production,
        "previews": list(cards.values()),
        "preview": {"label": "Stuck", "reason": "Host check unavailable"} if previews_unread else {"label": "", "reason": ""},
        "backup_label": "Off-host backup" if control_backup else "Last verified backup",
        "backup": control_backup_age() if control_backup else product_backup,
        "last": {
            "id": last_production.id,
            "name": last_production.display_name,
            "result": str(last_production.stands).capitalize(),
            "age": human_age(last_production.ended_at) if last_production.ended_at else "",
        }
        if last_production
        else None,
    }


def _open_questions(env: api.Environment, products: list[int]) -> dict[str, Any] | None:
    if not is_director_session(env):
        return None
    try:
        with env.cr.savepoint(flush=False):
            action = env.ref("launchplane.action_needs_you").read(
                ["context", "domain", "name", "path", "res_model", "target", "type", "views"]
            )[0]
            scope = fields.Domain("product_id", "in", products) | fields.Domain("product_id", "=", False)
            domain = fields.Domain(literal_eval(action["domain"])) & scope
            # noinspection PyProtectedMember
            groups = cast(
                list[tuple[Product, int, int]],
                records(env, Question)._read_group(domain, ["product_id"], ["__count", "id:min"]),  # pyright: ignore[reportPrivateUsage,reportUnknownMemberType]
            )
    except (AccessError, MissingError, ProgrammingError, QueryCanceled, ValueError, SyntaxError) as error:
        _logger.warning("Could not read open questions for Home (%s)", type(error).__name__)
        return {"total": None, "by_product": {}, "action": None}
    return {
        "total": sum(count for _, count, _ in groups),
        "by_product": {product.id: {"count": count, "first": first} for product, count, first in groups if product},
        "action": {**action, "domain": list(domain)},
    }


class HomeProduct(models.Model):
    _inherit = "launchplane.product"

    @api.model
    @api.readonly
    def home_dashboard(self) -> dict[str, Any]:
        if not has_group(self.env, "base.group_system"):
            # noinspection PyProtectedMember,PyUnresolvedReferences
            raise AccessError(self.env._("Only administrators can open Launchplane Home."))  # pyright: ignore[reportUnknownMemberType]
        products = records(self.env, Product).search([])
        signed_in = not request or current_request.session.uid == self.env.uid
        public = latest_public_checks(self.env, products.ids) if signed_in else {}
        try:
            snapshot = inventory.read_snapshot(self.env)
        except inventory.InventoryUnavailable:
            snapshot = None
        observed = observe(snapshot)
        backups = data_health(products, snapshot)
        default_host = default_host_record(self.env).name or ""
        registered: dict[int, dict[str, str]] = defaultdict(dict)
        for lane in records(self.env, LaneRegistration).search([("product_id", "in", products.ids)]):
            registered[lane["product_id"].id][str(lane.name)] = lane["host_id"].name or default_host
        requests = records(self.env, MoveRequest)
        current = requests.search([("product_id", "in", products.ids), ("stands", "in", ["working", "waiting"])], order="id")
        moves = {(row["product_id"].id, str(row.lane)): row for row in current if row.stands == Stands.WORKING}
        for row in current:
            moves.setdefault((row["product_id"].id, str(row.lane)), row)
        lanes = {"production", *(name for _, name in observed.checks)}
        latest = latest_moves(self.env, products.ids, sorted(lanes), outcomes_only=True)
        active_generations: set[str] = set()
        for check in observed.checks.values():
            active = check.active
            if check.serving and active is not None and isinstance(active.generation, str):
                active_generations.add(active.generation)
        generations = {
            (row["product_id"].id, str(row.generation)): row
            for row in requests.search(
                [
                    ("product_id", "in", products.ids),
                    ("generation", "in", list(active_generations)),
                ]
            )
        }
        return {
            "rows": [
                product_row(
                    product,
                    observed,
                    registered[product.ids[0]],
                    moves,
                    latest,
                    generations,
                    backups[product.ids[0]],
                    public.get(product.ids[0]),
                )
                for product in products
            ],
            "at": datetime.now(UTC).isoformat(),
            "questions": _open_questions(self.env, products.ids),
        }
