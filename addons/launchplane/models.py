import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, LiteralString, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from launchplane.judge import Work
from launchplane.steps import PREVIOUS_CHECK_PROBLEM

from . import inventory
from .backups import Backup, BackupHealth, live_backups
from .hosts import default_host_record
from .people import visible_products
from .reports import PRELAUNCH, Product
from .requests import LaneRegistration, MoveRequest, records
from .status import owner


def read_inventory(env: api.Environment) -> dict[str, Any]:
    try:
        snapshot = inventory.read_snapshot(env)
    except inventory.InventoryUnavailable as error:
        raise UserError(str(error)) from error
    body = json.loads(snapshot.body)
    for row in body["lanes"]:
        lane = (row["product"], row["lane"])
        row["product_id"] = snapshot.lanes.get(lane)
        row["serving_build"] = snapshot.serving_builds.get(lane)
    for row in body["data_sets"]:
        row["product_id"] = snapshot.data_sets.get((row["product"], row["lane"], row["data_set"]))
    for row in body["instances"]:
        row["product_id"] = owner(snapshot.owners, row["product"], row["lane"], row.get("generation"))
    return body


def inventory_rows(env: api.Environment, collection: str, columns: LiteralString, identity: LiteralString) -> SQL:
    snapshot = read_inventory(env)
    rows = snapshot[collection]
    return SQL(
        "(SELECT 1 + (hashtextextended(%s, 0) & 4503599627370495) AS id, r.* FROM jsonb_to_recordset(%s::jsonb) AS r(%s))",
        SQL("ROW(%s, r.product_id)::text", SQL(identity)),
        json.dumps(rows),
        SQL("product_id integer, %s", SQL(columns)),
    )


