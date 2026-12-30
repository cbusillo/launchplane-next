from typing import Any, cast

from odoo import fields, models
from odoo.exceptions import UserError

from .client_questions import ClientQuestion
from .merges import REASON_LIMIT
from .release_reviews import REVIEW_LIMIT
from .release_time import ReleaseTime
from .requests import records

DECISIONS = [("accept", "Accept"), ("reject", "Reject")]


class ClientAnswer(models.TransientModel):
    _name = "launchplane.client.answer"
    _inherit = "launchplane.release.time"
    _description = "Answer to a question"

    question = fields.Integer(required=True, readonly=True)
    kind = fields.Char(readonly=True)
    decision = fields.Selection(DECISIONS, required=True, readonly=True)  # pyright: ignore[reportArgumentType]
    means = fields.Text(readonly=True)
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
        accepts = self.decision == "accept"
        at = cast(ReleaseTime, self)._release_at() if accepts and self.kind == "release" else None  # pyright: ignore[reportPrivateUsage]
        replaces = cast(ReleaseTime, self)._replaces() if accepts and self.kind == "release" else None  # pyright: ignore[reportPrivateUsage]
        return self._asked()._answer(str(self.decision), "" if accepts else reason, at, replaces)  # pyright: ignore[reportPrivateUsage]
