from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request request
           SET host_id = lane.host_id
          FROM launchplane_lane_registration lane
         WHERE request.lane = 'production'
           AND request.stands IN ('waiting', 'working')
           AND NOT EXISTS (
                 SELECT FROM launchplane_attempt attempt
                  WHERE attempt.request_id = request.id AND attempt.ended_at IS NULL
           )
           AND request.rollback_of_id IS NOT NULL
           AND request.rollback_to_id IS NOT NULL
           AND lane.product_id = request.product_id
           AND lane.name = request.lane
           AND lane.host_id IS NOT NULL
           AND request.host_id IS DISTINCT FROM lane.host_id
        """
    )
