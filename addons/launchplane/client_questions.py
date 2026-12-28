from http import HTTPStatus
from typing import Any, ClassVar, cast

from lxml.etree import _Element as Element  # pyright: ignore[reportPrivateUsage]
from odoo import api, fields, models
from odoo.exceptions import RedirectWarning, UserError
from odoo.http import request
from odoo.tools import SQL

from launchplane.record import Stands, Verdict
from launchplane.secret_boundary import JsonValue

from .client import is_client
from .client_bar import accepted_stage, can_look_on_testing
from .controllers import question_path
from .merges import (
    REPLACED,
    MergeReceipt,
    can_undo_decline,
    change_label,
    client_answer,
    client_review,
    decide_review,
    note_title,
    review_note,
    undo_decline,
)
from .people import has_group
from .preview_idle import preview_link
from .recovery import version_date
from .release_reviews import (
    REJECTION_OUTAGE_MESSAGE,
    accepting_means,
    bullets,
    can_undo_rejection,
    client_release_message,
    decision_request,
    goes_live,
    listed_changes,
    open_answers,
    rejecting_means,
    release_details,
    release_note,
    review_expired,
    send_decision,
)
from .release_state import ReleaseState, Stage, release_state
from .report_links import product_report_link
from .requests import MoveRequest, records
from .reviews import ReleaseReview, client_reviews
from .rollback import can_retry_rejection
from .sites import actionable

TITLES = {
    "accept": {"change": "Looks right?", "release": "Accept this version?", "urgent": "Keep this version?"},
    "reject": {"change": "What's wrong?", "release": "What's wrong?", "urgent": "What's wrong?"},
    "release_now": {"release": "Why now?"},
}
STILL_GOING = "We can't reach your site. Your answer was not saved, so this release still goes ahead."
KINDS = [("change", "Change"), ("release", "New version"), ("urgent", "Urgent fix")]


# A label for where a release stands, in the words of the Director's own page.
STATES = {
    Stage.SCHEDULED: "Scheduled",
    Stage.GOING: "Going live",
    Stage.LIVE: "Released",
    Stage.WENT_BACK: "Went back",
    Stage.UNDONE: "Went back",
    Stage.FAILED: "Failed",
    Stage.CANCELLED: "Cancelled",
    Stage.REPLACED: "Replaced",
    Stage.ENDED: "Released",
    Stage.JOBS_OFF: "Jobs off",
}


