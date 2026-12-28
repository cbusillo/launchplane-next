from odoo.sql_db import Cursor


# A release's refresh would replace what people entered on Testing, so it becomes a check. One whose present attempt may
# already have sent its switch finishes as a refresh. A waiting one put its switch off.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request request
           SET work = 'checking'
         WHERE work = 'refreshing' AND stands IN ('waiting', 'working') AND lane = 'testing'
           AND build IS NOT NULL AND legacy_import IS NULL
           AND (
                 stands = 'waiting' OR NOT EXISTS (
                       SELECT FROM launchplane_event event
                        WHERE event.attempt_id = (SELECT max(id) FROM launchplane_attempt WHERE request_id = request.id)
                          AND event.saved_action->>'web_address' IS NOT NULL
                 )
           );

        UPDATE launchplane_request request
           SET saved_answer = jsonb_set(
                   request.saved_answer #- '{release_review,refresh}', '{release_review,check}', to_jsonb(pending.id)
               )
          FROM launchplane_request pending
         WHERE pending.work = 'checking' AND request.saved_answer #>> '{release_review,refresh}' = pending.id::text
        """
    )
