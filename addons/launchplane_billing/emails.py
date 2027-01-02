import logging
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from smtplib import SMTPRecipientsRefused, SMTPResponseException
from threading import Event
from typing import Any, Final, cast

from odoo import api, fields, models
from odoo.addons.launchplane.client import is_client
from odoo.addons.launchplane.client_email import OTHER_SENDERS, hand_to_resend, is_private_check, own_addresses, read_mail_key
from odoo.addons.launchplane.keys import OWN_KEYS
from odoo.exceptions import UserError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.instance import is_test_copy

from .billing import BILLING_PAPERS, BILLING_ROLES, SENT, is_billing_paper, reader_address, require_a_reader

BILLING_KEY: Final = "billing-mail"
OWN_KEYS[BILLING_KEY] = (
    Path("/run/secrets/launchplane-mail/billing-key"),
    "Resend, billing emails",
    "Sends the agreements and invoices you send by hand",
)
EMAIL: Final = "launchplane.billing.email"
MAILBOX: Final = "billing"
PAPER_FIELDS: Final = {"sale.order": "order_id", "account.move": "invoice_id"}
MOST_TRIES: Final = 3
NO_ANSWER: Final = "Resend didn't answer, so this may not have gone out. Try again can't send it twice."
TOO_LATE: Final = "Launchplane can't tell if this went out, and it's too late to check. Ask the Client before you press Send again."
BETWEEN_TRIES: Final = timedelta(minutes=1)
# Resend knows a repeated email by its key for 24 hours.
KNOWN_FOR: Final = timedelta(hours=23)
_logger = logging.getLogger(__name__)


def right_now() -> datetime:
    return fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]


class BillingEmail(models.Model):
    _name = EMAIL
    _description = "Billing paper sent by hand"
    _order = "id desc"
    _rec_name = "subject"

    message_id = fields.Many2one("mail.message", required=True, readonly=True, ondelete="cascade")
    order_id = fields.Many2one("sale.order", readonly=True, ondelete="cascade", index=True)
    invoice_id = fields.Many2one("account.move", readonly=True, ondelete="cascade", index=True)
    address = fields.Char("To", required=True, readonly=True)
    sender = fields.Char("From", readonly=True)
    subject = fields.Char(required=True, readonly=True)
    body = fields.Html("Email", readonly=True, sanitize=False)
    file_ids = fields.Many2many(related="message_id.attachment_ids", string="Files")
    is_paper = fields.Boolean(readonly=True)
    was_draft = fields.Boolean(readonly=True)
    stands = fields.Selection(
        [
            ("waiting", "Sending"),
            ("sending", "Sending"),
            ("sent", "Sent"),
            ("refused", "Not sent"),
            ("unsure", "Not certain"),
            ("copy", "Test copy"),
        ],  # pyright: ignore[reportArgumentType]
        required=True,
        readonly=True,
    )
    problem = fields.Char(readonly=True)
    round = fields.Integer(readonly=True)
    tries = fields.Integer(readonly=True)
    started_at = fields.Datetime(readonly=True)
    next_try_at = fields.Datetime(readonly=True)
    sent_at = fields.Datetime(readonly=True)

    _once_per_press = models.Constraint("unique (message_id)")

    def _paper(self) -> models.BaseModel:
        return self["order_id"] or self["invoice_id"]

    def _end(self, stands: str, problem: str = "") -> None:
        self.write({"stands": stands, "problem": problem})
        order = self["order_id"]
        if stands == "refused" and self["was_draft"] and order["state"] == "sent":
            order["state"] = "draft"
        if stands != "sent":
            title = "Not sent" if stands == "refused" else "Not certain"
            told = {"type": "danger", "title": f"{title}: {self['subject']}", "message": problem, "sticky": True}
            self["create_uid"]._bus_send("simple_notification", told)

    @api.private
    def stop(self, problem: str, may_be_out: bool) -> None:
        if may_be_out:
            self._end("unsure", f"An earlier try may have gone out. {problem}")
        else:
            self["started_at"] = False
            self._end("refused", problem)

    def action_try_again(self) -> None:
        self.ensure_one()
        self._paper().sudo(False).check_access("write")
        row = self.sudo()
        if row["stands"] not in ("refused", "unsure"):
            raise UserError("This email is not waiting for another try.")
        if not row.is_known():
            raise UserError(TOO_LATE)
        if row["was_draft"] and row["order_id"]["state"] == "draft":
            row["order_id"]["state"] = "sent"
        row.write(
            {
                "stands": "copy" if is_test_copy() else "waiting",
                "problem": False,
                "tries": 0,
                "next_try_at": False,
                "round": row["round"] + (0 if row["started_at"] else 1),
            }
        )

    # Resend drops a second email with the same name. It's worked out, so no copy of this data holds a key.
    @api.private
    def resend_name(self) -> str:
        parameters: Any = self.env["ir.config_parameter"].sudo()
        # After going back to a backup, the same number can belong to another email.
        written = f"{self['create_date']:%Y-%m-%d %H:%M:%S}"
        press = f"{parameters.get_str('database.uuid')}-{self.ids[0]}-{written}-{self['round']}"
        return sha256(press.encode()).hexdigest()[:32]

    @api.private
    def is_known(self) -> bool:
        return not self["started_at"] or right_now() - self["started_at"] < KNOWN_FOR


