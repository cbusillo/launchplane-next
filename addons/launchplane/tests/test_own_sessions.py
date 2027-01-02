import argparse
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import DEFAULT, patch

from markupsafe import Markup
from odoo import http, models
from odoo.exceptions import AccessDenied, AccessError, UserError
from odoo.tests import HttpCase

from launchplane.instance import SITE_LANE_VARIABLE, TEST_KEY
from launchplane.seat_door import seat_refusal

from .. import own_sessions, seats_tab, session_line, signin
from ..cli import launchplane_seat
from ..decisions import Question
from ..requests import records
from ..seats_tab import SeatsTab
from ..session_line import Event, SessionLine
from ..session_socket import SessionHandler, SessionSocket
from .test_decisions import TestDecisions, invented_token
from .test_seat_files import PNG, sends, uploaded
from .test_seats import api_key
from .test_session_line import YES_NO, SessionLineCase, director, person

OWN = "launchplane.group_own_sessions"
OPEN = {"/agent-session/connect", "/agent-session/line", "/seat-files/<name>", "/session-pictures/<session>/<name>"}


def hello(session: str, **more: Any) -> Event:  # noqa: ANN401
    where = {"cwd": "/Users/someone/Developer/workshop", "branch": "main"}
    said: dict[str, Any] = where | {"session_epoch": "one", "session_kind": "director", "capabilities": ["reply"]} | more
    return Event(type="hello", session_id=session, **said)


def begun(account: models.BaseModel, session: str, **more: Any) -> Any:  # noqa: ANN401
    lines: Any = records(account.env, SessionLine)
    line = lines._open_for_own_session(account, hello(session, **more))
    line._begin(hello(session, **more), "now")
    return line


class OwnSessionCase(SessionLineCase):
    def setUp(self) -> None:
        super().setUp()
        self.seats_chat = self.line.chat_id
        self.seats_line = self.line
        self.own = person(self.env, "own", OWN)
        self.line = begun(self.own, "first")

    def _listed(self, tab: str = "launchplane_seats") -> set[int]:
        channels: Any = self.env["discuss.channel"].with_user(self.director)
        with patch.object(SeatsTab, "env", channels.env, create=True):
            return {*channels.search(SeatsTab()._get_menu_tab_domain(tab)).ids}  # pyright: ignore[reportPrivateUsage]


