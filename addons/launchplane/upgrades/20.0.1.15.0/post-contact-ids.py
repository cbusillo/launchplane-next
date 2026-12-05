from odoo import api
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import Cursor


def migrate(cr: Cursor, _version: str) -> None:
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False})
    contacts = env["res.partner"].search([("ref", "=like", "people:%")])
    system_id = env.ref("launchplane.external_system_people").ids[0]
    external_ids = env["external.id"]
    existing = external_ids.search(
        [
            ("system_id", "=", system_id),
            ("res_model", "=", "res.partner"),
            ("res_id", "in", contacts.ids),
            ("resource", "=", "default"),
        ]
    )
    linked = {row["res_id"]: row for row in existing}
    values: list[dict[str, int | str]] = []
    moved: list[int] = []
    for contact in contacts:
        people_id: str = contact["ref"].removeprefix("people:").strip()
        if not people_id:
            continue
        contact_id = contact.ids[0]
        moved.append(contact_id)
        row = linked.get(contact_id)
        if row and row["external_id"] == people_id and row["active"]:
            continue
        values.append({"system_id": system_id, "res_model": "res.partner", "res_id": contact_id, "external_id": people_id})
    external_ids.create(values)
    contacts.browse(moved).write({"ref": False})
