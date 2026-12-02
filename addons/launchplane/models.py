import json
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, LiteralString, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from launchplane.docker_answers import ContainerHostError
from launchplane.instance import Unread
from launchplane.judge import Work

from . import inventory
from .backups import Backup, VerifiedBackup, verified_backups
from .boundary import container_host
from .people import visible_products
from .requests import LaneRegistration, MoveRequest, records
from .status import owner


def read_inventory(env: api.Environment) -> dict[str, Any]:
    try:
        snapshot = inventory.read_snapshot(env)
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
    except inventory.InventoryUnavailable as error:
        raise UserError(str(error)) from error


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
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 1440:
        hours = minutes // 60
        return f"{hours} {'hour' if hours == 1 else 'hours'} ago"
    days = minutes // 1440
    return f"{days} {'day' if days == 1 else 'days'} ago"


@dataclass(frozen=True)
class BackupHealth:
    verified: list[VerifiedBackup]
    testing_replica_missing: bool


def live_backups(backups: Backup, observed: inventory.Snapshot) -> dict[int, BackupHealth | None]:
    if not backups:
        return {}
    grouped = backups.grouped("product_id")
    if not observed.proxy_runs:
        return dict.fromkeys(product.id for product in grouped)
    try:
        host = container_host()
        with closing(host.client):
            storage = host.lane_storage()
            result: dict[int, BackupHealth | None] = {}
            filesystems = storage.inventory()
            for product, rows in grouped.items():
                name = product.name
                data_set = observed.testing_data_sets.get(name)
                if isinstance(data_set, Unread) or (data_set is not None and observed.lanes.get((name, "testing")) != product.id):
                    result[product.id] = None
                    continue
                try:
                    replicas = storage.replicas(name, product.id, inventory=filesystems)
                    verified = verified_backups(rows, replicas)
                    origin = storage.testing_replica(filesystems, name, data_set) if data_set is not None else None
                    result[product.id] = BackupHealth(
                        verified, origin is not None and all(backup.snapshot.name != origin for backup in verified)
                    )
                except ContainerHostError, KeyError, OSError:
                    result[product.id] = None
            return result
    except ContainerHostError, KeyError, OSError:
        return dict.fromkeys(product.id for product in grouped)


class Observation(models.AbstractModel):
    _name = "launchplane.observation"
    _description = "Host observation"

    product_id = fields.Many2one("launchplane.product", string="Registration", readonly=True)
    product = fields.Char(readonly=True)
    lane = fields.Char(readonly=True)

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
        product_ids = self["product_id"].ids
        receipts = records(self.env, Backup).search([("product_id", "in", product_ids)])
        live = live_backups(receipts, inventory.read_snapshot(self.env)) if receipts else {}
        pending = records(self.env, MoveRequest).search(
            [("product_id", "in", product_ids), ("stands", "in", ["working", "waiting"]), ("accepted_backup_id", "!=", False)]
        )
        overdue: set[int] = set()
        for request in pending:
            product = request["product_id"].id
            invited = request.invited_at
            health = live.get(product)
            if not isinstance(invited, datetime) or not any(
                request["accepted_backup_id"].id == backup.receipt_id
                and not backup.snapshot.needs_refresh_at(invited.replace(tzinfo=UTC))
                for backup in (health.verified if health is not None else [])
            ):
                overdue.add(product)
        held = records(self.env, LaneRegistration).search(
            [("product_id", "in", product_ids), ("name", "=", "testing"), ("hold_since", "!=", False)]
        )
        holds: set[int] = set(held["product_id"].ids)
        data: set[int] = set()
        for row in self:
            description: dict[str, Any] = row["product_id"]["description"] or {}
            if description.get("database"):
                data.add(row["product_id"].id)
        for lane in self:
            key = lane["product_id"].id
            lane.staff_testing = "Staff testing" if key in holds and lane["lane"] == "testing" else False
            health = live.get(key, BackupHealth([], False))
            if health is None:
                lane.backup_status = "Backup unread"
                lane.last_backup = False
                continue
            age = health.verified[0].received_at if health.verified else None
            needs_backup = not health.verified or health.testing_replica_missing or key in overdue
            lane.backup_status = "Backup overdue" if key in data and needs_backup else False
            lane.last_backup = human_age(age) if isinstance(age, datetime) else False

    def _compute_problems(self) -> None:
        snapshot = read_inventory(self.env)
        problems = {(row["product_id"], row["product"], row["lane"]): "\n".join(row["problems"]) for row in snapshot["lanes"]}
        for lane in self:
            lane.problems = problems.get((lane["product_id"].id or None, lane["product"], lane["lane"]), "")

    def _compute_last_move(self) -> None:
        model = records(self.env, MoveRequest)
        latest = cast(
            list[tuple[models.BaseModel, str, int]],
            model._read_group(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
                fields.Domain.AND(  # pyright: ignore[reportUnknownMemberType]
                    [
                        fields.Domain("product_id", "in", self["product_id"].ids),
                        fields.Domain("lane", "in", self.mapped("lane")),
                        fields.Domain("work", "=", Work.MOVE.value),
                        fields.Domain("stands", "not in", ["waiting", "working"]),
                        fields.Domain("attempt_ids", "!=", False),
                    ]
                ),
                groupby=["product_id", "lane"],
                aggregates=["id:max"],
            ),
        )
        moves = model.browse([number for _, _, number in latest])
        move_by_lane = {(move["product_id"].id, move.lane): move for move in moves}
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
