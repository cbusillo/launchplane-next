from odoo.sql_db import Cursor


# A release's queued refresh would replace what people entered on Testing, so it becomes a check.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request
           SET work = 'checking'
         WHERE work = 'refreshing' AND stands = 'waiting' AND lane = 'testing'
           AND build IS NOT NULL AND legacy_import IS NULL
        """
    )
