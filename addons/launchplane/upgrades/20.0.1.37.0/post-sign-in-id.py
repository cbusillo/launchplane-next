from odoo.sql_db import Cursor


# Testing names its sign-in by external ID, and the live site's sign-in was made without one.
def migrate(cr: Cursor, _version: str) -> None:
    cr.execute(  # pyright: ignore[reportUnknownMemberType]
        """
        INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
        SELECT 'launchplane', 'sign_in_provider', 'auth.oauth.provider', provider.id, true
          FROM auth_oauth_provider provider
          JOIN ir_config_parameter setting ON setting.key = 'launchplane.production_provider' AND setting.value = provider.id::text
        ON CONFLICT DO NOTHING
        """
    )
