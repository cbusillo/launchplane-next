from odoo.sql_db import Cursor
from odoo.tools import SQL


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(SQL("SELECT to_regclass('launchplane_product')"))  # pyright: ignore[reportUnknownMemberType]
    if cr.fetchone() != (None,):
        cr.execute(  # pyright: ignore[reportUnknownMemberType]
            SQL(
                "UPDATE helpdesk_ticket_team t SET portal_partner_id = p.client_id FROM launchplane_product p WHERE t.id = p.team_id"
            )
        )
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        SQL("SELECT 1 FROM information_schema.columns WHERE table_name = 'helpdesk_ticket' AND column_name = 'filing_key'")
    )
    if cr.fetchone():
        cr.execute(SQL("UPDATE helpdesk_ticket SET portal_filing_key = filing_key WHERE filing_key IS NOT NULL"))  # pyright: ignore[reportUnknownMemberType]
