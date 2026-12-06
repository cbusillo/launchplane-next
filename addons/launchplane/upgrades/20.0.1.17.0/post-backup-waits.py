from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request
           SET release_backup_refusal = CASE WHEN saved_error = 'The host backup is overdue.' THEN 'overdue' ELSE 'unread' END,
               release_backup_reopened = FALSE,
               waiting_for = 'Infrastructure operator',
               retry_at = NULL
         WHERE stands = 'working' AND waiting_for = 'Client can retry this release'
        """
    )
