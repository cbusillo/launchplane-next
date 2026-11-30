import json
from typing import LiteralString

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from . import inventory


def inventory_rows(env: api.Environment, collection: str, columns: LiteralString, identity: LiteralString) -> SQL:
    try:
        rows = json.loads(inventory.read_running(env))[collection]
    except inventory.HostUnreadable as error:
        raise UserError(str(error)) from error
    return SQL(
        "(SELECT 1 + (hashtextextended(%s, 0) & 4503599627370495) AS id, r.* FROM jsonb_to_recordset(%s::jsonb) AS r(%s))",
        SQL(identity),
        json.dumps(rows),
        SQL(columns),
    )


class Lane(models.Model):
    _name = "launchplane.lane"
    _description = "Launchplane Lane"
    _auto = False
    _rec_name = "lane"

    product = fields.Char(readonly=True)
    lane = fields.Char(readonly=True)

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(self.env, "lanes", "product text, lane text", "ROW(product, lane)::text")


class Instance(models.Model):
    _name = "launchplane.instance"
    _description = "Launchplane Instance"
    _auto = False
    _rec_name = "container"

    container = fields.Char(readonly=True)
    build = fields.Char(readonly=True)
    state = fields.Char(readonly=True)

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(self.env, "instances", "container text, build text, state text", "container")


class DataSet(models.Model):
    _name = "launchplane.data.set"
    _description = "Launchplane Data Set"
    _auto = False
    _rec_name = "data_set"

    data_set = fields.Char(readonly=True)

    @property
    def _table_sql(self) -> SQL:
        return inventory_rows(self.env, "data_sets", "product text, lane text, data_set text", "ROW(product, lane, data_set)::text")
