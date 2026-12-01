import json
from typing import Any, LiteralString, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from launchplane.judge import Work

from . import inventory
from .people import visible_products
from .requests import MoveRequest, records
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
