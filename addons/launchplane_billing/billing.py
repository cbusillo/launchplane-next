from typing import Any, cast

from odoo import api, fields, http, models
from odoo.addons.launchplane.client import client_address, is_client
from odoo.addons.launchplane.people import is_director_client, production_id
from odoo.addons.mail.controllers.attachment import AttachmentController  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.exceptions import UserError
from odoo.tools import config, email_normalize, format_amount  # pyright: ignore[reportUnknownVariableType]

WEEKS = "launchplane_billing.uom_weeks"
PRICED = ("discount", "price_unit", "price_total", "product_uom_id", "product_uom_qty")
BILLING_PAPERS = ("sale.order", "account.move")
BILLING_ROLES = "sales_team.group_sale_salesman,account.group_account_invoice"
SENT = [("is_internal", "=", False), ("subtype_id", "!=", False), ("subtype_id.internal", "=", False)]


def is_billing_paper(record: models.BaseModel) -> bool:
    return record._name in BILLING_PAPERS  # pyright: ignore[reportPrivateUsage]


def is_billing_file(attachment: models.BaseModel) -> bool:
    file = attachment.sudo()
    messages = file["helpdesk_scope_message_id"] | file["helpdesk_scope_message_ids"]
    return not {file["res_model"], *messages.mapped("model")}.isdisjoint(BILLING_PAPERS)


# The Director can open every paper, so a first real email can go to the Director's own contact.
def reader_address(contact: models.BaseModel) -> str:
    address = cast(object, email_normalize(contact["email"]))
    return client_address(contact) or (address if is_director_client(contact) and isinstance(address, str) else "")


def the_director(env: api.Environment) -> models.BaseModel:
    return env["res.users"].sudo().search([("id", "=", production_id(env, "admin"))])


def require_a_reader(papers: models.BaseModel) -> None:
    for contact in papers["partner_id"]:
        if not reader_address(contact):
            name = contact["display_name"]
            raise UserError(
                f"Nobody could open this: {name} can't sign in here. Address it to a site's Client, not to their company."
            )


class PortalPaper(models.AbstractModel):
    _inherit = "portal.mixin"

    # Odoo puts this key in every link to a paper, and whoever held the link could read and sign. Here a person signs in.
    def _portal_ensure_token(self) -> str:
        if is_billing_paper(self):
            return ""
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(str, super()._portal_ensure_token())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    # Odoo counts a Client as internal and would open its own form, which a Client can't use.
    # noinspection PyMethodOverriding
    def _get_access_action(self, access_uid: int | None = None, **options: Any) -> dict[str, Any]:  # noqa: ANN401 Odoo's own options
        if is_billing_paper(self) and is_client(self.env(user=access_uid or self.env.uid, su=False)):
            options["force_website"] = True
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(dict[str, Any], super()._get_access_action(access_uid, **options))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


# A Client signs these words, so a discount names the full price and what is left to pay.
def price_words(priced: models.BaseModel, each: str, billed: str = "") -> str:
    lines: Any = priced
    currency: Any = lines["currency_id"]
    due: float = sum(lines.mapped("price_total"))
    counts: set[float] = set(lines.mapped("product_uom_qty")) if billed else {1}
    if len(counts) > 1:
        return f"{format_amount(lines.env, due, currency)} in all{billed}"
    count = counts.pop()
    left = format_amount(lines.env, due / count, currency)
    if not any(lines.mapped("discount")):
        return f"{left}{each}{billed}"
    full: float = sum(
        line["tax_ids"].compute_all(line["price_unit"], currency, line["product_uom_qty"])["total_included"] for line in lines
    )
    whole = format_amount(lines.env, full / count, currency)
    if currency.is_zero(due):
        return f"{whole}{each}, free of charge"
    shares = set(lines.mapped("discount"))
    off = f"{shares.pop():g}% off" if len(shares) == 1 else "less discounts"
    return f"{whole}{each}, {off}: {left}{billed}"


# Odoo shows these to everyone it counts as internal, and a Client is one of them.
class Agreement(models.Model):
    _inherit = "sale.order"

    margin = fields.Monetary(groups=BILLING_ROLES)
    margin_percent = fields.Float(groups=BILLING_ROLES)
    launchplane_price = fields.Char(compute="_compute_launchplane_price")

    # The total of an agreement for weekly work is one week, which reads as the whole price.
    @api.depends("currency_id", *(f"order_line.{name}" for name in PRICED))  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_launchplane_price(self) -> None:
        for order in self:
            lines = order["order_line"].filtered_domain([("product_uom_qty", "!=", 0)])
            weekly = lines.filtered_domain([("product_uom_id", "=", self.env.ref(WEEKS).ids[0])])
            once = lines - weekly
            prices = [price_words(once, " once" if weekly else "")] if once or not weekly else []
            if weekly:
                prices.append(price_words(weekly, " a week", ", billed once a month"))
            order["launchplane_price"] = ", and ".join(prices)

    def _find_mail_template(self) -> models.BaseModel:
        if self["state"] == "sale":
            return cast(models.BaseModel, super()._find_mail_template())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        return self.env.ref("launchplane_billing.agreement_email_text")

    # Odoo writes today's prices into every PDF as a hidden file. A signed one stays as it was signed.
    def _get_edi_builders(self) -> list[models.BaseModel]:
        odoo: Any = super()
        return [] if self.filtered("signature") else odoo._get_edi_builders()

    # Odoo's own text shows a logo that only opens after a sign-in.
    def _get_confirmation_template(self) -> models.BaseModel:
        return self.env.ref("launchplane_billing.signed_email_text")

    def action_quotation_send(self) -> dict[str, Any]:
        require_a_reader(self)
        window = cast(dict[str, Any], super().action_quotation_send())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        # Whoever replied follows the paper, and Odoo leaves followers it counts as internal out of this window. A Client is one.
        window["context"]["default_partner_ids"] = self["partner_id"].ids
        return window


