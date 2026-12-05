from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        UPDATE launchplane_request request SET release_client_id = review.client_id
          FROM launchplane_release_review review WHERE request.release_review_id = review.id;

        WITH recipients AS (
            SELECT DISTINCT ON (message.res_id) message.res_id, review.client_id
              FROM launchplane_release_review review JOIN mail_message message ON message.id = review.notice_id
             WHERE message.model = 'launchplane.request'
             ORDER BY message.res_id, review.id
        )
        UPDATE launchplane_request request SET release_client_id = recipient.client_id
          FROM recipients recipient WHERE request.id = recipient.res_id AND request.release_client_id IS NULL;

        UPDATE launchplane_request request SET release_client_id = review.client_id
          FROM launchplane_release_review review
         WHERE request.release_client_id IS NULL AND request.product_id = review.product_id
           AND request.saved_answer->'release_review'->>'review' = review.id::text;

        UPDATE launchplane_request request SET release_client_id = product.client_id
          FROM launchplane_product product
         WHERE request.release_client_id IS NULL AND request.product_id = product.id
           AND request.lane = 'testing' AND request.work = 'moving'
           AND request.stands IN ('waiting', 'working')
           AND request.release_asked_by_id IS NOT NULL AND request.saved_release_changes IS NOT NULL;
        """
    )
