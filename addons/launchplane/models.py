import json
from typing import Any, LiteralString, cast

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from launchplane.instance import web_address_of
from launchplane.judge import Work

from . import inventory
from .people import visible_products
from .requests import MoveRequest, records


def read_inventory(env: api.Environment) -> dict[str, Any]:
    try:
        return json.loads(inventory.read_running(env))
    except inventory.HostUnreadable as error:
        raise UserError(str(error)) from error


def inventory_rows(env: api.Environment, collection: str, columns: LiteralString, identity: LiteralString) -> SQL:
    snapshot = read_inventory(env)
    rows = snapshot[collection]
    if collection == "lanes":
        builds = {(row["product"], row["lane"], row["container"]): row["build"] for row in snapshot["instances"]}
        routes = {row["web_address"]: row["sends_to_container"] for row in snapshot["web_addresses"]}
        for row in rows:
            address = web_address_of(row["product"], row["lane"])
            row["serving_build"] = builds.get((row["product"], row["lane"], routes.get(address)))
    return SQL(
        "(SELECT 1 + (hashtextextended(%s, 0) & 4503599627370495) AS id, r.* FROM jsonb_to_recordset(%s::jsonb) AS r(%s))",
        SQL(identity),
        json.dumps(rows),
        SQL(columns),
    )


class Observation(models.AbstractModel):
    _name = "launchplane.observation"
    _description = "Host observation"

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
        return domain & fields.Domain("product", "in", sorted(products)) if products else fields.Domain.FALSE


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
        problems = {(row["product"], row["lane"]): "\n".join(row["problems"]) for row in snapshot["lanes"]}
        for lane in self:
            lane.problems = problems.get((lane["product"], lane["lane"]), "")

    def _compute_last_move(self) -> None:
        model = records(self.env, MoveRequest)
        latest = cast(
            list[tuple[str, str, int]],
            model._read_group(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
                fields.Domain.AND(  # pyright: ignore[reportUnknownMemberType]
                    [
                        fields.Domain("product", "in", self.mapped("product")),
                        fields.Domain("lane", "in", self.mapped("lane")),
                        fields.Domain("work", "=", Work.MOVE.value),
                        fields.Domain("stands", "not in", ["waiting", "working"]),
                        fields.Domain("attempt_ids", "!=", False),
                    ]
                ),
                groupby=["product", "lane"],
                aggregates=["id:max"],
            ),
        )
        moves = model.browse([number for _, _, number in latest])
        move_by_lane = {(move.product, move.lane): move for move in moves}
        for lane in self:
            move = move_by_lane.get((lane["product"], lane["lane"]))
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
