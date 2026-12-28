from typing import Any

from odoo import fields, models
from odoo.exceptions import UserError

from .client_questions import ClientQuestion
from .merges import REASON_LIMIT
from .release_reviews import REVIEW_LIMIT
from .requests import records

DECISIONS = [("accept", "Accept"), ("reject", "Reject"), ("release_now", "Release now")]


class ClientAnswer(models.TransientModel):
    _name = "launchplane.client.answer"
    _description = "Answer to a question"

    question = fields.Integer(required=True, readonly=True)
    kind = fields.Char(readonly=True)
    decision = fields.Selection(DECISIONS, required=True, readonly=True)  # pyright: ignore[reportArgumentType]
    means = fields.Text(readonly=True)
    possible = fields.Boolean(readonly=True)
    can_release_now = fields.Boolean(readonly=True)
    scheduled = fields.Integer(readonly=True)
    # Never stored: Odoo saves this window before it presses the button, and the reason isn't checked for passwords until then.
    reason = fields.Text(store=False)

    def _asked(self) -> ClientQuestion:
        self.ensure_one()
        question = records(self.env, ClientQuestion).browse(self.question)
        question.check_access("read")
        return question

    def action_send(self) -> dict[str, Any]:
        # The button carries what was typed.
        reason = str(self.env.context.get("reason") or "").strip()  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownArgumentType]
        limit = REASON_LIMIT if self.kind == "change" else REVIEW_LIMIT
        if self.decision != "accept" and not 0 < len(reason) <= limit:
            raise UserError(self.env._("Give a reason of up to %s characters.", f"{limit:,}"))  # pyright: ignore[reportUnknownMemberType]
        return self._asked()._answer(  # pyright: ignore[reportPrivateUsage]
            str(self.decision), reason if self.decision != "accept" else "", str(self.scheduled or "")
        )

    def action_release_now(self) -> dict[str, Any]:
        return self._asked()._ask("release_now")  # pyright: ignore[reportPrivateUsage]
