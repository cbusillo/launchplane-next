from odoo import api, fields
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    env = api.Environment(cr, SUPERUSER_ID, {})
    seats = env.ref("launchplane.group_agent")["user_ids"]
    products = env["launchplane.product"].with_context({"active_test": False}).search([])  # pyright: ignore[reportUnknownMemberType]
    seats.write({"launchplane_seat_product_ids": [fields.Command.set(products.ids)]})
