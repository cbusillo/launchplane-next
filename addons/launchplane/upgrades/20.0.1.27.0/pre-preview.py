from odoo.sql_db import Cursor
from odoo.tools.sql import column_exists


def migrate(cr: Cursor, _version: str) -> None:
    if column_exists(cr, "launchplane_merge_receipt", "merge_attempt"):
        cr.execute(  # pyright: ignore[reportUnknownMemberType]
            """
            UPDATE launchplane_merge_receipt SET finished = TRUE
             WHERE preview_build IS NOT NULL AND merge_attempt IS NULL AND finished IS NOT TRUE
            """
        )