def human_age(value: datetime) -> str:
    minutes = max(0, int((datetime.now(UTC) - value.replace(tzinfo=UTC)).total_seconds() // 60))
    hours = minutes // 60
    if not hours:
        return f"{minutes} min ago"
    days = hours // 24
    if not days:
        return f"{hours} {'hour' if hours == 1 else 'hours'} ago"
    return f"{days} {'day' if days == 1 else 'days'} ago"


@dataclass(frozen=True)
class DataHealth:
    held: bool
    status: str
    backup_age: str
    before_production: bool = False
    backup_at: datetime | None = None


def before_production(products: Product, observed: inventory.Snapshot | None, backed_up: set[int]) -> set[int]:
    candidates = products.sudo().filtered(lambda row: row.production_use == PRELAUNCH)
    if not candidates:
        return set()
    moves = records(candidates.env, MoveRequest).search([("product_id", "in", candidates.ids), ("lane", "=", "production")])
    attached = records(candidates.env, LaneRegistration).search([("product_id", "in", candidates.ids), ("name", "=", "production")])
    default = next(iter(default_host_record(candidates.env).ids), 0)
    attempted = set(moves["product_id"].ids)
    hosts = {row.ids[0]: row["host_id"].id or default for row in candidates if row["host_id"] or row.id in attempted}
    hosts.update({lane["product_id"].id: lane["host_id"].id or default for lane in attached})
    initial = {row.ids[0] for row in candidates if not row.public_address} - backed_up
    if observed is None:
        return initial - hosts.keys()
    body = json.loads(observed.body)
    found = {lane["product"] for lane in body["lanes"] if lane["lane"] == "production"}
    found.update(
        data["product"]
        for data in body["data_sets"]
        if data["lane"] == "production" and not observed.lanes.get((data["product"], "production"))
    )
    checked = {number for number, reading in observed.testing.items() if reading.proxy_runs}
    unchecked = {move["product_id"].id for move in moves if move["host_id"] and move["host_id"].id not in checked}
    empty = initial - hosts.keys()
    absent = {row.ids[0] for row in candidates if row.name not in found} - observed.production_subjects.keys()
    empty.update(number for number, host in hosts.items() if host in checked)
    return (empty & absent) - unchecked


def data_health(products: Product, observed: inventory.Snapshot | None) -> dict[int, DataHealth]:
    env, product_ids = products.env, products.ids
    receipts = records(env, Backup).search([("product_id", "in", product_ids)])
    live = live_backups(products, receipts, observed) if observed is not None else {}
    held = records(env, LaneRegistration).search(
        [("product_id", "in", product_ids), ("name", "=", "testing"), ("hold_since", "!=", False)]
    )
    holds: set[int] = set(held["product_id"].ids)
    empty = before_production(products, observed, set(receipts["product_id"].ids))
    result: dict[int, DataHealth] = {}
    for product in products:
        key = product.ids[0]
        if key in empty:
            result[key] = DataHealth(key in holds, "", "", before_production=True)
            continue
        health = live.get(key, BackupHealth(verified=[], testing_replica_missing=False))
        if health is None or (observed is None and product["description"] and product["description"].get("database")):
            result[key] = DataHealth(key in holds, "Backup unread", "")
            continue
        age = health.opened_at or (health.verified[0].captured_at if health.verified else None)
        needs_backup = age is None or health.testing_replica_missing
        described: dict[str, Any] = product["description"] or {}
        status = "Backup overdue" if described.get("database") and needs_backup else ""
        result[key] = DataHealth(key in holds, status, human_age(age) if age else "", backup_at=age)
    return result


def latest_moves(
    env: api.Environment, product_ids: list[int], lanes: list[str], *, outcomes_only: bool = False
) -> dict[tuple[int, str], MoveRequest]:
    model = records(env, MoveRequest)
    scope = [
        fields.Domain("product_id", "in", product_ids),
        fields.Domain("lane", "in", lanes),
        fields.Domain("work", "=", Work.MOVE.value),
    ]
    outcome = fields.Domain("stands", "not in", ["waiting", "working"])
    if outcomes_only:
        reopened = model.sudo().search(
            fields.Domain.AND(  # pyright: ignore[reportUnknownMemberType]
                [
                    *scope,
                    fields.Domain("stands", "=", "cancelled"),
                    fields.Domain("saved_error", "=like", PREVIOUS_CHECK_PROBLEM + "%"),
                ]
            )
        )
        outcome = fields.Domain.OR(  # pyright: ignore[reportUnknownMemberType]
            [fields.Domain("stands", "in", ["done", "failed"]), fields.Domain("id", "in", reopened.ids)]
        )
    latest = cast(
        list[tuple[int, str, int]],
        model.read_group(  # pyright: ignore[reportUnknownMemberType]
            fields.Domain.AND([*scope, outcome, fields.Domain([("attempt_ids", "!=", False)])]),  # pyright: ignore[reportUnknownMemberType]
            groupby=["product_id", "lane"],
            aggregates=["id:max"],
        ),
    )
    moves = model.browse([number for _, _, number in latest])
    return {(move["product_id"].id, str(move.lane)): move for move in moves}


class Observation(models.AbstractModel):
    _name = "launchplane.observation"
    _description = "Host observation"

    product_id = fields.Many2one("launchplane.product", string="Registration", readonly=True)
    product = fields.Char(readonly=True)
    lane = fields.Char(readonly=True)

    @api.model
    def fields_get(
        self, allfields: Collection[str] | None = None, attributes: Collection[str] | None = None
    ) -> dict[str, dict[str, Any]]:
        # Odoo probes computed fields by building a query. Only columns can be sorted on these inventory views.
        definitions = cast(Mapping[str, Any], self._fields)  # pyright: ignore[reportUnknownMemberType]
        if attributes is None:
            attributes = {key for field in definitions.values() for key, _ in field.description_attrs}
        result = super().fields_get(allfields, set(attributes) - {"sortable"})
        if "sortable" in attributes:
            for name, values in result.items():
                field = definitions[name]
                values["sortable"] = bool(field.column_type and (field.store or field.compute_sql))
        return result

    @api.model
    def _access_domain(self, operation: str) -> fields.Domain:
        domain = super()._access_domain(operation)
        if operation != "read" or domain.is_false():
            return domain
        products = visible_products(self.env)
        if products is None:
            return domain
        return domain & fields.Domain("product_id", "in", sorted(products)) if products else fields.Domain.FALSE


class Lane(models.Model):
    _name = "launchplane.lane"
    _description = "Launchplane Lane"
    _inherit = "launchplane.observation"
    _auto = False
    _rec_name = "lane"

    condition = fields.Char(readonly=True)
    work = fields.Char(readonly=True)
    serving_build = fields.Char(readonly=True)
    problems = fields.Text(compute="_compute_problems", depends_context=("uid",))
    last_move_id = fields.Many2one("launchplane.request", compute="_compute_last_move", depends_context=("uid",))
    last_move_status = fields.Char(compute="_compute_last_move", depends_context=("uid",))
    staff_testing = fields.Char(compute="_compute_data_health", depends_context=("uid",))
    backup_status = fields.Char(compute="_compute_data_health", depends_context=("uid",))
    last_backup = fields.Char(compute="_compute_data_health", depends_context=("uid",))

    def _compute_data_health(self) -> None:
        facts = data_health(self["product_id"], inventory.read_snapshot(self.env))
        for lane in self:
            data = facts.get(lane["product_id"].id, DataHealth(held=False, status="", backup_age=""))
            testing = lane["lane"] == "testing"
            lane.staff_testing = "Staff testing" if data.held and testing else False
            lane.backup_status = (data.status or False) if testing else False
            lane.last_backup = (data.backup_age or False) if testing else False

    def _compute_problems(self) -> None:
        snapshot = read_inventory(self.env)
        problems = {(row["product_id"], row["product"], row["lane"]): "\n".join(row["problems"]) for row in snapshot["lanes"]}
        for lane in self:
            lane.problems = problems.get((lane["product_id"].id or None, lane["product"], lane["lane"]), "")

    def _compute_last_move(self) -> None:
        move_by_lane = latest_moves(self.env, self["product_id"].ids, [str(lane["lane"]) for lane in self])
        for lane in self:
            move = move_by_lane.get((lane["product_id"].id, lane["lane"]))
            lane["last_move_id"] = move.id if move else False
            lane["last_move_status"] = move.stands if move else False

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(
            self.env,
            "lanes",
            "product text, lane text, condition text, work text, serving_build text",
            "ROW(r.product, r.lane)::text",
        )


class Instance(models.Model):
    _name = "launchplane.instance"
    _description = "Launchplane Instance"
    _inherit = "launchplane.observation"
    _auto = False
    _rec_name = "container"

    container = fields.Char(readonly=True)
    build = fields.Char(readonly=True)
    state = fields.Char(readonly=True)

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(
            self.env, "instances", "product text, lane text, container text, build text, state text", "r.container"
        )


class DataSet(models.Model):
    _name = "launchplane.data.set"
    _description = "Launchplane Data Set"
    _inherit = "launchplane.observation"
    _auto = False
    _rec_name = "data_set"

    data_set = fields.Char(readonly=True)

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(
            self.env, "data_sets", "product text, lane text, data_set text", "ROW(r.product, r.lane, r.data_set)::text"
        )
