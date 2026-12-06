from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request AS request
           SET release_switch_sent = TRUE
         WHERE request.release_review_id IS NOT NULL
           AND request.release_write_position IS NOT NULL
           AND EXISTS (
               SELECT 1
                 FROM launchplane_attempt AS attempt
                 JOIN launchplane_event AS event ON event.attempt_id = attempt.id
                WHERE attempt.request_id = request.id AND event.saved_did LIKE 'switch %'
                  AND COALESCE(event.saved_outcome->>'made', 'true') = 'true'
           )
        """
    )
