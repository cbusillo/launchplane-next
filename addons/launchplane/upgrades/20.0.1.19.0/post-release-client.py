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

        WITH pending AS (
            SELECT request.id, CASE WHEN asker.partner_id = product.client_id THEN asker.partner_id END AS client_id
              FROM launchplane_request request
              JOIN launchplane_product product ON product.id = request.product_id
              JOIN res_users asker ON asker.id = request.release_asked_by_id
             WHERE request.release_client_id IS NULL AND request.saved_release_changes IS NOT NULL
               AND request.lane = 'testing' AND request.work = 'moving'
               AND (
                   (request.stands IN ('waiting', 'working') AND request.saved_answer->'release_review' IS NULL)
                   OR (request.stands = 'done' AND EXISTS (
                       SELECT 1 FROM launchplane_request refresh
                        WHERE refresh.id::text = request.saved_answer->'release_review'->>'refresh'
                          AND refresh.product_id = request.product_id AND refresh.lane = 'testing'
                          AND refresh.work = 'refreshing' AND refresh.stands IN ('waiting', 'working')
                   ))
               )
        )
        UPDATE launchplane_request request
           SET release_client_id = pending.client_id,
               saved_answer = CASE WHEN pending.client_id IS NOT NULL THEN request.saved_answer ELSE
                   COALESCE(request.saved_answer, '{}'::jsonb) || jsonb_build_object(
                       'release_review', jsonb_build_object('waiting', %s::text, 'next_actor', 'Release requester')
                   ) END
          FROM pending WHERE request.id = pending.id;
        """,
        ["The original Client could not be confirmed. Ask again for a release to the current Client."],
    )
