from odoo import api
from odoo.sql_db import Cursor


# As a dependency, Odoo would load Sales before the fields Launchplane's own file rules name, and stop there.
def migrate(cr: Cursor, _version: str) -> None:
    env = api.Environment(cr, api.SUPERUSER_ID, {})
    env["ir.module.module"].search([("name", "=", "launchplane_billing"), ("state", "=", "uninstalled")]).button_install()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
