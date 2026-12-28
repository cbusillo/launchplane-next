from odoo.sql_db import Cursor


# An accepted release waiting through the update keeps its binding.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute("ALTER TABLE launchplane_request RENAME COLUMN accepted_testing_data_set TO accepted_testing_settings")  # pyright: ignore[reportUnknownMemberType]
