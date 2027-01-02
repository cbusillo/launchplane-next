import email.policy
import re
from email.parser import BytesHeaderParser
from typing import Any, Final, cast

from odoo import api, fields, models
from odoo.addons.launchplane.client_email import own_addresses
from odoo.tools import email_normalize, email_split  # pyright: ignore[reportUnknownVariableType]

from .billing import BILLING_PAPERS, SENT, is_billing_paper, reader_address, the_director
from .emails import MAILBOX, PAPER_FIELDS, context_of

ANSWER: Final = "launchplane_billing.read_message"
TAGGED: Final = {field.removesuffix("_id"): model for model, field in PAPER_FIELDS.items()}
TAG: Final = re.compile(rf"(?:^|,){MAILBOX}[+]({'|'.join(TAGGED)})-([0-9]{{1,9}})@")


# Only code here makes one. What a caller sends along is plain text and proves nothing.
class ProvenSender(str):
    __slots__ = ()


# DMARC speaks for the domain in From, so there must be exactly one such line, with one address.
def proven_sender(received: models.BaseModel) -> ProvenSender:
    original: Any = received["original"]
    headers: Any = BytesHeaderParser(policy=email.policy.default).parsebytes(original.content)
    lines = headers.get_all("From", [])
    senders = cast(list[str], email_split(str(lines[0]))) if len(lines) == 1 else []
    proven = len(senders) == 1 and received["dmarc"] == "pass"
    address = cast(object, email_normalize(senders[0])) if proven else ""
    return ProvenSender(address or "")


# Anyone can write to this address. Only the paper's own Client gets past the check on the route. An email about two papers waits
# for a person.
def tagged_paper(received: models.BaseModel) -> tuple[str, int] | None:
    found = set(TAG.findall(received["delivered_to"] or ""))
    if len(found) != 1:
        return None
    kind, number = found.pop()
    return TAGGED[kind], int(number)


class OwnAddresses(models.Model):
    _inherit = "mail.alias.domain"

    # Odoo asks here which addresses are its own. It offers none of them as a recipient and makes no contact of one.
    def _find_aliases(self, email_list: list[str]) -> list[str]:
        odoo: Any = super()
        found: list[str] = odoo._find_aliases(email_list)
        _, replies = own_addresses(self.env, MAILBOX)
        ours = replies.removeprefix(MAILBOX)
        return found + [each for each in email_list if ours and each and each.endswith(ours) and each not in found]


class ReceivedEmail(models.Model):
    _inherit = "mail.resend.inbound"

    def _hand_to_odoo(self, **options: Any) -> dict[str, Any]:  # noqa: ANN401 The add-on's own options
        known = {"received_from": proven_sender(self), "answered_paper": tagged_paper(self)}
        addon: Any = super(ReceivedEmail, self.with_context(**known))  # pyright: ignore[reportUnknownMemberType]
        return addon._hand_to_odoo(**options)


class AnsweredPaper(models.AbstractModel):
    _inherit = "mail.thread"

    def message_route(self, message: Any, message_dict: dict[str, Any], *args: Any, **options: Any) -> Any:  # noqa: ANN401 Odoo's own options
        if paper := context_of(self).get("answered_paper"):
            route = self._routing_check_route(message, message_dict, (*paper, None, self.env.uid, None), raise_exception=False)
            return [route] if route else []
        odoo: Any = super()
        return odoo.message_route(message, message_dict, *args, **options)

    # Odoo puts a reply on whatever it answers, whoever sent it, and a Client sees their paper. The paper is chosen by now.
    def _routing_check_route(self, message: Any, message_dict: dict[str, Any], route: Any, raise_exception: bool = True) -> Any:  # noqa: ANN401 Odoo's own options
        model, number = route[:2]
        sender = context_of(self).get("received_from")
        if sender is not None or model in BILLING_PAPERS:
            paper = self.env[model].browse(number or ()).exists() if model in BILLING_PAPERS else None
            if not paper or not isinstance(sender, ProvenSender) or not sender or reader_address(paper["partner_id"]) != sender:
                return False
            message_dict["author_id"] = paper["partner_id"].id
        odoo: Any = super()
        return odoo._routing_check_route(message, message_dict, route, raise_exception)

    def _notify_thread(self, message: models.BaseModel, **options: Any) -> list[dict[str, Any]]:  # noqa: ANN401 Odoo's own options
        odoo: Any = super()
        told: list[dict[str, Any]] = odoo._notify_thread(message, **options)
        from_client = is_billing_paper(self) and message["author_id"] == self["partner_id"]
        written = message["message_type"] in ("comment", "email") and message.filtered_domain(SENT)  # pyright: ignore[reportArgumentType]
        if from_client and written and not context_of(self).get("billing_sends"):
            self._remind_to_read()
        return told

    # Odoo's clock shows it until the Director marks it done. More messages until then add nothing.
    @api.private
    def _remind_to_read(self) -> None:
        director = the_director(self.env)
        paper: Any = self.sudo().with_context(mail_activity_quick_update=True)  # pyright: ignore[reportUnknownMemberType]
        if director and not paper.activity_search([ANSWER]):
            words = f"Read what {self['partner_id']['display_name']} wrote"
            paper.activity_schedule(ANSWER, fields.Date.context_today(self), words, user_id=director.ids[0])
