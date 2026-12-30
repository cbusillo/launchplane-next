from odoo.sql_db import Cursor


# Releases that failed before there was a message about it are old news.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute("UPDATE launchplane_request SET failure_notified = TRUE WHERE stands = 'failed'")  # pyright: ignore[reportUnknownMemberType]
