from odoo.sql_db import Cursor


# Which updates had been opened no longer matters, and Odoo leaves the table of a removed field behind.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute("DROP TABLE IF EXISTS launchplane_read_update")  # pyright: ignore[reportUnknownMemberType]