class TestOwnSessions(OwnSessionCase):
    def test_each_session_has_its_own_chat_that_says_where_it_runs(self) -> None:
        other = begun(self.own, "second", cwd="/Users/someone/Developer/garden")
        self.assertEqual(len(self.line.chat_id | other.chat_id | self.seats_chat), 3)
        self.assertEqual((self.line.chat_id.name, other.chat_id.name), ("workshop", "garden"))
        [(_author, first)] = self._shown()
        self.assertIn("/Users/someone/Developer/workshop, on the branch main", first)
        self.assertEqual(self.line.chat_id.with_user(self.director).self_member_id.message_unread_counter, 0)
        self._writes("Only for the first")
        self.assertEqual((self._next(), other._next_message("now")), ("Only for the first", None))

    def test_a_resumed_session_gets_its_chat_back(self) -> None:
        chat = self.line.chat_id
        self.assertEqual(begun(self.own, "first", session_epoch="two").chat_id, chat)
        self.assertEqual(len(self._shown()), 1)

    def test_a_chat_is_called_after_its_sessions_title_unless_that_has_a_secret(self) -> None:
        self._hears("title_changed", title="Fix the door")
        self.assertEqual(self.line.chat_id.name, "Fix the door (workshop)")
        self._hears("title_changed", title=f"Authorization: Bearer {invented_token(42)}")
        self.assertEqual(self.line.chat_id.name, "Fix the door (workshop)")
        self.seats_line._copy(Event(type="title_changed", session_id="first", session_epoch="one", title="Odd"))
        self.assertNotIn("Odd", str(self.seats_chat.name))

    def test_a_chat_leaves_the_list_with_its_session_and_returns_with_it(self) -> None:
        chat = self.line.chat_id.id
        self.assertEqual(self._listed(), {chat, self.seats_chat.id})
        self.assertNotIn(chat, self._listed("chat"))
        self._hears("turn_complete", assistant_message="Done.")
        self._hears("session_end")
        self.assertEqual(self._tells(self.line), (True, True))
        self.assertIn("Done.", str(self._shown()))
        begun(self.own, "first", session_epoch="two")
        self.assertEqual(self._tells(self.line), (False, False))
        self.assertIn(chat, self._listed())

    # What a page is told: whether it has ended, and whether it stands among the ended ones.
    def _tells(self, line: Any) -> tuple[bool, bool]:  # noqa: ANN401
        told = line._end()
        return told["is_ended_session"], bool(told["session_ended_at"])

    def test_the_last_ten_that_ended_stay_listed_and_one_without_a_word_takes_no_place(self) -> None:
        self._hears("session_end")
        self.assertEqual((self._listed(), self._tells(self.line)), ({self.seats_chat.id}, (True, False)))
        ended: list[int] = []
        for number in range(own_sessions.ENDED_SHOWN + 1):
            line = begun(self.own, f"more-{number}")
            here: dict[str, Any] = {"session_id": f"more-{number}", "session_epoch": "one"}
            line._hear(Event(type="turn_complete", assistant_message="Done.", **here), "now")
            line._hear(Event(type="session_end", **here), "now")
            line.write({"heard_at": session_line.now() - timedelta(minutes=number)})
            line.chat_id.last_interest_dt = line["heard_at"]
            ended.append(line.chat_id.id)
        self.assertEqual(self._listed(), {self.seats_chat.id, *ended[:-1]})
        self.assertNotIn(ended[0], self._listed("chat"))

    def test_an_ended_session_takes_no_words_until_it_is_resumed(self) -> None:
        self._writes("Go on")
        self._hears("session_end")
        with TestCase.assertRaisesRegex(self, UserError, "has ended"), self.env.cr.savepoint():
            self._writes("Are you there?")
        # Nobody else learns that it has ended.
        with TestCase.assertRaisesRegex(self, AccessError, "Only the Director"), self.env.cr.savepoint():
            self.line.chat_id.with_user(person(self.env, "guest", "base.group_user")).message_post(body="Hello?")
        begun(self.own, "first", session_epoch="two")
        self._writes("Welcome back")
        self.assertIn("Welcome back", str(self._shown()))

    def test_a_goodbye_that_comes_twice_ends_a_session_that_seemed_to_be_back(self) -> None:
        numbered = {"event_stream": "run"}
        self.line._begin(hello("first", **numbered), "now")
        self._hears("session_end", event_seq=1)
        # Its confirmation was lost, so the client connects again and sends it once more.
        self.line._begin(hello("first", **numbered), "later")
        self.assertFalse(self.line._has_ended())
        self._hears("session_end", "later", event_seq=1)
        self.assertTrue(self.line._has_ended())

    def test_an_open_page_hears_at_once_that_a_session_ended_and_that_it_is_back(self) -> None:
        told: list[Any] = []

        def send(_partner: object, kind: str, said: Any, **_more: object) -> None:  # noqa: ANN401
            if kind == "mail.record/insert" and "discuss.channel" in dict(said):
                told.append([(chat["id"], chat["is_ended_session"]) for chat in said["discuss.channel"]])

        with patch.object(type(self.director["partner_id"]), "_bus_send", send):
            self._hears("session_end")
            begun(self.own, "first", session_epoch="two")
        self.assertEqual(told, [[(self.line.chat_id.id, True)], [(self.line.chat_id.id, False)]])

    def test_the_tab_is_there_before_the_first_session_starts(self) -> None:
        (self.line | self.seats_line).unlink()

        def told(reader: models.BaseModel) -> list[int]:
            return seats_tab.accounts_with_a_chat(self.env(user=reader.ids[0], su=False))

        self.assertEqual((told(self.director), told(self.seat)), (self.own.ids, []))

    def test_a_session_is_silent_from_its_first_line_until_the_director_says_otherwise(self) -> None:
        devices: Any = self.env["mail.push.device"]
        devices.get_web_push_vapid_public_key()
        devices.create([{"partner_id": self.director["partner_id"].id, "endpoint": "https://alerts.example/ipad", "keys": "{}"}])
        with patch("odoo.addons.mail.models.mail_thread.push_to_end_point") as ring:
            line = begun(self.own, "silent")
            for answer in ("One.", "Two."):
                here: dict[str, Any] = {"session_id": "silent", "session_epoch": "one"}
                line._hear(Event(type="user_message", message="Go on", typed_by="human", **here), "now")
                line._hear(Event(type="turn_complete", assistant_message=answer, **here), "now")
            self.assertEqual(ring.call_count, 0)
        self.assertEqual(line._membership().message_unread_counter, 1)
        self.assertFalse(self._counts(line))
        # He may turn the bell on, and a resumed session leaves it on.
        line._membership()["mute_until_dt"] = False
        begun(self.own, "silent", session_epoch="two")
        self.assertTrue(self._counts(line))

    # Only such chats count on the app's icon and on the tab when a page opens.
    def _counts(self, line: Any) -> bool:  # noqa: ANN401
        member = line._membership().with_user(self.director).sudo()
        return member.is_pinned and member.is_unread and not member.mute_until_dt

    def test_a_session_that_vanished_leaves_after_a_day_and_a_seat_never_does(self) -> None:
        long_ago = session_line.now() - own_sessions.GONE_AFTER - timedelta(hours=1)
        (self.line | self.seats_line).write({"heard_at": long_ago})
        self.line._hide_sessions_that_vanished()
        self.assertIn(self.line.chat_id.id, self._listed())
        self.line.chat_id.last_interest_dt = long_ago
        self.assertEqual(self._tells(self.line), (True, False))
        self.line._hide_sessions_that_vanished()
        self.assertEqual(self._listed(), {self.seats_chat.id})
        self.assertFalse(self.seats_line._has_ended())
        # His own word to it was the last sign, so it counts from then.
        self.line.chat_id.last_interest_dt = long_ago + timedelta(minutes=30)
        self._said_something()
        self.assertEqual(self.line._end()["session_ended_at"], str(long_ago + timedelta(minutes=30)))

    def _said_something(self) -> None:
        body = Markup('<div class="lp_formatted"><p>Done.</p></div>')
        about = {"model": "discuss.channel", "res_id": self.line.chat_id.id, "message_type": "comment"}
        self.env["mail.message"].create([about | {"body": body}])

    def test_an_answer_typed_or_written_there_settles_no_question_and_leaves_no_mark_on_it(self) -> None:
        asked = TestDecisions._question_values(subject="Paint it?", choices=YES_NO)  # pyright: ignore[reportPrivateUsage]
        question: Any = records(self.env, Question).with_user(self.seat).create([asked]).sudo()
        before = question.message_ids
        self._hears("turn_complete", assistant_message=f"Q{question.id}: Paint it?")
        for words in ("yes", f"Q{question.id} yes"):
            self._hears("user_message", message=words, typed_by="human")
        self._writes(f"Q{question.id} yes")
        self.assertEqual((question.current_id.id, question.message_ids), (False, before))
        self.assertIn("another seat's question", str(self._shown()))

    def test_what_odoo_writes_about_the_chat_itself_does_not_reach_the_session(self) -> None:
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            self.line.chat_id.with_user(self.director).channel_rename("My own name")
        self.assertIsNone(self._next())


