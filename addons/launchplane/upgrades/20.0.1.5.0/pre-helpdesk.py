from odoo import api
from odoo.sql_db import Cursor
from odoo.tools import SQL


def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(SQL("SELECT to_regclass('launchplane_product')"))  # pyright: ignore[reportUnknownMemberType]
    if cr.fetchone() == (None,):
        return
    env = api.Environment(cr, api.SUPERUSER_ID, {"active_test": False})
    cr.execute(SQL("ALTER TABLE launchplane_product ADD COLUMN IF NOT EXISTS team_id integer"))  # pyright: ignore[reportUnknownMemberType]
    cr.execute(SQL("SELECT id, name, responsible_id FROM launchplane_product WHERE team_id IS NULL"))  # pyright: ignore[reportUnknownMemberType]
    for product, name, owner in cr.fetchall():
        team = env["helpdesk.ticket.team"].create({"name": name, "user_id": owner})
        cr.execute(SQL("UPDATE launchplane_product SET team_id = %s WHERE id = %s", team.id, product))  # pyright: ignore[reportUnknownMemberType]
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        SQL("UPDATE launchplane_product p SET name = t.name->>'en_US' FROM helpdesk_ticket_team t WHERE p.team_id = t.id "
            "AND p.name IS DISTINCT FROM t.name->>'en_US'")
    )
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        SQL("SELECT 1 FROM information_schema.columns WHERE table_name = 'project_task' AND column_name = 'launchplane_product_id'")
    )
    if not cr.fetchone():
        return
    cr.execute(SQL("SELECT id FROM project_task WHERE launchplane_product_id IS NOT NULL"))  # pyright: ignore[reportUnknownMemberType]
    tasks = env["project.task"]
    reports = tasks.browse([row[0] for row in cr.fetchall()])
    tasks.search([("parent_id", "in", reports.ids), ("id", "not in", reports.ids)]).write({"parent_id": False})
    reports.unlink()
    env["ir.model.data"].search(
        [("module", "=", "launchplane"), ("name", "in", ["report_project", "report_project_mail_alias"])]
    ).unlink()
