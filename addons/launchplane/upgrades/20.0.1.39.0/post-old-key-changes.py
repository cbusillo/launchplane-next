from odoo.sql_db import Cursor


# A failed change of keys had no notice before this version. One that is long over must not send it now.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "UPDATE launchplane_request SET failure_notified = true WHERE settings_source_id IS NOT NULL AND stands = 'failed'"
    )
