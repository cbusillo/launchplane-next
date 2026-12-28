from http import HTTPStatus
from typing import Any, ClassVar, cast

from odoo import fields, models
from odoo.exceptions import UserError
from odoo.http import request
from odoo.tools import SQL

from .merges import MergeReceipt, can_undo_decline, change_answer, client_answer, client_review, undo_decline
from .people import has_group
from .release_reviews import decision_request, listed_changes, release_answer
from .release_start import is_unchanged
from .report_links import product_report_link
from .requests import records
from .reviews import ReleaseReview, client_reviews
from .sites import actionable


# A change on its preview and a release on Testing are the same thing to a Client: something that asks for their answer.
class ClientQuestion(models.Model):
    _name = "launchplane.client.question"
    _description = "Question a Client answers"
    _auto = False
    _rec_name = "headline"
    _order = "asked_at desc, id desc"
    _depends: ClassVar = {  # pyright: ignore[reportIncompatibleVariableOverride]
        "launchplane.merge.receipt": ["client_id", "product_id", "tree"],
        "launchplane.product": ["client_id", "production_use"],
        "launchplane.release.review": ["client_id", "product_id", "production_use"],
    }
    # Only what the site's own Client was asked. Before a site is live, nobody asks them.
    _table_sql = SQL(  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]
        """(
        SELECT asked.* FROM (
            SELECT 2 * id AS id, id AS change_id, NULL::integer AS release_id, product_id, client_id, create_date AS asked_at
              FROM launchplane_merge_receipt WHERE tree IS NULL
            UNION ALL
            SELECT 2 * id + 1, NULL::integer, id, product_id, client_id, create_date
              FROM launchplane_release_review WHERE production_use <> 'prelaunch'
        ) asked JOIN launchplane_product site ON (site.id, site.client_id) = (asked.product_id, asked.client_id)
         WHERE site.production_use <> 'prelaunch'
        )"""
    )

    change_id = fields.Many2one("launchplane.merge.receipt", readonly=True, groups=fields.NO_ACCESS)
    release_id = fields.Many2one("launchplane.release.review", readonly=True, groups=fields.NO_ACCESS)
    product_id = fields.Many2one("launchplane.product", readonly=True)
    client_id = fields.Many2one("res.partner", readonly=True)
    asked_at = fields.Datetime(readonly=True)
    headline = fields.Char(compute="_compute_words")
    changes = fields.Text(compute="_compute_words")
    answer = fields.Char(compute="_compute_words")
    can_undo = fields.Boolean(compute="_compute_words")

    def _compute_words(self) -> None:
        for question in self:
            asked = question.sudo()
            if release := cast(ReleaseReview, asked["release_id"]):
                question.headline = "Urgent fix, already live" if release.temporary_hotfix else "New version ready"
                question.changes = "\n".join(f"• {change.text}" for change in listed_changes(release))
                question.answer = release_answer(release, decision_request(release))
                question.can_undo = False
            else:
                change = cast(MergeReceipt, asked["change_id"])
                question.headline = "New change"
                question.changes = change.title or "No description"
                question.answer = change_answer(change)
                question.can_undo = can_undo_decline(change, self.env.uid)

    def action_undo(self) -> None:
        self.ensure_one()
        self.check_access("read")
        result = undo_decline(self.env, self.sudo()["change_id"].id)
        if result.status != HTTPStatus.OK:
            raise UserError(client_answer(result))

    # On Testing the bar takes the answer. Everything else is answered on its own page.
    def action_open(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        asked = self.sudo()
        change, release = asked["change_id"], asked["release_id"]
        url = f"/change-reviews/{change.id}" if change else f"/release-reviews/{release.id}"
        return {"type": "ir.actions.act_url", "url": url if change or release.decision else f"{url}/testing", "target": "self"}


# The same rule as the bar's: a question about a version Testing no longer runs has ended. An urgent fix is live already.
def still_asks(release: ReleaseReview) -> bool:
    current = actionable(release) and release._is_current()  # pyright: ignore[reportPrivateUsage]
    return current and (bool(release.temporary_hotfix) or is_unchanged(release))


def sort_releases(releases: ReleaseReview) -> tuple[list[int], list[int]]:
    decided = releases.filtered(lambda row: bool(row.decision) and not row["reopened_review_id"])
    return [2 * number + 1 for number in releases.filtered(still_asks).ids], [2 * number + 1 for number in decided.ids]


def sort_changes(changes: MergeReceipt) -> tuple[list[int], list[int]]:
    waiting = changes.filtered(lambda row: not row.finished and not row["approved_by_id"])
    answered = changes.filtered(lambda row: bool(change_answer(row)))
    return [2 * number for number in waiting.ids], [2 * number for number in answered.ids]


class AskedSite(models.Model):
    _inherit = "launchplane.product"

    site_waiting = fields.Many2many("launchplane.client.question", compute="_compute_questions", groups="launchplane.group_client")
    site_answers = fields.Many2many("launchplane.client.question", compute="_compute_questions", groups="launchplane.group_client")
    site_waits = fields.Char(string="Waiting for you", compute="_compute_questions", groups="launchplane.group_client")
    site_tickets = fields.One2many("helpdesk.ticket", "launchplane_product_id", groups="launchplane.group_client")

    def _compute_questions(self) -> None:
        questions = records(self.env, ClientQuestion)
        asks = bool(request) and has_group(self.env, "launchplane.group_client")
        releases = client_reviews(self.env) if asks else records(self.env, ReleaseReview)
        changes = client_review(self.env) if asks else records(self.env, MergeReceipt)
        for site in self:
            own = fields.Domain("product_id", "=", site.id)
            waiting, answered = sort_releases(releases.filtered_domain(own))
            for group, more in zip((waiting, answered), sort_changes(changes.filtered_domain(own)), strict=True):
                group.extend(more)
            site.site_waiting = questions.browse(waiting)
            site.site_answers = questions.search([("id", "in", answered)])
            several = f"{len(waiting)} questions" if waiting else False
            site.site_waits = site.site_waiting.headline if len(waiting) == 1 else several

    def action_new_ticket(self) -> dict[str, Any]:
        self.ensure_one()
        return {"type": "ir.actions.act_url", "url": product_report_link(self), "target": "self"}


class AskedTicket(models.Model):
    _inherit = "helpdesk.ticket"

    def action_open_ticket(self) -> dict[str, Any]:
        self.ensure_one()
        return {"type": "ir.actions.act_url", "url": f"/my/ticket/{self.id}", "target": "self"}
