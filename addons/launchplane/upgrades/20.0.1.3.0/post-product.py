from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "UPDATE launchplane_request r SET product_id = p.id FROM launchplane_product p "
        "WHERE r.product_id IS NULL AND r.product = p.name AND GREATEST(p.create_date, p.write_date) < r.create_date"
    )