def paper_field(paper: models.BaseModel) -> str:
    return PAPER_FIELDS[paper._name]  # pyright: ignore[reportPrivateUsage]


def context_of(records: models.BaseModel) -> dict[str, Any]:
    return dict(cast(Any, records.env).context)


class PaperWithEmails(models.AbstractModel):
    _inherit = "mail.thread"

    # Odoo's own mail stays off. What a Client writes on a paper reaches the Director's inbox, and nobody is emailed.
    def _notify_get_recipients(self, message: models.BaseModel, **options: Any) -> list[dict[str, Any]]:  # noqa: ANN401 Odoo's own options
        odoo: Any = super()
        recipients: list[dict[str, Any]] = odoo._notify_get_recipients(message, **options)
        if not is_billing_paper(self):
            return recipients
        staff = [each for each in recipients if each["uid"] and not is_client(self.env(user=each["uid"], su=False))]
        return [each | {"notif": "inbox"} for each in staff]

    def _notify_thread(self, message: models.BaseModel, **options: Any) -> list[dict[str, Any]]:  # noqa: ANN401 Odoo's own options
        odoo: Any = super()
        told: list[dict[str, Any]] = odoo._notify_thread(message, **options)
        user: Any = self.env.user
        by_hand = context_of(self).get("billing_sends") and user.has_groups(BILLING_ROLES)
        # Odoo also writes notes of its own on the paper during a Send.
        to_client = message["message_type"] == "comment" and message.filtered_domain(SENT)  # pyright: ignore[reportArgumentType]
        if is_billing_paper(self) and by_hand and to_client:
            self._email_to_client(message)
        return told

    def _email_to_client(self, message: models.BaseModel) -> None:
        contact = self["partner_id"]
        address = reader_address(contact)
        if not address:
            raise UserError(f"This can't be sent: {contact['display_name']} can't sign in here.")
        if (message["partner_ids"] or contact) != contact or message["outgoing_email_to"]:
            raise UserError(f"This can only go to {contact['display_name']}. Take everyone else out of To, then send it again.")
        self._keep_email(message, address)

    def _keep_email(self, message: models.BaseModel, address: str) -> None:
        name = self["display_name"]
        shown = {"message": message["body"], "link": f"{self.get_base_url()}{self['access_url']}", "name": self["name"]}
        pages: Any = self.env["ir.qweb"]
        is_paper = context_of(self).get("billing_sends") == "paper"
        self.env[EMAIL].sudo().create(
            [
                {
                    "message_id": message.ids[0],
                    paper_field(self): self.ids[0],
                    "address": address,
                    "sender": own_addresses(self.env, MAILBOX)[0],
                    "subject": message["subject"] or f"{self.env.company['name']}: {name}",
                    "body": pages._render("launchplane_billing.paper_email", shown),
                    "is_paper": is_paper,
                    "was_draft": self.ids[0] in context_of(self).get("billing_drafts", ()),
                    "stands": "copy" if is_test_copy() else "waiting",
                }
            ]
        )
        # A copy sends nothing, so this press is as far as the invoice gets there.
        if is_test_copy() and is_paper and paper_field(self) == "invoice_id":
            paper: Any = self
            paper.stop_reminding()


