from typing import Any

from odoo import fields, models
from odoo.tools import SQL


class GivenAway(models.Model):
    _inherit = "account.invoice.report"

    launchplane_given_away = fields.Monetary(
        string="Given away", readonly=True, currency_field="company_currency_id", aggregator="sum_currency"
    )

    # What discounts took off a customer's invoices. A credit note takes it back.
    def _select_list(self, table: Any) -> list[Any]:  # noqa: ANN401 Odoo's own query
        odoo: Any = super()
        listed: list[Any] = odoo._select_list(table)
        given = SQL(
            """
            CASE %s WHEN 'out_invoice' THEN 1 WHEN 'out_refund' THEN -1 ELSE 0 END
            * %s * %s * COALESCE(%s, 0) / 100 / %s AS launchplane_given_away
            """,
            table.move_id.move_type,
            table.price_unit,
            table.quantity,
            table.discount,
            table.move_id.invoice_currency_rate,
        )
        return [*listed, given]
