from odoo.sql_db import Cursor
from odoo.tools import SQL
from odoo.tools.sql import column_exists


def migrate(cr: Cursor, _version: str) -> None:
    columns = {
        "launchplane_request": ("override_reason", "release_changes", "answer", "error", "cancel_refused"),
        "launchplane_attempt": ("ended",),
        "launchplane_event": ("did", "error", "action", "outcome"),
    }
    for table, names in columns.items():
        for name in names:
            if column_exists(cr, table, name):
                cr.execute(  # pyright: ignore[reportUnknownMemberType]
                    SQL(
                        "ALTER TABLE %s RENAME COLUMN %s TO %s",
                        SQL.identifier(table),  # pyright: ignore[reportUnknownMemberType]
                        SQL.identifier(name),  # pyright: ignore[reportUnknownMemberType]
                        SQL.identifier(f"saved_{name}"),  # pyright: ignore[reportUnknownMemberType]
                    )
                )
