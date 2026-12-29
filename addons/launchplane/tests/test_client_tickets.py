from ast import literal_eval
from collections.abc import Callable
from http import HTTPStatus
from typing import Any, cast
from urllib.parse import urlsplit

from lxml import etree
from odoo import models
from odoo.tests import new_test_user  # pyright: ignore[reportUnknownVariableType]

from .test_client_bar import ClientBarCase

PANEL = ["activities", "attachments", "followers", "scheduledMessages", "suggestedRecipients", "suggestedSubject"]


class TestClientTickets(ClientBarCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.staff = cast(models.BaseModel, new_test_user(cls.env, login="ticket-staff", groups="launchplane.group_staff"))
        ticket: dict[str, Any] = {"name": "Bin labels", "description": "Show the photo", "user_id": cls.staff.ids[0]}
        ticket |= {"team_id": cls.product["team_id"].ids[0], "partner_id": cls.client["partner_id"].id}
        cls.ticket: Any = cls.env["helpdesk.ticket"].create([ticket])

    def _json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        sent: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        return self.url_open(path, json=sent).json()  # pyright: ignore[reportUnknownMemberType]

    def _call(self, method: str, *args: object, **named: object) -> dict[str, Any]:
        return self._json("/web/dataset/call_kw", {"model": "helpdesk.ticket", "method": method, "args": args, "kwargs": named})

    def _sign_in(self, person: models.BaseModel) -> None:
        self.authenticate(person["login"], person["login"])  # pyright: ignore[reportUnknownMemberType]

    def _panel(self, model: str, number: int) -> str:
        thread: dict[str, Any] = {"thread_model": model, "thread_id": number}
        parts: list[Any] = [
            ["mail.thread", thread | {"request_list": PANEL}],
            ["/mail/thread/messages", thread | {"fetch_params": {}}],
        ]
        return str(self._json("/mail/store", {"fetch_params": parts}))

    def _write(self, person: models.BaseModel, words: str) -> Any:  # noqa: ANN401 Odoo's message
        self._sign_in(person)
        data = {"body": words, "message_type": "comment", "subtype_xmlid": "mail.mt_comment"}
        place = {"thread_model": "helpdesk.ticket", "thread_id": self.ticket.id, "post_data": data}
        posted = self._json("/mail/message/post", place)["result"]["message_id"]
        self.env.invalidate_all()
        return self.env["mail.message"].browse(posted)

    def test_a_ticket_link_opens_the_form_only_for_its_client(self) -> None:
        self.ticket.active = False
        self.product.active = False
        shown: dict[str, Any] = {"name": {}, "launchplane_product_id": {"fields": {"display_name": {}}}}
        link = f"/my/ticket/{self.ticket.id}"
        for person, landing in ((self.client, f"/odoo/helpdesk.ticket/{self.ticket.id}"), (self.other, "/my")):
            self.assertEqual(urlsplit(self._open(person, link).headers["Location"]).path, landing)
            self.assertEqual("error" in self._call("web_read", self.ticket.ids, specification=shown), person == self.other)
        self.assertEqual(self._open(self.staff, link).status_code, HTTPStatus.OK)
        self._sign_in(self.client)
        opened = self._call("action_open_ticket", self.ticket.ids)["result"]
        self.assertEqual((opened["type"], opened["res_model"]), ("ir.actions.act_window", "helpdesk.ticket"))
        self.assertEqual(opened["res_id"], self.ticket.id)

    def test_staff_keep_their_own_form_after_a_client_opens_theirs(self) -> None:
        forms: list[str] = []
        for person in (self.client, self.staff, self.client):
            self._sign_in(person)
            forms.append(self._call("get_view", view_type="form")["result"]["arch"])
        self.assertEqual(["action_close_ticket" in form for form in forms], [True, False, True])
        self.assertEqual(['name="notes"' in form for form in forms], [False, True, False])

    def test_staff_work_neither_breaks_a_clients_conversation_nor_shows_in_it(self) -> None:
        card = self.staff["partner_id"]
        for record in (self.ticket, card):
            worker: Any = record.with_user(self.staff).sudo()
            say: Callable[..., Any] = worker.message_post
            say(body="Staff secret", message_type="comment", subtype_xmlid="mail.mt_note", attachments=[("Staff secret.txt", b"x")])
            to_dos = [worker.activity_schedule("mail.mail_activity_data_todo", summary="Staff secret") for _each in range(2)]
            to_dos[0].action_feedback(feedback="Staff secret")
        self.ticket.notes = "Staff secret"
        self._write(self.staff, "We see it too")
        self._sign_in(self.client)
        for shown in (self._panel("helpdesk.ticket", self.ticket.id), self._panel("res.partner", card.id)):
            self.assertIn("'result'", shown)
            self.assertNotIn("Staff secret", shown)
        self.assertIn("We see it too", self._panel("helpdesk.ticket", self.ticket.id))
        self._sign_in(self.staff)
        self.assertIn("Staff secret", self._panel("helpdesk.ticket", self.ticket.id))

    def test_a_clients_words_reach_staff_who_can_answer(self) -> None:
        self.ticket.message_subscribe(self.client["partner_id"].ids)
        self.staff.write({"notification_type": "email"})
        self.client.write({"notification_type": "inbox"})
        (notice,) = self._write(self.client, "Does it work for old labels?").notification_ids
        self.assertEqual((notice.res_partner_id, notice.notification_type), (self.staff["partner_id"], "inbox"))
        self.assertNotEqual(notice.notification_status, "exception")
        self.assertIn(self.client["partner_id"], self._write(self.staff, "Yes").notified_partner_ids)

    def test_a_client_is_not_asked_who_to_write_to(self) -> None:
        self._write(self.staff, "We see it too")
        thread = {"thread_model": "helpdesk.ticket", "thread_id": self.ticket.id}
        self.assertTrue(self._json("/mail/thread/recipients", thread)["result"])
        self._sign_in(self.client)
        self.assertEqual(self._json("/mail/thread/recipients", thread)["result"], [])

    def test_only_its_client_can_close_a_ticket_from_the_form(self) -> None:
        self._sign_in(self.client)
        form = etree.fromstring(self._call("get_view", view_type="form")["result"]["arch"])
        stages = [literal_eval(button.get("context", ""))["stage"] for button in form.iterfind(".//button")]
        self.assertTrue(stages)
        for stage in self.env["helpdesk.ticket.stage"].browse(stages):
            self.assertTrue(stage["closed"])
            before = self.ticket.stage_id
            for person in (self.other, self.client):
                self._sign_in(person)
                asked = self._call("action_close_ticket", self.ticket.ids, context={"stage": stage.id})["result"]
                self._open(person, asked["url"])
                self.env.invalidate_all()
                self.assertEqual(self.ticket.stage_id, stage if person == self.client else before)
