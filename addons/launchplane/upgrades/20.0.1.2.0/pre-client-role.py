from odoo import api, fields
from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    env = api.Environment(cr, api.SUPERUSER_ID, {"active_test": False})
    client = env.ref("launchplane.group_client", raise_if_not_found=False)
    if not client:
        return
    portal = env.ref("base.group_portal")
    users = env["res.users"].search([("all_group_ids", "in", client.ids), ("group_ids", "in", portal.ids)])
    users.write({"group_ids": [fields.Command.unlink(portal.ids[0])]})