class EmailedPaper(models.AbstractModel):
    _name = "launchplane.billing.emailed"
    _description = "Paper that shows what happened to its email"

    launchplane_email_id = fields.Many2one(EMAIL, compute="_compute_launchplane_email", groups=BILLING_ROLES)
    launchplane_email_stands = fields.Char(compute="_compute_launchplane_email", groups=BILLING_ROLES)
    launchplane_email_address = fields.Char(compute="_compute_launchplane_email", groups=BILLING_ROLES)
    launchplane_email_problem = fields.Char(compute="_compute_launchplane_email", groups=BILLING_ROLES)
    launchplane_email_sent_at = fields.Datetime(compute="_compute_launchplane_email", groups=BILLING_ROLES)

    def _compute_launchplane_email(self) -> None:
        for paper in self:
            email = self.env[EMAIL].search([(paper_field(self), "in", paper.ids)], limit=1)
            paper["launchplane_email_id"] = email
            for name in ("stands", "address", "problem", "sent_at"):
                paper[f"launchplane_email_{name}"] = email[name]

    def action_try_email_again(self) -> None:
        self["launchplane_email_id"].action_try_again()


class AgreementEmails(models.Model):
    _name = "sale.order"
    _inherit = ["sale.order", "launchplane.billing.emailed"]  # noqa: RUF012 Odoo reads it once

    # Only this goes out without a press of Send. What's wrong with an address shows on the paper, and the signature stands.
    def _send_order_confirmation_mail(self) -> None:
        for order in self:
            known = order["message_ids"]
            odoo: Any = super(AgreementEmails, order)
            odoo._send_order_confirmation_mail()
            note = (order["message_ids"] - known).filtered("attachment_ids")[:1]
            if order["signature"] and note:
                contact = order["partner_id"]
                # Odoo signs as its own user, which nobody reads. The person who bills must hear of a problem.
                biller = order["user_id"].ids or [SUPERUSER_ID]
                paper: Any = order.with_user(biller[0]).sudo()
                paper._keep_email(note, reader_address(contact) or contact["display_name"])


class InvoiceEmails(models.Model):
    _name = "account.move"
    _inherit = ["account.move", "launchplane.billing.emailed"]  # noqa: RUF012 Odoo reads it once

    def action_send_statement(self) -> dict[str, Any]:
        require_a_reader(self)
        on_this_invoice: list[Any] = [("res_model", "=", "account.move"), ("res_id", "in", self.ids), ("res_field", "=", False)]
        statement = [*on_this_invoice, ("name", "ilike", "statement"), ("mimetype", "=", "application/pdf")]
        written = {
            "default_model": "account.move",
            "default_res_ids": self.ids,
            "default_composition_mode": "comment",
            "default_partner_ids": self["partner_id"].ids,
            "default_attachment_ids": self.env["ir.attachment"].search(statement, order="id desc", limit=1).ids,
            "default_body": "Your statement is attached.",
            "default_subject": f"Statement from {self.env.company['name']}",
            "billing_sends": "statement",
        }
        return {
            "name": "Send statement",
            "type": "ir.actions.act_window",
            "res_model": "mail.compose.message",
            "views": [(False, "form")],
            "target": "new",
            "context": written,
        }


class Composer(models.TransientModel):
    _inherit = "mail.compose.message"

    def action_send_mail(self) -> object:
        composer: Any = self
        if self["model"] in BILLING_PAPERS:
            papers = self.env[self["model"]].browse(composer._evaluate_res_ids())
            sends = "paper" if context_of(self).get("mark_so_as_sent") else context_of(self).get("billing_sends")
            if sends == "statement" and not self["attachment_ids"]:
                raise UserError("Attach the statement first, then press Send.")
            drafts = [paper.id for paper in papers if paper["state"] == "draft"]
            composer = composer.with_context(billing_sends=sends, billing_drafts=drafts)
        odoo: Any = super(Composer, composer)
        return odoo.action_send_mail()

    def action_schedule_message(self) -> object:
        if self["model"] in BILLING_PAPERS:
            raise UserError("A billing paper goes out when you press Send. It can't be planned for later.")
        odoo: Any = super()
        return odoo.action_schedule_message()


