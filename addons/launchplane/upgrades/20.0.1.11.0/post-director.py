from typing import cast

from odoo import api, fields
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    env = api.Environment(cr, SUPERUSER_ID, {})
    parameters = env["ir.config_parameter"]
    # noinspection PyUnnecessaryCast,PyUnresolvedReferences
    uid = cast(int, parameters.get_int("launchplane.production_admin"))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
    if not uid or uid in (SUPERUSER_ID, env.ref("base.user_admin").id):
        return
    admin = env["res.users"].browse(uid).exists()
    if admin and admin["active"] and env.ref("base.group_system") in admin["all_group_ids"]:
        admin.write({"group_ids": [fields.Command.link(env.ref("launchplane.group_director").ids[0])]})