class TestWhoseSession(OwnSessionCase):
    def _connects(self, kind: str) -> tuple[bool, int]:
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.seat, socket.key, socket.session_id = "now", self.own.ids[0], "key", ""
        keys: Any = type(self.env["res.users.apikeys"])

        def with_line(act: Any, said: Event | None = None) -> Any:  # noqa: ANN401
            return socket._act_on_line(self.env(user=self.own.ids[0], su=False), act, said)

        with (
            patch.object(keys, "_check_credentials", return_value=self.own.ids[0]),
            patch.object(socket, "with_line", with_line),
            patch.multiple(SessionSocket, say=DEFAULT, listen=DEFAULT, hand_over=DEFAULT, copy=DEFAULT),
            patch.object(SessionSocket, "hang_up") as hang_up,
        ):
            socket.begin(hello(f"{kind}-session", session_kind=kind))
        lines: Any = records(self.env, SessionLine)
        return hang_up.called, len(lines._of_own_session(self.own.ids[0], f"{kind}-session"))

    def test_only_a_session_the_director_started_gets_a_chat(self) -> None:
        self.assertEqual(self._connects("director"), (False, 1))
        for kind in ("spawned", "unknown"):
            with self.subTest(kind=kind):
                self.assertEqual(self._connects(kind), (True, 0))