class SendOne(models.TransientModel):
    _inherit = "account.move.send.wizard"

    def action_send_and_print(self, **options: Any) -> object:  # noqa: ANN401 Odoo's own options
        wizard: Any = self
        odoo: Any = super(SendOne, wizard.with_context(billing_sends="paper"))
        return odoo.action_send_and_print(**options)


class SendInvoices(models.AbstractModel):
    _inherit = "account.move.send"

    # Odoo says SENT as soon as it has made the PDF. Here only an email that Resend took says so.
    def _link_invoice_documents(self, invoices_data: dict[Any, Any]) -> None:
        said = {invoice: invoice["is_move_sent"] for invoice in invoices_data}
        odoo: Any = super()
        odoo._link_invoice_documents(invoices_data)
        for invoice, sent in said.items():
            invoice["is_move_sent"] = sent


def refusal(error: BaseException | None) -> str:
    while error:
        if isinstance(error, SMTPRecipientsRefused):
            return "Resend refused the Client's address."
        if isinstance(error, SMTPResponseException) and error.smtp_code >= 500:
            said = error.smtp_error.decode(errors="replace") if isinstance(error.smtp_error, bytes) else str(error.smtp_error)
            return f"Resend refused it: {said[:200]}"
        if isinstance(error, ValueError):
            return str(error)
        error = error.__cause__ or error.__context__
    return ""


def email_in(cursor: Any, number: int) -> Any:  # noqa: ANN401 Odoo's own cursor and record
    return api.Environment(cursor, SUPERUSER_ID, {})[EMAIL].browse([number])


def send_one(registry: Registry, number: int, key: str) -> None:
    with registry.cursor() as cursor:
        row = email_in(cursor, number).exists()
        if not row or row["stands"] not in ("waiting", "sending"):
            return
        may_be_out = bool(row["started_at"])
        if not row.is_known():
            row._end("unsure", TOO_LATE)
            return
        if row["tries"] >= MOST_TRIES:
            row._end("unsure", NO_ANSWER)
            return
        paper = row._paper()
        problem = "" if key else "Launchplane has no key for sending billing emails."
        if reader_address(paper["partner_id"]) != row["address"] or paper["state"] not in ("sent", "sale", "posted"):
            problem = "The Client can't open this paper now. Check it, then send it again."
        if problem:
            row.stop(problem, may_be_out)
            return
        row.write({"stands": "sending", "tries": row["tries"] + 1, "started_at": row["started_at"] or right_now()})
    with registry.cursor() as cursor:
        row = email_in(cursor, number)
        files = [(file["name"], bytes(file["raw"]), file["mimetype"]) for file in row["message_id"]["attachment_ids"]]
        headers = {"Resend-Idempotency-Key": f"launchplane-billing/{row.resend_name()}"}
        # A reply names both, and Odoo finds the paper by either. A mail service may put its own ID in place of the first.
        known = row["message_id"]["message_id"]
        once = {"message_id": known, "references": known, "headers": headers}
        try:
            hand_to_resend(row.env, MAILBOX, row["address"], row["subject"], str(row["body"]), key, attachments=files, **once)
        except Exception as error:  # noqa: BLE001
            _logger.warning("Could not send billing email %s (%s).", number, type(error).__name__)
            problem = refusal(error)
            if problem:
                row.stop(problem, may_be_out)
            elif row["tries"] >= MOST_TRIES:
                row._end("unsure", NO_ANSWER)
            else:
                row.write({"stands": "waiting", "next_try_at": right_now() + BETWEEN_TRIES})
            return
        row.write({"stands": "sent", "problem": False, "sent_at": right_now()})
        if row["is_paper"]:
            row["invoice_id"].write({"is_move_sent": True})
            row["invoice_id"].stop_reminding()


def send_billing_emails(registry: Registry, stopped: Event) -> None:
    if is_private_check() or EMAIL not in registry:
        return
    with registry.cursor() as cursor:
        emails = api.Environment(cursor, SUPERUSER_ID, {})[EMAIL]
        due = ["|", ("next_try_at", "=", False), ("next_try_at", "<=", right_now())]
        waiting = emails.search([("stands", "in", ("waiting", "sending")), *due], order="id").ids
    for number in waiting:
        if stopped.is_set():
            return
        send_one(registry, number, read_mail_key(registry, BILLING_KEY))


OTHER_SENDERS.append(send_billing_emails)
