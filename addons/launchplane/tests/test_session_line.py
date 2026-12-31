from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from markupsafe import Markup
from odoo import api, fields, http, models
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase
from psycopg2.pool import PoolError

from launchplane.secret_scan import SecretScanUnavailable

from .. import session_line
from ..requests import records
from ..session_line import LEFT_OUT, UNCHECKED, Event, SessionLine
from ..session_socket import SessionHandler, SessionSocket
from .test_decisions import TestDecisions, invented_token


def person(env: api.Environment, role: str, *groups: str) -> models.BaseModel:
    group_ids = [group_id for name in groups for group_id in env.ref(name).ids]
    users = env["res.users"].with_context({"no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
    return users.create({"name": role, "login": f"line-{role}", "group_ids": [fields.Command.set(group_ids)]})


def director(env: api.Environment) -> models.BaseModel:
    user = person(env, "director", "base.group_system", "launchplane.group_director")
    parameters: Any = env["ir.config_parameter"].sudo()
    parameters.set_int("launchplane.production_admin", user.ids[0])
    return user


class TestSessionLine(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.seat = person(self.env, "seat", "launchplane.group_agent")
        self.line: Any = records(self.env, SessionLine)._open_for(self.seat)  # pyright: ignore[reportPrivateUsage]
        self._begins("first")

    def _begins(self, session: str, connection: str = "now", **more: Any) -> bool:  # noqa: ANN401
        hello: dict[str, Any] = {"session_kind": "director", "capabilities": ["reply"]} | more
        return self.line._begin(Event(type="hello", session_id=session, session_epoch="one", **hello), connection)

    def _hears(self, kind: str, connection: str = "now", epoch: str = "one", **more: Any) -> None:  # noqa: ANN401
        self.line._hear(Event(type=kind, session_id="first", session_epoch=epoch, **more), connection)

    def _answers(self, kind: str = "command_ack", connection: str = "now", command: str = "", **more: Any) -> None:  # noqa: ANN401
        sent = command or self.line._next_message("now")["command_id"]
        self.line._settle(Event(type=kind, session_id="first", session_epoch="one", command_id=sent, **more), connection)

    def _writes(self, body: str | Markup) -> models.BaseModel:
        return self._writes_in(self.line.chat_id, body)

    def _writes_in(self, chat: Any, body: str | Markup) -> models.BaseModel:  # noqa: ANN401
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            return chat.with_user(self.director).message_post(body=body, message_type="comment")

    def _next(self) -> str | None:
        message = self.line._next_message("now")
        return message and message["text"]

    def _shown(self) -> list[tuple[str, str]]:
        return [(row["author_id"]["name"], session_line.words_typed_in(row["body"])) for row in self.line.chat_id.message_ids[::-1]]

    def _ticked(self) -> str:
        seat: Any = [("channel_id", "=", self.line.chat_id.id), ("partner_id", "=", self.seat["partner_id"].id)]
        return session_line.words_typed_in(self.env["discuss.channel.member"].search(seat)["seen_message_id"]["body"])

    def test_messages_reach_the_session_in_order_and_each_only_until_it_confirms(self) -> None:
        self._writes(Markup("Is it &lt;b&gt;done&lt;/b&gt;?<br>Yes &amp; no"))
        self._writes("And this?")
        self.assertEqual(self._next(), "Is it <b>done</b>?\nYes & no")
        self._answers(command="message-0")
        self._answers(connection="an earlier one")
        self.assertEqual((self._next(), self._ticked()), ("Is it <b>done</b>?\nYes & no", ""))
        self._answers()
        self.assertEqual((self._next(), self._ticked()), ("And this?", "Is it <b>done</b>?\nYes & no"))
        self._answers()
        self.assertEqual((self._next(), self._ticked()), (None, "And this?"))

    def test_a_message_the_session_refuses_says_so_and_lets_the_next_one_through(self) -> None:
        for text in ("Too odd", "Maybe", "Fine"):
            self._writes(text)
        self._answers("command_reject", reason="No replies here.")
        self._answers("command_reject", reason="Unknown.", delivery_unconfirmed=True)
        self.assertEqual((self._next(), self._ticked()), ("Fine", ""))
        notes = [text for name, text in self._shown() if name == "seat"]
        self.assertEqual(notes[0], "“Too odd” didn't reach the session: No replies here.")
        self.assertIn("“Maybe” may not have reached the session", notes[1])

    def test_only_messages_written_while_it_is_on_reach_a_session(self) -> None:
        chat = self.line.chat_id
        self._writes("Before it was switched off")
        self.line.unlink()
        self._writes_in(chat, "While it was off")
        self.line = records(self.env, SessionLine)._open_for(self.seat)  # pyright: ignore[reportPrivateUsage]
        self._begins("first")
        self.assertEqual((self.line.chat_id, self._next()), (chat, None))
        with patch.object(session_line, "seat_scope", return_value="a copy's key"):
            self.assertFalse(records(self.env, SessionLine)._of_seat(self.seat.ids[0]))  # pyright: ignore[reportPrivateUsage]

    def test_what_the_session_sends_shows_in_the_chat_and_never_goes_back_to_it(self) -> None:
        self._hears("user_message", message="Typed <b>here</b>\ntwice")
        self._hears("turn_complete", message="Done", assistant_message="All done.")
        self._hears("turn_complete", message="Done")
        self._hears("heartbeat")
        self.assertEqual(self._shown(), [("director", "Typed <b>here</b>\ntwiceTyped in the terminal"), ("seat", "All done.")])
        self.assertIsNone(self._next())

    def test_only_the_director_signed_in_can_write_to_a_session(self) -> None:
        for user, authorization in ((self.seat, None), (self.director, "Bearer key")):
            with (
                self.subTest(user=user["name"]),
                TestDecisions._session(user.ids[0], authorization),  # pyright: ignore[reportPrivateUsage]
                TestCase.assertRaises(self, AccessError),
            ):
                self.line.chat_id.with_user(user).message_post(body="Do it", message_type="comment")
        with TestCase.assertRaises(self, AccessError):
            self.line.chat_id.message_post(body="Do it", message_type="comment")
        self.assertEqual(self._shown(), [])

    def test_a_message_that_could_not_arrive_is_refused_and_a_sent_one_cannot_be_changed(self) -> None:
        sent = self._writes("As written")
        secret = f"Authorization: Bearer {invented_token(42)}"
        for body in ("", "x" * 16_001, secret, Markup('<a href="https://example.com/?%s">Here</a>') % secret):
            with self.subTest(length=len(body)), TestCase.assertRaises(self, UserError):
                self._writes(body)
        with TestCase.assertRaises(self, UserError):
            self.line.chat_id._check_can_update_message_content(sent)

    def test_another_session_with_the_same_key_waits_until_the_first_is_gone(self) -> None:
        self.assertFalse(self._begins("second"))
        self.assertTrue(self._begins("first", "after a reconnect"))
        self.line.heard_at = session_line.now() - timedelta(minutes=3)
        self.assertTrue(self._begins("second"))
        self.assertTrue(self.line._is_held_by_another("first"))

    def test_a_session_an_agent_started_gets_in_only_on_a_copy_and_a_missing_label_counts_as_an_agent(self) -> None:
        self._hears("session_end")
        unlabelled = Event(type="hello", session_id="second", session_epoch="one", capabilities=["reply"])
        self.assertFalse(self._begins("second", session_kind="spawned"))
        self.assertFalse(self.line._begin(unlabelled, "now"))
        with patch.object(session_line, "is_test_copy", return_value=True):
            self.assertTrue(self.line._begin(unlabelled, "now"))

    def test_pasted_paragraphs_and_lists_keep_their_lines(self) -> None:
        self._writes(Markup("<p>Do this.</p><p>Not that.</p><ul><li>one</li><li>two &lt;br&gt;</li></ul>"))
        self.assertEqual(self._next(), "Do this.\nNot that.\none\ntwo <br>")

    def test_a_session_that_says_it_ended_leaves_the_conversation_free_at_once(self) -> None:
        self._hears("session_end")
        self._writes("Anyone there?")
        self.assertIsNone(self._next())
        self.assertTrue(self._begins("second"))
        self.assertEqual(self._next(), "Anyone there?")

    def test_a_session_that_cannot_take_messages_is_sent_none(self) -> None:
        self._begins("first", capabilities=["status_request"])
        self._writes("Hello?")
        self.assertIsNone(self._next())

    def test_an_earlier_connection_still_adds_its_last_lines_but_cannot_end_the_newer_one(self) -> None:
        self._begins("first", "newer")
        self._hears("user_message", message="Sent just before the cut")
        self._hears("session_end")
        self._hears("user_message", "newer", epoch="earlier", message="Too late")
        self.assertEqual([text for _, text in self._shown()], ["Sent just before the cutTyped in the terminal"])
        self.assertEqual(self.line.session, "first")

    def test_a_line_that_is_or_may_be_secret_leaves_a_note_in_its_place(self) -> None:
        self._hears("turn_complete", assistant_message=f"Authorization: Bearer {invented_token(42)}")
        with patch.object(session_line, "transcript_matches", side_effect=SecretScanUnavailable):
            self._hears("turn_complete", assistant_message="Anything")
        self.assertEqual([text for _, text in self._shown()], [LEFT_OUT, UNCHECKED])

    def test_a_finished_answer_never_rings_and_another_chat_still_does(self) -> None:
        devices: Any = self.env["mail.push.device"]
        devices.get_web_push_vapid_public_key()
        devices.create([{"partner_id": self.director["partner_id"].id, "endpoint": "https://alerts.example/ipad", "keys": "{}"}])
        someone = person(self.env, "someone", "base.group_user")
        with patch("odoo.addons.mail.models.mail_thread.push_to_end_point") as ring:
            self._hears("turn_complete", assistant_message="All done.")
            self.assertEqual(ring.call_count, 0)
            chats: Any = self.env["discuss.channel"].with_user(someone)
            chats._get_or_create_chat([self.director["partner_id"].id]).message_post(body="Hello", message_type="comment")
            self.assertEqual(ring.call_count, 1)

    def test_other_chats_are_left_alone(self) -> None:
        other: Any = self.env["discuss.channel"].create([{"name": "Other", "channel_type": "group"}])
        other.message_post(body="", message_type="comment", attachments=[("a.txt", b"a")])
        self.assertEqual(len(other.message_ids.attachment_ids), 1)


class TestSessionSocket(TransactionCase):
    def test_a_message_not_handed_over_or_not_confirmed_goes_again_at_the_next_heartbeat(self) -> None:
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.on_its_way, socket.one_at_a_time = "now", None, Lock()
        message = {"command_id": "message-1"}
        beat = Event(type="heartbeat", session_id="first", session_epoch="one").model_dump_json()
        with (
            patch.object(SessionSocket, "with_line", side_effect=[PoolError("busy"), None, message, message, None, message]),
            patch.object(SessionSocket, "say") as say,
        ):
            with TestCase.assertRaises(self, PoolError):
                socket.hand_over()
            socket.hear(beat)
            say.assert_called_once_with(message)
            socket.hand_over()
            say.assert_called_once_with(message)
            socket.hear(beat)
            self.assertEqual(say.call_count, 2)


class TestSessionAddress(HttpCase):
    def test_only_a_seat_that_is_switched_on_gets_past_the_door(self) -> None:
        director(self.env)
        expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        seats = {role: person(self.env, role, "launchplane.group_agent") for role in ("on", "off")}
        line = records(self.env, SessionLine)._open_for(seats["on"])  # pyright: ignore[reportPrivateUsage]

        live = {"Connection": "Upgrade", "Upgrade": "websocket"}

        def answer(role: str) -> int:
            keys: Any = self.env["res.users.apikeys"].with_user(seats[role])
            headers = live | {"Authorization": f"Bearer {keys._generate('launchplane', 'seat', expires)}"}
            return self.url_open("/agent-session/connect", headers=headers).status_code  # pyright: ignore[reportUnknownMemberType]

        with patch.object(SessionHandler, "open", return_value=http.Response("Let in.")):
            self.assertEqual((answer("on"), answer("off")), (200, 403))
            self.assertEqual(self.url_open("/agent-session/connect", headers=live).status_code, 401)  # pyright: ignore[reportUnknownMemberType]
            line.unlink()
            self.assertEqual(answer("on"), 403)

    def test_a_seat_copies_lines_only_into_its_own_conversation(self) -> None:
        director(self.env)
        expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        chats: dict[str, Any] = {}
        replies: dict[str, int] = {}
        for role in ("first", "second", "off"):
            seat = person(self.env, role, "launchplane.group_agent")
            if role != "off":
                line: Any = records(self.env, SessionLine)._open_for(seat)  # pyright: ignore[reportPrivateUsage]
                line._begin(Event(type="hello", session_id="same", session_epoch="one", session_kind="director"), "now")
                chats[role] = line.chat_id
            if role != "second":
                keys: Any = self.env["res.users.apikeys"].with_user(seat)
                headers = {"Authorization": f"Bearer {keys._generate('launchplane', 'seat', expires)}"}
                event = {"type": "turn_complete", "session_id": "same", "session_epoch": "one", "assistant_message": role}
                body = {"connection": "now", "event": event}
                replies[role] = self.url_open("/agent-session/line", headers=headers, json=body).status_code  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(replies, {"first": 200, "off": 403})
        self.assertEqual((len(chats["first"].message_ids), len(chats["second"].message_ids)), (1, 0))

    def test_a_client_that_is_not_a_browser_names_no_origin(self) -> None:
        headers = {
            "host": "example",
            "upgrade": "websocket",
            "connection": "Upgrade",
            "sec-websocket-version": "13",
            "sec-websocket-key": "AAAAAAAAAAAAAAAAAAAAAA==",
        }
        shake: Callable[[dict[str, str]], Any] = SessionHandler._get_handshake_response  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType, reportUnknownVariableType]
        self.assertEqual(shake(headers).status_code, 101)