class Invoice(models.Model):
    _inherit = "account.move"

    def action_send_and_print(self) -> dict[str, Any]:
        require_a_reader(self)
        return cast(dict[str, Any], super().action_send_and_print())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


class AgreementLine(models.Model):
    _inherit = "sale.order.line"

    margin = fields.Float(groups=BILLING_ROLES)
    margin_percent = fields.Float(groups=BILLING_ROLES)
    purchase_price = fields.Float(groups=BILLING_ROLES)


class PaperFile(models.Model):
    _inherit = "ir.attachment"

    # A Client opens what was sent in a message on their paper. Odoo may keep that file on the paper, the message or neither.
    def _access_domain(self, operation: str) -> fields.Domain:
        allowed = super()._access_domain(operation)
        if operation != "read" or self.env.su or not is_client(self.env):
            return allowed
        agreements, invoices = (self.env[name].search([]).ids for name in BILLING_PAPERS)
        own = [
            "|",
            "&",
            ("model", "=", "sale.order"),
            ("res_id", "in", agreements),
            "&",
            ("model", "=", "account.move"),
            ("res_id", "in", invoices),
        ]
        files = ("attachment_ids", "in", self.ids) if self else ("attachment_ids", "!=", False)
        sent = self.env["mail.message"].sudo().search([*own, *SENT, files])
        return allowed | fields.Domain("id", "in", sent["attachment_ids"].ids)


class PaperBinary(models.AbstractModel):
    _inherit = "ir.binary"

    # Odoo also takes keys to single files. For these the reader must be allowed the file itself.
    def _find_record(self, *args: Any, **options: Any) -> models.BaseModel:  # noqa: ANN401 Odoo's own options
        # noinspection PyProtectedMember,PyUnnecessaryCast,PyUnresolvedReferences
        record = cast(models.BaseModel, super()._find_record(*args, **options))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if isinstance(record, PaperFile) and is_billing_file(record):
            record = record.sudo(False)
            record.check_access("read")
        return record


class PaperPdf(models.Model):
    _inherit = "ir.actions.report"

    # The PDF maker runs beside the web part. At the public address the sign-in door would refuse it the styles.
    def _get_report_url(self, layout: models.BaseModel | None = None) -> str:
        return f"http://127.0.0.1:{config['gevent_port' if config['workers'] == 1 else 'http_port']}"

    # A single web worker waits for the PDF, so the live chat's own process hands over the styles.
    def get_pdf_engine_state(self, engine_name: str) -> str:
        state = cast(str, super().get_pdf_engine_state(engine_name))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        return "ok" if state == "workers" else state


class SendSeveral(models.TransientModel):
    _inherit = "account.move.send.batch.wizard"

    # The scheduled job Odoo hands these to has no web part beside it, so its PDFs would lose their styles.
    def action_send_and_print(self, **options: Any) -> object:  # noqa: ANN401 Odoo's own options
        wizard: Any = self
        odoo: Any = super(SendSeveral, wizard.with_context(billing_sends="paper"))
        return odoo.action_send_and_print(**options | {"force_synchronous": True})


class FirstBooks(models.AbstractModel):
    _inherit = "account.chart.template"

    # Every country's starting books put a tax of their choice on each new product. Only a person decides on one.
    def _load(self, template_code: str, company: models.BaseModel, *args: Any, **options: Any) -> object:  # noqa: ANN401 Odoo's own options
        first = not company["chart_template"]
        # noinspection PyProtectedMember,PyUnresolvedReferences
        loaded = super()._load(template_code, company, *args, **options)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
        if first:
            company.write({"account_sale_tax_id": False, "account_purchase_tax_id": False})
        return loaded  # pyright: ignore[reportUnknownVariableType]


class FilePreview(AttachmentController):  # pyright: ignore[reportUntypedBaseClass]
    # Odoo's page offers a preview picture for every PDF, and fails for someone who may read the file but not change it.
    @http.route()
    def mail_attachement_update_thumbnail(
        self, attachment_id: int, thumbnail: str | None = None, access_token: str | None = None
    ) -> None:
        env = cast(api.Environment, self.env)  # pyright: ignore[reportUnknownMemberType]
        file = env["ir.attachment"].browse([int(attachment_id)]).exists()
        if file and not access_token and file.has_access("read") and not file.has_access("write"):
            return
        super().mail_attachement_update_thumbnail(attachment_id, thumbnail, access_token)  # pyright: ignore[reportUnknownMemberType]