class TestTheSharedKey(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.own = person(self.env, "own", OWN)
        self.until = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        self.headers = {"Authorization": f"Bearer {self._key(self.own)}"}

    def _key(self, account: models.BaseModel) -> str:
        keys: Any = self.env["res.users.apikeys"]
        return keys.with_user(account)._generate("launchplane", "invented", self.until)

    def test_it_opens_no_address_but_that_of_the_conversations(self) -> None:
        addresses: Any = self.env["ir.http"]
        rules: list[Any] = [rule for rule in addresses.routing_map().iter_rules() if rule.endpoint.routing["auth"] == "bearer"]
        self.assertLessEqual(OPEN, {rule.rule for rule in rules})
        self.assertGreater(len(rules), len(OPEN) + 10)
        self.env.flush_all()
        for rule in rules:
            if rule.rule in OPEN:
                continue
            path = re.sub(r"<any\(([^,)]+)[^>]*>", r"\1", rule.rule)
            path = re.sub(r"<[^>]+>", "1", path)
            method = next(iter(sorted((rule.methods or {"GET"}) - {"HEAD", "OPTIONS"})))
            with self.subTest(path=path, method=method):
                body: dict[str, Any] = {} if method == "GET" else {"json": {}}
                answer = self.url_open(path, headers=self.headers, method=method, allow_redirects=False, **body)  # pyright: ignore[reportUnknownMemberType]
                self.assertIn(answer.status_code, (401, 403))

    def test_it_reads_no_record(self) -> None:
        for model in ("launchplane.question", "launchplane.product", "discuss.channel", "mail.message", "res.partner"):
            answer = self.url_open(f"/json/2/{model}/search_read", headers=self.headers, json={"domain": [], "fields": ["id"]})  # pyright: ignore[reportUnknownMemberType]
            with self.subTest(model=model):
                self.assertIn(answer.status_code, (401, 403))
                self.assertFalse(self.env[model].with_user(self.own).has_access("read"))  # pyright: ignore[reportUnknownMemberType]

    def test_nobody_signs_in_with_its_account_not_even_with_a_password_or_an_earlier_session(self) -> None:
        self.own["password"] = "fixture-only-password"  # noqa: S105
        self.env.flush_all()

        def signs_in() -> dict[str, Any]:
            asked = {"db": self.env.cr.dbname, "login": "line-own", "password": "fixture-only-password"}
            return self.url_open("/web/session/authenticate", json={"jsonrpc": "2.0", "params": asked}).json()  # pyright: ignore[reportUnknownMemberType]

        self.assertIn("error", signs_in())
        with TestCase.assertRaises(self, AccessDenied):
            account: Any = self.own
            account._sync_authentik_groups(self.own, {}, 1)
        with patch.object(signin, "has_only_a_key", return_value=False):
            self.assertEqual(signs_in()["result"]["uid"], self.own.ids[0])
        answer = self.url_open("/web/session/get_session_info", json={"jsonrpc": "2.0", "params": {}})  # pyright: ignore[reportUnknownMemberType]
        self.assertNotIn("result", answer.json())

    def test_the_door_lets_it_through_only_to_the_conversations(self) -> None:
        def answer(asked: str | None) -> int:
            also = {} if asked is None else {"X-Asked-For": asked}
            return self.url_open("/launchplane/seat", headers=self.headers | also).status_code  # pyright: ignore[reportUnknownMemberType]

        for asked in ("/agent-session/connect", "/seat-files/chat-1-2", "/session-pictures/one/p-1"):
            self.assertEqual(answer(asked), 204)
        for asked in (None, "/decisions", "/people", "/json/2/launchplane.question/create", "/seat-files/person-1-2"):
            with self.subTest(asked=asked):
                self.assertEqual(answer(asked), 403)

    def test_a_copy_refuses_it_everywhere_else_as_the_live_door_does(self) -> None:
        test = {"Authorization": f"Bearer {api_key(self.own, TEST_KEY)}", "X-Forwarded-For": "203.0.113.9"}
        live = {"Connection": "Upgrade", "Upgrade": "websocket"}

        def answer(path: str, method: str = "GET", **more: str) -> tuple[int, str]:
            body: dict[str, Any] = {"json": {}} if method == "POST" else {}
            found = self.url_open(path, headers=test | more, method=method, **body)  # pyright: ignore[reportUnknownMemberType]
            return found.status_code, found.text

        question = "/json/2/launchplane.question"
        for lane in ("testing", "preview"):
            with patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
                for path, method in (
                    ("/decisions", "GET"),
                    ("/lanes", "GET"),
                    ("/seat-files/person-1-2", "GET"),
                    ("/people", "POST"),
                    (f"{question}/create", "POST"),
                    (f"{question}/search_read", "POST"),
                ):
                    with self.subTest(path=path, lane=lane):
                        self.assertIn(answer(path, method)[0], (401, 403))
                for path in ("/running", "/requests", "/web", "/launchplane/seat", "/no-such-page"):
                    with self.subTest(path=path, lane=lane):
                        self.assertEqual(answer(path), (404, json.dumps(seat_refusal())))
                with patch.object(SessionHandler, "open", return_value=http.Response("Let in.")):
                    self.assertEqual(answer("/agent-session/connect", **live)[0], 200)

    def test_it_connects_before_it_has_a_chat_and_speaks_only_in_a_session_that_began(self) -> None:
        live = {"Connection": "Upgrade", "Upgrade": "websocket"}
        with patch.object(SessionHandler, "open", return_value=http.Response("Let in.")):
            self.assertEqual(self.url_open("/agent-session/connect", headers=self.headers | live).status_code, 200)  # pyright: ignore[reportUnknownMemberType]
        lines = {name: begun(self.own, name) for name in ("one", "two")}
        for session, status in (("one", 200), ("never-began", 403)):
            event = {"type": "turn_complete", "session_id": session, "session_epoch": "one", "assistant_message": "Here."}
            body = {"connection": "now", "event": event}
            answer = self.url_open("/agent-session/line", headers=self.headers, json=body)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(answer.status_code, status)
        said = {name: "Here." in str([message.body for message in line.chat_id.message_ids]) for name, line in lines.items()}
        self.assertEqual(said, {"one": True, "two": False})

    def test_it_hands_over_a_picture_only_for_a_session_of_its_own_that_has_just_named_it(self) -> None:
        seat = person(self.env, "seat", "launchplane.group_agent")
        lines = {name: begun(self.own, name) for name in ("one", "two", "gone", "late", "agents")}
        all_lines: Any = records(self.env, SessionLine)
        lines["seats"] = all_lines._open_for(seat)
        lines["seats"]._begin(hello("seats"), "now")
        lines["agents"]["is_an_agents_trial"] = True
        for name, line in lines.items():
            here: dict[str, Any] = {"session_id": name, "session_epoch": "one"}
            line._hear(Event(type="user_message", message="Show me", typed_by="human", **here), "now")
            line._hear(Event(type="picture", picture=f"of-{name}", file_name="a.png", **here), "now")
        lines["gone"]._hear(Event(type="session_end", session_id="gone", session_epoch="one"), "now")
        self.env.flush_all()
        ago = "UPDATE launchplane_session_picture SET create_date = create_date - interval '11 minutes' WHERE name = 'of-late'"
        self.env.cr.execute(ago)  # pyright: ignore[reportUnknownMemberType]
        for address, status in (
            ("seats/of-seats", 404),
            ("one/of-two", 404),
            ("one/never-named", 404),
            ("never-began/of-one", 404),
            ("gone/of-gone", 404),
            ("late/of-late", 404),
            ("agents/of-agents", 404),
            ("one/of-one", 200),
        ):
            with self.subTest(address):
                answer = self.url_open(f"/session-pictures/{address}", data=PNG, headers=self.headers)  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(answer.status_code, status)
        self.env.invalidate_all()
        arrived = {name for name, line in lines.items() if line.chat_id.message_ids.attachment_ids}
        self.assertEqual(arrived, {"one"})

    def test_it_fetches_a_picture_only_by_the_name_its_own_session_was_told(self) -> None:
        line, seat = begun(self.own, "one"), person(self.env, "seat", "launchplane.group_agent")
        picture = uploaded(self.director)
        sends(line, self.director, "Look", picture)
        [told] = re.findall(r"GET /seat-files/(\S+)", line._next_message("now")["text"])

        def answer(name: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
            found = self.url_open(f"/seat-files/{name}", headers=headers or self.headers)  # pyright: ignore[reportUnknownMemberType]
            return found.status_code, found.content if found.ok else b""

        self.env.flush_all()
        self.assertRegex(told, r"^[a-z]+(?:-[0-9]+)+$")
        self.assertEqual(answer(told), (200, PNG))
        for name in (f"chat-{picture.id}", f"chat-{picture.id}-1", f"{told}0", f"person-{picture.id}"):
            with self.subTest(name=name):
                self.assertEqual(answer(name), (404, b"") if name.startswith("chat") else (403, b""))
        self.assertEqual(answer(told, {"Authorization": f"Bearer {self._key(seat)}"}), (404, b""))


class TestOwnSessionsAccount(SessionLineCase):
    def _runs(self, *words: str) -> None:
        options: argparse.Namespace = launchplane_seat.seat_parameters().parse_args(words)
        launchplane_seat.manage_seat(self.env, options)

    def test_the_command_makes_an_account_with_that_one_role_and_can_replace_its_key(self) -> None:
        with TemporaryDirectory() as folder:
            where = Path(folder)
            self._runs("create", "own-sessions", "Own sessions", "--own-sessions", "--key-file", str(where / "own.key"))
            account = self.env["res.users"].search([("login", "=", "own-sessions")])
            self.assertEqual(account["all_group_ids"], self.env.ref(OWN)["all_implied_ids"])
            self.assertEqual(account["group_ids"], self.env.ref(OWN))
            self._runs("rotate", "own-sessions", "--key-file", str(where / "next.key"))
            self.assertNotEqual((where / "own.key").read_text(), (where / "next.key").read_text())
            with TestCase.assertRaises(self, ValueError):
                self._runs("chat", "own-sessions")
            self._runs("disable", "own-sessions")
            self.assertFalse(account["active"])
