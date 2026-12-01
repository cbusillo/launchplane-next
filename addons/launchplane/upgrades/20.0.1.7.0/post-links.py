from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "INSERT INTO launchplane_lane_registration(product_id, name) "
        "SELECT DISTINCT product_id, lane FROM launchplane_request WHERE product_id IS NOT NULL "
        "ON CONFLICT (product_id, name) DO NOTHING"
    )
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "UPDATE launchplane_request r SET lane_id = l.id FROM launchplane_lane_registration l "
        "WHERE r.product_id = l.product_id AND r.lane = l.name AND r.lane_id IS NULL"
    )
