from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "UPDATE launchplane_request r SET asked_by = u.login FROM res_users u "
        "WHERE u.id = r.asked_by_id AND NULLIF(r.asked_by, '') IS NULL"
    )
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        "UPDATE launchplane_request r SET cancel_asked_by = u.login FROM res_users u "
        "WHERE u.id = r.cancel_asked_by_id AND NULLIF(r.cancel_asked_by, '') IS NULL"
    )