def release_label(review: ReleaseReview, move: MoveRequest) -> str:
    if review["reopened_review_id"]:
        return "Taken back"
    if not review.decision:
        return "Expired" if review_expired(review) and not review.temporary_hotfix else "Replaced"
    if review.decision == "accept" and review.temporary_hotfix:
        return "Kept"
    if review.decision == "reject" and not move["rollback_to_id"]:
        return "Rejected"
    state = release_state(review, move) if move else ReleaseState(Stage.WAITING)
    # As on the bar: live only while a fresh check sees this version answering.
    if state.stage == Stage.LIVE and (seen := accepted_stage(review)[0]) in ("live", "going"):
        return "Live" if seen == "live" else "Going live"
    return "Going back" if state.stage == Stage.GOING and state.going_back else STATES.get(state.stage, "Waiting")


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
        "launchplane.release.review": [
            "client_id",
            "decision",
            "product_id",
            "production_use",
            "reopened_review_id",
            "temporary_hotfix",
        ],
    }
    # Only what the site's own Client was asked. Before a site is live, nobody asks them.
    _table_sql = SQL(  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]
        """(
        SELECT asked.* FROM (
            SELECT 2 * id AS id, 'change' AS kind, id AS change_id, NULL::integer AS release_id, product_id, client_id,
                   create_date AS asked_at
              FROM launchplane_merge_receipt WHERE tree IS NULL
            UNION ALL
            SELECT 2 * id + 1, CASE WHEN temporary_hotfix THEN 'urgent' ELSE 'release' END, NULL::integer, id, product_id, client_id,
                   create_date
              FROM launchplane_release_review
             WHERE production_use <> 'prelaunch' AND (reopened_review_id IS NULL OR decision = 'reject')
        ) asked JOIN launchplane_product site ON (site.id, site.client_id) = (asked.product_id, asked.client_id)
         WHERE site.production_use <> 'prelaunch'
        )"""
    )

    kind = fields.Selection(KINDS, readonly=True)  # pyright: ignore[reportArgumentType]
    change_id = fields.Many2one("launchplane.merge.receipt", readonly=True, groups=fields.NO_ACCESS)
    release_id = fields.Many2one("launchplane.release.review", readonly=True, groups=fields.NO_ACCESS)
    product_id = fields.Many2one("launchplane.product", readonly=True)
    client_id = fields.Many2one("res.partner", readonly=True)
    asked_at = fields.Datetime(readonly=True)
    headline = fields.Char(compute="_compute_words")
    changes = fields.Text(compute="_compute_words")
    state = fields.Char(compute="_compute_words")
    can_undo = fields.Boolean(compute="_compute_words")
    # Read only on the question's own form.
    told = fields.Text(compute="_compute_form")
    look = fields.Char(compute="_compute_form")
    said = fields.Text(compute="_compute_form")
    details = fields.Text(compute="_compute_form")
    source_link = fields.Char(compute="_compute_form")
    can_agree = fields.Boolean(compute="_compute_form")
    can_refuse = fields.Boolean(compute="_compute_form")
    can_release_now = fields.Boolean(compute="_compute_form")
    can_retry = fields.Boolean(compute="_compute_form")
    can_report = fields.Boolean(compute="_compute_form")
    # The site page's form reads itself again while this is set.
    release_unsettled = fields.Boolean(compute="_compute_form")

    def _compute_words(self) -> None:
        for question in self:
            asked = question.sudo()
            if release := cast(ReleaseReview, asked["release_id"]):
                move = decision_request(release)
                # Rejecting an urgent fix starts another move, to the earlier version. This is still the fix.
                sent = release._request()  # pyright: ignore[reportPrivateUsage]
                named = sent if sent.release_verdict == Verdict.COMMITTED else release["testing_id"]
                question.headline = f"{release['product_id'].display_name}, {version_date(named)}"
                question.changes = "\n".join(f"• {change.text}" for change in listed_changes(release))
                asks = is_waiting(release)
                asked_now = "Asked" if asks and open_answers(release).accept else "Waiting"
                question.state = asked_now if asks else release_label(release, move)
                question.can_undo = can_undo_rejection(release, self.env.uid)
            else:
                change = cast(MergeReceipt, asked["change_id"])
                question.headline = change.title or f"Change {change.change}"
                question.changes = False
                asks = not change.finished and not change["approved_by_id"]
                question.state = "Asked" if asks else change_label(change) or ("Taken back" if change.withdrawn else "Changed")
                question.can_undo = can_undo_decline(change, self.env.uid)

    def action_undo(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        return self._answer("undo")

    def action_open(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        action: dict[str, Any] = self.env.ref("launchplane.action_client_questions").sudo().read(["type", "res_model", "path"])[0]
        return action | {"name": self.headline, "res_id": self.ids[0], "views": [(False, "form")]}

    def _compute_form(self) -> None:
        for question in self:
            change = cast(MergeReceipt, question.sudo()["change_id"])
            question.update(question._describe_change(change) if change else question._describe_release())

    def _describe_change(self, change: MergeReceipt) -> dict[str, Any]:
        active = not change.finished and not change["approved_by_id"]
        answerer = change["approved_by_id"] or change["declined_by_id"]
        facts = (("Answered by", answerer["name"]), ("Change", change.change), ("Exact version", change.preview_build))
        title, _, rest = (review_note(change) or "").partition("\n")
        # The form is already named after the note's first line.
        told = rest if note_title(title) == change.title else f"{title}\n{rest}"
        return {
            "told": told.strip(),
            "look": preview_link(str(change["product_id"].name), change.change) if active else False,
            "said": change.declined_because,
            "details": "\n".join(f"{label}: {value}" for label, value in facts if value),
            "source_link": False,
            "can_agree": active,
            "can_refuse": active,
            "can_release_now": False,
            "can_retry": False,
            "can_report": False,
            "release_unsettled": False,
        }

    def _describe_release(self) -> dict[str, Any]:
        release = cast(ReleaseReview, self.sudo()["release_id"])
        note, still, move = release_note(release), open_answers(release), decision_request(release)
        return {
            "told": bullets(f"{note.title}\n{note.summary}"),
            "look": f"/release-reviews/{release.id}/testing?look=1" if can_look_on_testing(release) else False,
            "said": release.reason,
            "details": release_details(release),
            "source_link": release.source_link,
            "can_agree": still.accept and is_waiting(release),
            "can_refuse": still.reject,
            "can_release_now": bool(still.sooner_at),
            "can_retry": can_retry_rejection(release, self.env.uid),
            "can_report": bool(release._request()),  # pyright: ignore[reportPrivateUsage]
            # A finished release still says Going live until the public check has seen it.
            "release_unsettled": bool(
                release.decision and (move.stands in (Stands.WAITING, Stands.WORKING) or self.state == "Going live")
            ),
        }

    def action_agree(self) -> dict[str, Any]:
        return self._ask("accept")

    def action_refuse(self) -> dict[str, Any]:
        return self._ask("reject")

    def action_release_now(self) -> dict[str, Any]:
        return self._ask("release_now")

    def action_retry(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        release = cast(ReleaseReview, self.sudo()["release_id"])
        if not release or not can_retry_rejection(release, self.env.uid):
            raise UserError(REPLACED)
        return self._answer("reject", str(release.reason))

    # The ticket names the exact update, which New ticket can't.
    def action_report(self) -> dict[str, str]:
        self.ensure_one()
        self.check_access("read")
        release = cast(ReleaseReview, self.sudo()["release_id"])
        sent = release._request() if release else None  # pyright: ignore[reportPrivateUsage]
        if not sent:
            raise UserError(REPLACED)
        return sent.sudo(flag=False).action_file_issue()

    def _ask(self, decision: str) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        release = cast(ReleaseReview, self.sudo()["release_id"])
        if self.kind not in TITLES[decision]:
            raise UserError(REPLACED)
        means, possible, waits, scheduled = "You can't take this back." if decision == "accept" else "", True, False, 0
        if release and decision == "accept":
            consequence = accepting_means(release)
            means, possible, waits = consequence.says, consequence.possible, consequence.waits
        elif release and decision == "reject":
            means = rejecting_means(release)
        elif release:
            scheduled = decision_request(release).id if release.decision else 0
            means = goes_live(release)
        asked = {"question": self.ids[0], "kind": self.kind, "decision": decision, "means": means}
        window = self.env["launchplane.client.answer"].create(
            [asked | {"possible": possible, "can_release_now": waits, "scheduled": scheduled}]
        )
        return {
            "type": "ir.actions.act_window",
            "name": TITLES[decision][str(self.kind)],
            "res_model": "launchplane.client.answer",
            "res_id": window.ids[0],
            "views": [(False, "form")],
            "target": "new",
        }

    def _answer(self, decision: str, reason: str = "", scheduled: str = "") -> dict[str, Any]:
        change = cast(MergeReceipt, self.sudo()["change_id"])
        answered = self._answer_change(change, decision, reason) if change else self._answer_release(decision, reason, scheduled)
        # A question they took an answer back on is asked again, as a new one that this transaction can't read yet.
        if answered and answered not in self.ids:
            return leave_for(question_path(self["product_id"], answered))
        return {"type": "ir.actions.act_window_close"}

    def _answer_change(self, change: MergeReceipt, decision: str, reason: str) -> int:
        number = change.ids[0]
        if decision == "undo":
            result = undo_decline(self.env, number)
        elif self.kind not in TITLES[decision]:
            raise UserError(REPLACED)
        else:
            shown = (str(change.head), str(change.preview_build))
            result = decide_review(self.env, number, *shown, reason, approve=decision == "accept")
        if result.status != HTTPStatus.OK:
            raise UserError(client_answer(result))
        return 2 * (result.review or number)

    def _answer_release(self, decision: str, reason: str, scheduled: str) -> int:
        release = cast(ReleaseReview, self.sudo()["release_id"])
        values: dict[str, JsonValue] = {"number": release.ids[0], "decision": "undo_rejection" if decision == "undo" else decision}
        said: dict[str, JsonValue] = {"reason": reason, "scheduled": scheduled}
        reply = send_decision(self.env, values | {name: value for name, value in said.items() if value})
        body = reply.body if isinstance(reply.body, dict) else {}
        if reply.status < HTTPStatus.BAD_REQUEST:
            answered = body.get("review")
            return 2 * (answered if isinstance(answered, int) else release.ids[0]) + 1
        if body.get("incident_reported") is True:
            message = STILL_GOING if release.decision == "accept" else REJECTION_OUTAGE_MESSAGE
            raise RedirectWarning(message, leave_for(product_report_link(self["product_id"])), "Contact us")
        raise UserError(client_release_message(body.get("error"), body.get("next_actor"), decision_status=reply.status))


def leave_for(url: str) -> dict[str, Any]:
    return {"type": "ir.actions.act_url", "url": url, "target": "self"}


def is_waiting(release: ReleaseReview) -> bool:
    return actionable(release) and release._is_current()  # pyright: ignore[reportPrivateUsage]


def sort_releases(releases: ReleaseReview) -> tuple[list[int], list[int]]:
    waiting = releases.filtered(is_waiting)
    decided = releases.filtered(lambda row: bool(row.decision) and not row["reopened_review_id"])
    return [2 * number + 1 for number in waiting.ids], [2 * number + 1 for number in decided.ids]


def sort_changes(changes: MergeReceipt) -> tuple[list[int], list[int]]:
    waiting = changes.filtered(lambda row: not row.finished and not row["approved_by_id"])
    answered = changes.filtered(lambda row: bool(change_label(row)))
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
            one = site.site_waiting[:1]
            # The list already names the site, and so does a release's title.
            alone = one.headline if one.kind == "change" else dict(KINDS).get(str(one.kind))
            site.site_waits = alone if len(waiting) == 1 else several

    # A row under Activity opens the request behind it, which is nothing a Client can use.
    @api.model
    def _get_view(self, view_id: int | None = None, view_type: str = "form", **options: object) -> tuple[Element, models.Model]:
        # noinspection PyUnresolvedReferences
        architecture, view = cast(
            tuple[Element, models.Model],
            super()._get_view(view_id, view_type, **options),  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )
        if is_client(self.env):
            for rows in architecture.iterfind(".//field[@name='site_updates']/*"):
                rows.set(*(("no_open", "1") if rows.tag == "list" else ("can_open", "0")))
        return architecture, view

    # Odoo keeps one copy of a form for everybody with the same key.
    @api.model
    def _get_view_cache_key(self, view_id: int | None = None, view_type: str = "form", **options: object) -> tuple[object, ...]:
        # noinspection PyUnresolvedReferences
        key = super()._get_view_cache_key(view_id, view_type, **options)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        return *cast(tuple[object, ...], key), is_client(self.env)

    def action_new_ticket(self) -> dict[str, Any]:
        self.ensure_one()
        return {"type": "ir.actions.act_url", "url": product_report_link(self), "target": "self"}


class AskedTicket(models.Model):
    _inherit = "helpdesk.ticket"

    @api.model
    def get_view(self, view_id: int | None = None, view_type: str = "form", **options: object) -> dict[str, Any]:
        tickets = self.with_context(form_view_ref="launchplane.client_ticket_form") if is_client(self.env) else self  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyUnresolvedReferences
        return super(AskedTicket, tickets).get_view(view_id, view_type, **options)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    # Launchplane has no mail server for tickets. An email to us fails, and marks the Client's message as undelivered.
    # A Client can't read who follows a ticket, and our reply fails if it goes to their inbox.
    def _notify_get_recipients(self, message: models.BaseModel, **kwargs: object) -> list[dict[str, Any]]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        recipients = cast(list[dict[str, Any]], super()._notify_get_recipients(message, **kwargs))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        for recipient in recipients:
            if recipient.get("uid"):
                recipient["notif"] = "email" if is_client(self.env(user=recipient["uid"], su=False)) else "inbox"
        return recipients

    # A Client writes to everyone who follows the ticket. Suggesting people asks the Client for our addresses.
    def _message_get_suggested_recipients_batch(self, *args: object, **kwargs: object) -> dict[int, list[dict[str, Any]]]:
        if is_client(self.env):
            return {number: [] for number in self.ids}
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._message_get_suggested_recipients_batch(*args, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def action_open_ticket(self) -> dict[str, Any]:
        # noinspection PyUnresolvedReferences
        return self.get_formview_action()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def action_close_ticket(self) -> dict[str, Any]:
        self.ensure_one()
        context = cast(dict[str, object], self.env.context)  # pyright: ignore[reportUnknownMemberType]
        return leave_for(f"/ticket/close?ticket_id={self.id}&stage_id={context['stage']}")
