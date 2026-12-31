from odoo.sql_db import Cursor


# Odoo removes a system its module no longer has, but not while a contact still has an ID in it.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        DELETE FROM external_id entry USING ir_model_data known
         WHERE known.module = 'launchplane' AND known.name = 'external_system_people' AND known.model = 'external.system'
           AND entry.system_id = known.res_id
        """
    )
