from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from lxml import html
from markupsafe import Markup
from odoo import api, fields, http, models
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase
from psycopg2.pool import PoolError
from requests import ConnectionError, HTTPError

from launchplane.secret_scan import SecretScanUnavailable

from .. import seat_updates, session_line, session_socket
from ..decisions import Decision, Question, Turn
from ..headline import headline_of
from ..reports import Product
from ..requests import records
from ..seat_answers import answers_in
from ..seats_tab import SeatsTab
from ..session_line import LEFT_OUT, UNCHECKED, Event, SessionLine, words_typed_in
from ..session_markdown import formatted
from ..session_socket import SessionHandler, SessionSocket
from .test_decisions import TestDecisions, invented_token
from .test_release_reviews import ODOO_DESCRIPTION

YES_NO: list[dict[str, str | bool]] = [
    {"label": "Yes", "outcome": "It happens.", "recommended": True, "reason": "It is ready."},
    {"label": "No", "outcome": "It waits."},
]


def person(env: api.Environment, role: str, *groups: str) -> models.BaseModel:
    group_ids = [group_id for name in groups for group_id in env.ref(name).ids]
    users = env["res.users"].with_context({"no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
    return users.create({"name": role, "login": f"line-{role}", "group_ids": [fields.Command.set(group_ids)]})


def director(env: api.Environment) -> models.BaseModel:
    user = person(env, "director", "base.group_system", "launchplane.group_director")
    parameters: Any = env["ir.config_parameter"].sudo()
    parameters.set_int("launchplane.production_admin", user.ids[0])
    return user


class SessionLineCase(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.seat = person(self.env, "seat", "launchplane.group_agent")
        self.line: Any = records(self.env, SessionLine)._open_for(self.seat)  # pyright: ignore[reportPrivateUsage]
        self._begins("first")

    def _begins(self, session: str, connection: str = "now", **more: Any) -> bool:  # noqa: ANN401
        hello: dict[str, Any] = {"session_epoch": "one", "session_kind": "director", "capabilities": ["reply"]} | more
        return self.line._begin(Event(type="hello", session_id=session, **hello), connection)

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
        return [
            (row["author_id"]["name"], session_line.words_typed_in(row["body"]).strip())
            for row in self.line.chat_id.message_ids[::-1]
        ]

    def _ticked(self) -> str:
        seat: Any = [("channel_id", "=", self.line.chat_id.id), ("partner_id", "=", self.seat["partner_id"].id)]
        return session_line.words_typed_in(self.env["discuss.channel.member"].search(seat)["seen_message_id"]["body"])


class TestSessionLine(SessionLineCase):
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
        self.assertEqual(self._shown(), [("seat", "Typed in the terminal:\nTyped <b>here</b>\ntwice"), ("seat", "All done.")])
        self.assertIsNone(self._next())

    def test_nothing_else_that_starts_a_turn_gets_the_directors_name(self) -> None:
        self._hears("user_message", message="Half-hourly check: look at the queue.")
        self._hears("user_message", message="<new-kind>Something</new-kind>", typed_by="harness")
        self._hears("user_message", message='<cross-session-message from="x">Hi</cross-session-message>', typed_by="peer")
        self.assertEqual({who for who, _text in self._shown()}, {"seat"})
        self._hears("session_end")
        with patch.object(session_line, "is_test_copy", return_value=True):
            self._begins("first", session_kind="spawned")
        self._hears("user_message", message="An agent's trial says it's a person.", typed_by="human")
        self.assertEqual({who for who, _text in self._shown()}, {"seat"})

    def test_a_typed_line_does_not_tick_a_message_that_still_waits(self) -> None:
        self._writes("Still on its way")
        self._hears("user_message", message="Typed meanwhile", typed_by="human")
        self.assertEqual(self._ticked(), "")

    def test_what_stands_above_a_typed_line_is_read_and_the_answer_below_it_is_not(self) -> None:
        member: Any = [("channel_id", "=", self.line.chat_id.id), ("partner_id", "=", self.director["partner_id"].id)]
        reader: Any = self.env["discuss.channel.member"].with_user(self.director).search(member)
        self._hears("user_message", message="Hello", typed_by="human")
        self._hears("turn_complete", assistant_message="First answer.")
        self.assertEqual(reader.message_unread_counter, 1)
        self._hears("user_message", message="Thanks", typed_by="human")
        reader.invalidate_recordset()
        self.assertEqual(reader.message_unread_counter, 0)
        self._hears("turn_complete", assistant_message="Second answer.")
        reader.invalidate_recordset()
        self.assertEqual(reader.message_unread_counter, 1)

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

    def test_what_waited_for_one_session_is_not_handed_to_another(self) -> None:
        self._writes("Stop the release")
        self.assertTrue(self._begins("first", "after a restart", session_epoch="two"))
        self.assertEqual(self.line._next_message("after a restart")["text"], "Stop the release")
        self.line.heard_at = session_line.now() - timedelta(minutes=3)
        self.assertTrue(self._begins("second"))
        self.assertIsNone(self._next())
        self.assertIn("“Stop the release” may not have reached the session it was for.", self._shown()[-1][1])

    def test_what_is_written_while_nobody_is_there_goes_to_whoever_comes_next(self) -> None:
        self._hears("session_end")
        self._writes("Good morning")
        self.assertTrue(self._begins("second"))
        self.assertEqual(self._next(), "Good morning")
        self.line.heard_at = session_line.now() - timedelta(minutes=3)
        self._writes("Is anybody there?")
        self.assertTrue(self._begins("third"))
        self.assertEqual(self._next(), "Is anybody there?")
        self.assertIn("“Good morning” may not have reached", self._shown()[-1][1])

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

    def test_a_numbered_line_sent_again_shows_once_until_the_client_starts_anew(self) -> None:
        def says(number: int, epoch: str = "one", stream: str = "run-1") -> bool:
            self._begins("first", session_epoch=epoch, event_stream=stream)
            event: dict[str, Any] = {"assistant_message": f"{stream} says {number}", "event_seq": number}
            return self.line._hear(Event(type="turn_complete", session_id="first", session_epoch=epoch, **event), "now")

        self.assertEqual([says(3), says(3), says(7), says(5, epoch="after-clear"), says(8, epoch="after-clear")], [True] * 5)
        self.assertTrue(says(1, epoch="new", stream="run-2"))
        took_over = "Another run took over this conversation."
        self.assertEqual(
            [text for _, text in self._shown()],
            [took_over, "run-1 says 3", "run-1 says 7", "run-1 says 8", took_over, "run-2 says 1"],
        )
        stale = Event(type="turn_complete", session_id="first", session_epoch="one", assistant_message="Late", event_seq=9)
        self.assertFalse(self.line._hear(stale, "now"))
        self.assertFalse(self.line._say_it_was_not_copied(stale))
        self.assertTrue(says(2, epoch="new", stream="run-2"))
        self.assertEqual(self._shown()[-1][1], "run-2 says 2")

    def test_an_earlier_connection_still_adds_its_last_lines_but_cannot_end_the_newer_one(self) -> None:
        self._begins("first", "newer")
        self._hears("user_message", message="Sent just before the cut")
        self._hears("session_end")
        self._hears("user_message", "newer", epoch="earlier", message="Too late")
        self.assertEqual([text for _, text in self._shown()], ["Typed in the terminal:\nSent just before the cut"])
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

    def test_a_finished_answer_keeps_its_shape_and_can_neither_run_nor_load_anything(self) -> None:
        self._hears(
            "turn_complete",
            assistant_message="# Done\n\n- **Both** sites\n\n| Site | State |\n| --- | --- |\n| Shop | up |\n\n> Your words",
        )
        page = html.fragment_fromstring(str(self.line.chat_id.message_ids[0]["body"]))
        found = [page.findtext(f".//{tag}") for tag in ("h1", "li/strong", "th", "td", "div[@class='lp_quote']/p")]
        self.assertEqual(found, ["Done", "Both", "Site", "Shop", "Your words"])
        self.assertIsNone(page.find(".//*[@data-o-mail-quote]"))
        for told in (
            "<script>run()</script>",
            "<img src='https://example.com/a.png' onerror='run()'>",
            "![a](https://example.com/a.png)",
            "[a](javascript:run())",
            "<iframe src='https://example.com'></iframe>",
            '[a](https://example.com "\' onmouseover=run()")',
        ):
            with self.subTest(told=told):
                self._hears("turn_complete", assistant_message=told)
                page = html.fragment_fromstring(str(self.line.chat_id.message_ids[0]["body"]))
                self.assertFalse(page.xpath("//script | //img | //iframe | //style | //@*[starts-with(name(), 'on')] | //@src"))
                self.assertFalse(page.xpath("//a[not(starts-with(@href, 'https://'))]"))

    def test_only_a_whole_address_becomes_a_link(self) -> None:
        self._hears("turn_complete", assistant_message="See https://example.com/a, [the file](/work/a.py) and README.md.")
        page = html.fragment_fromstring(str(self.line.chat_id.message_ids[0]["body"]))
        self.assertEqual(page.xpath("//a/@href"), ["https://example.com/a"])
        self.assertEqual(self._shown()[-1][1], "See https://example.com/a, the file and README.md.")

    def test_other_chats_are_left_alone(self) -> None:
        other: Any = self.env["discuss.channel"].create([{"name": "Other", "channel_type": "group"}])
        other.message_post(body="", message_type="comment", attachments=[("a.txt", b"a")])
        self.assertEqual(len(other.message_ids.attachment_ids), 1)


class TestSeatAnswers(TransactionCase):
    def _reads(self, text: str, choices: dict[int, list[str]], counted: dict[int, str], problems: dict[int, str]) -> None:
        with self.subTest(text=text):
            answers = answers_in(text, choices)
            self.assertEqual({each.question: each.label for each in answers if not each.problem}, counted)
            self.assertEqual({each.question: each.problem for each in answers if each.problem}, problems)

    def test_numbered_answers_count_and_other_words_beside_them_stop_the_whole_line(self) -> None:
        choices = {1: ["Yes", "No"], 2: ["Ship it", "Wait 2 weeks"], 3: ["Yes, both", "No"], 5: ["-5", "5"], 2001: ["Yes", "No"]}
        cases: dict[str, tuple[dict[int, str], dict[int, str]]] = {
            "Q1 yes Q2 wait 2 weeks": ({1: "Yes", 2: "Wait 2 weeks"}, {}),
            "q1. Yes, and Q2: ship it.": ({1: "Yes", 2: "Ship it"}, {}),
            "Q3 yes, both": ({3: "Yes, both"}, {}),
            "Q5 -5": ({5: "-5"}, {}),
            "2001 no": ({2001: "No"}, {}),
            "Q1 yes Q4 yes": ({1: "Yes"}, {4: "unknown"}),
            "Q1 yes Q1 no Q2 ship it": ({2: "Ship it"}, {1: "twice"}),
            "Q1 yes Q2 not sure": ({}, {1: "unclear"}),
            "Q1 yes Q2 ship it, wait, swap those": ({}, {1: "unclear", 2: "unclear"}),
            "Q1 yes, but only for a week": ({}, {1: "unclear"}),
            "Q1 maybe, Q2 ship it": ({}, {2: "unclear"}),
            "Q1 yes, Q4 yes, wait": ({}, {1: "unclear"}),
            "Q4 yes Q4 no": ({}, {4: "unknown"}),
            "Q3 yes": ({}, {}),
            "yes": ({}, {}),
            "Not yet, right? haha": ({}, {}),
            "Q1 yes?": ({}, {}),
            "Q1 yesterday": ({}, {}),
        }
        for text, (counted, problems) in cases.items():
            self._reads(text, choices, counted, problems)

    def test_answering_the_points_of_a_seats_own_list_settles_no_question_with_the_same_small_number(self) -> None:
        choices = {number: ["Yes", "No"] for number in (1, 2, 5, 12, 2001)}
        for text in ("1 yes 2 yes", "1 yes 2 can you open them in Finder?", "2 yes", "1 yes", "5. yes", "12 no", "#5 yes"):
            self._reads(text, choices, {}, {})
        self._reads("2001 yes 5 yes", choices, {2001: "Yes"}, {5: "short"})
        self._reads("Q5 yes, 2001 no", choices, {5: "Yes", 2001: "No"}, {})

    def test_a_number_never_means_a_question_it_only_ends(self) -> None:
        for text in ("Q789 yes", "789 yes"):
            self._reads(text, {1789: ["Yes", "No"]}, {}, {789: "unknown"})


class TestQuestionLinks(SessionLineCase):
    def _asks(self, seat: models.BaseModel | None = None) -> Question:
        asked = TestDecisions._question_values(subject="Paint it?", choices=YES_NO)  # pyright: ignore[reportPrivateUsage]
        return records(self.env, Question).with_user(seat or self.seat).create([asked])

    def _found(self, question: Question, reader: models.BaseModel | None = None) -> Any:  # noqa: ANN401
        who = reader or self.director
        with TestDecisions._session(who.ids[0]):  # pyright: ignore[reportPrivateUsage]
            return question.with_user(who).find_in_chat()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def test_a_questions_number_leads_to_it_except_in_code_a_link_or_an_unknown_one(self) -> None:
        number = self._asks().ids[0]
        answer = f"**Q{number}: Paint it?** See `Q{number}`, [Q{number}](https://example.com/1) and Q999999."
        self._hears("turn_complete", assistant_message=answer)
        body = str(self.line.chat_id.message_ids[0].body)
        self.assertEqual(body.count(f'/{number}"'), 1)
        self.assertIn(f"<code>Q{number}</code>", body)
        self.assertNotIn('/999999"', body)

    def test_a_question_leads_to_the_first_line_that_names_it_or_else_to_where_the_chat_was(self) -> None:
        self._hears("user_message", message="What's next?", typed_by="human")
        self._hears("turn_complete", assistant_message="I look into it now.")
        before = self.line.chat_id.message_ids[0].id
        named, unnamed = self._asks(), self._asks()
        self.env.cr.execute("UPDATE launchplane_question SET create_date = now()::timestamp + '2 seconds'::interval")  # pyright: ignore[reportUnknownMemberType]
        self.env.cr.execute("UPDATE mail_message SET date = now()::timestamp WHERE id = %s", (before,))  # pyright: ignore[reportUnknownMemberType]
        number = named.ids[0]
        self._hears("turn_complete", assistant_message=f"Part AQ{number}B, Q{number}0 and [this](https://example.com/Q{number}).")
        self._hears("turn_complete", assistant_message=f"Q{number}: Should I paint it?")
        after = self.line.chat_id.message_ids[0].id
        later = "UPDATE mail_message SET date = now()::timestamp + '3 seconds'::interval WHERE id IN %s"
        self.env.cr.execute(later, ((after - 1, after),))  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(self._found(named)["message"], after)
        self.assertEqual(self._found(unnamed), {"chat": self.line.chat_id.id, "message": before})

    def test_nobody_else_learns_where_a_question_stands_and_one_without_a_chat_has_no_place(self) -> None:
        self.assertFalse(self._found(self._asks(), self.seat))
        self.assertFalse(self._found(self._asks(), person(self.env, "colleague", "base.group_system", "launchplane.group_director")))
        self.assertFalse(self._found(self._asks(person(self.env, "other", "launchplane.group_agent"))))


class TestSeatUpdates(SessionLineCase):
    def _updates(self, *loaded: int) -> dict[str, Any]:
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            return self.line.chat_id.with_user(self.director).seat_updates(loaded=loaded or (0, 2**31 - 1))

    def _folded(self) -> list[str]:
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            chat = self.line.chat_id.with_user(self.director)
            return [update["headline"] for update in chat.seat_updates_among(chat.sudo().message_ids.ids)]

    def _reader(self) -> Any:  # noqa: ANN401
        mine: Any = [("channel_id", "=", self.line.chat_id.id), ("partner_id", "=", self.director["partner_id"].id)]
        member: Any = self.env["discuss.channel.member"].with_user(self.director).search(mine)
        member.invalidate_recordset()
        return member

    def _turn(self, answer: str, *prompts: str | None, **more: Any) -> None:  # noqa: ANN401
        for typed_by in prompts:
            self._hears("user_message", message="Go on", **({"typed_by": typed_by} if typed_by else {}))
        self._hears("turn_complete", assistant_message=answer, **more)

    def test_what_nobody_asked_for_folds_and_marks_nothing_unread_while_an_answer_to_the_director_stays(self) -> None:
        self._turn("**An answer to you.**", "human")
        self._turn("The first news after it.", "unknown")
        self.assertEqual((self._folded(), self._reader().message_unread_counter), ([], 2))
        self.assertNotIn("Go on", str([text for who, text in self._shown() if who == "seat"]))
        self._turn("The job has ended well.", "unknown")
        self.assertEqual((self._folded(), self._reader().message_unread_counter), (["The job has ended well."], 2))
        self._writes("Thanks")
        self._answers()
        self._turn("You're welcome, always.")
        self.assertEqual((len(self._folded()), self._reader().message_unread_counter), (1, 1))

    def test_who_started_a_turn_decides_and_the_director_joining_it_makes_it_his(self) -> None:
        for prompts, stays in (
            (["human"], True),
            (["unknown", "human"], True),
            (["human", "unknown"], True),
            ([None], True),
            (["unknown"], False),
            ([], False),
        ):
            with self.subTest(prompts=prompts):
                self.line.owes_a_result = False
                before = len(self._folded())
                self._turn("**Something happened just now.**", *prompts)
                self.assertEqual(len(self._folded()) == before, stays)

    def test_a_check_without_news_is_quiet_and_does_not_take_the_place_of_the_promised_result(self) -> None:
        self._turn("I tell you when it's done.", "human")
        self._turn("All sites are healthy.")
        self._turn("**The release is out.**", "unknown")
        self._turn("**One site is down.** I look.")
        self.assertEqual((self._folded(), self._updates()["quiet"]), (["One site is down."], 0))
        for _check in range(60):
            self._turn("All sites are healthy.")
        found = self._updates()
        self.assertEqual((self._folded(), found["unseen"], found["quiet"]), (["One site is down."], 1, 60))

    def test_an_answer_to_the_director_never_folds_while_the_connection_changes(self) -> None:
        self._writes("Is it done?")
        sent = self.line._next_message("now")["command_id"]
        self.assertTrue(self._begins("first", "again"))
        self._turn("It's done since noon.")
        self._hears("command_ack", command_id=sent)
        self._turn("And it stays that way.")
        self.assertEqual(self._folded(), [])
        self.line.owes_a_result = False
        self._hears("user_message", message="Go", typed_by="human")
        self.assertTrue(self._begins("first", "again", session_epoch="two"))
        self._hears("turn_complete", epoch="two", assistant_message="I went there already.")
        self.assertEqual(self._folded(), [])

    def test_another_session_owes_nothing_from_the_one_before(self) -> None:
        self._turn("I tell you when it's done.", "human")
        self._hears("user_message", message="Go", typed_by="human")
        self._hears("session_end")
        self.assertTrue(self._begins("second"))
        self.assertEqual((self.line.turn_started_by, self.line.owes_a_result), (False, False))

    def test_a_question_in_a_folded_answer_is_not_settled_by_a_plain_choice(self) -> None:
        asked = TestDecisions._question_values(subject="Paint it?", choices=YES_NO)  # pyright: ignore[reportPrivateUsage]
        questions: Any = records(self.env, Question).with_user(self.seat).create([asked, asked])
        seen, folded = questions
        self._turn(f"Q{seen.id}: Should I paint it?", "human")
        self.line.owes_a_result = False
        self._turn(f"Q{folded.id}: Should I paint it too?", "unknown")
        self._hears("user_message", message="yes", typed_by="human")
        self.assertEqual(questions.sudo().mapped("answer"), [False, False])

    def _knows_the_sign(self) -> None:
        self.assertTrue(self._begins("first", client_features=["routine"]))

    def _last(self) -> tuple[str, bool]:
        newest = self.line.chat_id.message_ids[:1]
        return words_typed_in(newest.body).strip(), str(newest.body).startswith(seat_updates.FOLDED)

    def test_with_the_sign_an_end_folds_and_without_it_every_end_stays_in_full(self) -> None:
        self._knows_the_sign()
        for prompts in (["unknown"], []):
            with self.subTest(prompts=prompts):
                before = self._reader().message_unread_counter
                self._turn("Routine: all sites are healthy.", *prompts, is_by_nobody=True)
                self.assertEqual((self._last(), self._reader().message_unread_counter), (("all sites are healthy.", True), before))
                self._turn("All sites are healthy.", *prompts, is_by_nobody=True)
                self.assertEqual(
                    (self._last(), self._reader().message_unread_counter), (("All sites are healthy.", False), before + 1)
                )

    def test_without_proof_that_nobody_took_part_the_sign_never_folds(self) -> None:
        self._knows_the_sign()
        for prompts in (["human"], ["unknown"], []):
            with self.subTest(prompts=prompts):
                self._turn("Routine: it's done.", *prompts)
                self.assertEqual(self._last(), ("Routine: it's done.", False))

    def test_the_sign_never_folds_where_launchplane_knows_that_the_director_took_part(self) -> None:
        self._knows_the_sign()
        for prompts in (["human"], ["unknown", "human"], ["human", "unknown"]):
            with self.subTest(prompts=prompts):
                self._turn("Routine: it's done.", *prompts, is_by_nobody=True)
                self.assertFalse(self._last()[1])
        self._writes("And now?")
        self._turn("Routine: nothing new.", is_by_nobody=True)
        self.assertFalse(self._last()[1])
        self._answers()
        self._turn("Routine: still nothing.", "unknown", is_by_nobody=True)
        self.assertFalse(self._last()[1])

    def test_a_question_after_the_sign_is_still_the_one_last_asked(self) -> None:
        self._knows_the_sign()
        asked = TestDecisions._question_values(subject="Paint it?", choices=YES_NO)  # pyright: ignore[reportPrivateUsage]
        question: Any = records(self.env, Question).with_user(self.seat).create([asked])
        self._turn(f"Routine: Q{question.id}: Should I paint it?", "human")
        self._hears("user_message", message="yes", typed_by="human")
        self.assertEqual(question.sudo().answer, "Yes")

    def test_an_older_program_that_takes_over_still_owes_the_promised_result(self) -> None:
        self._knows_the_sign()
        self._turn("I tell you when it's done.", "human")
        self._turn("Routine: all is well.", is_by_nobody=True)
        self.assertTrue(self._begins("first"))
        self._turn("**The release is out.**", "unknown")
        self.assertFalse(self._last()[1])

    def test_the_sign_counts_in_bold_too_and_only_at_the_start(self) -> None:
        self._knows_the_sign()
        for said, shown in (
            ("**Routine:** all is well.", ("all is well.", True)),
            ("**Routine: all is well.** Nothing else.", ("all is well. Nothing else.", True)),
            ("routine: all is well.", ("all is well.", True)),
            ("The routine: all is well.", ("The routine: all is well.", False)),
            ("routine:daily", ("routine:daily", False)),
            ("Routine:", ("Routine:", False)),
        ):
            with self.subTest(said):
                self._turn(said, "unknown", is_by_nobody=True)
                self.assertEqual(self._last(), shown)

    def test_a_program_that_does_not_know_the_sign_keeps_the_older_way(self) -> None:
        self._knows_the_sign()
        self.assertTrue(self._begins("first", session_epoch="two"))
        self._hears("turn_complete", epoch="two", assistant_message="**One job has ended.** It went well.")
        self.assertTrue(self._last()[1])

    def test_a_line_launchplane_sent_for_somebody_else_never_counts_as_the_directors(self) -> None:
        self._hears("command_ack", command_id="person-5-1")
        self._turn("I answered the person there.")
        self.assertEqual(self._folded(), ["I answered the person there."])

    def test_updates_are_new_until_the_list_was_open_and_only_for_the_director(self) -> None:
        self._turn("The first job has ended.", "unknown")
        self._turn("The second job has ended.", "unknown")
        newest = self._updates()["news"][0]["id"]
        self.assertEqual([update["is_new"] for update in self._updates()["news"]], [True, True])
        chat = self.line.chat_id.with_user(self.director)
        chat.see_seat_updates([newest])
        self.assertTrue(self._updates()["news"][0]["is_new"])
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            chat.see_seat_updates([newest])
        self._turn("The third job has ended.", "unknown")
        self.assertEqual([update["is_new"] for update in self._updates()["news"]], [True, False, True])
        theirs = self.line.chat_id.with_user(self.seat)
        self.assertEqual((theirs.seat_updates()["news"], theirs.seat_updates_among([newest])), ([], []))
        colleague = person(self.env, "colleague", "base.group_system", "launchplane.group_director")
        with TestDecisions._session(colleague.ids[0]):  # pyright: ignore[reportPrivateUsage]
            theirs = self.line.chat_id.with_user(colleague)
            self.assertEqual((theirs.seat_updates()["news"], theirs.read_seat_update(newest)), ([], ""))
            self.assertEqual(theirs.seat_updates_among([newest]), [])

    def test_the_page_gets_only_the_unread_updates_among_what_it_has_loaded(self) -> None:
        self._turn("The first job has ended.", "unknown")
        update = self.line.chat_id.message_ids[:1]
        values = {name: update[name].id for name in ("author_id", "subtype_id")} | {
            "model": "discuss.channel",
            "res_id": update.res_id,
        }
        many = update.create([values | {"body": update.body, "message_type": "notification"} for _number in range(3000)])
        self._turn("You're welcome, always.", "human")
        found = self._updates(many[2000].id, many[2049].id)
        self.assertEqual(sorted(found["unread"]), many[2000:2050].ids)
        self.assertEqual((found["news"], found["unseen"]), ([], 0))

    def test_the_card_starts_anew_with_what_is_said_and_each_older_update_stays_unread_until_it_was_opened(self) -> None:
        for job in ("first", "second"):
            self._turn(f"The {job} job has ended.", "unknown")
        first, second = (update["id"] for update in reversed(self._updates()["news"]))
        self._turn("All sites are healthy.")
        self._turn("You're welcome, always.", "human")
        self.line.owes_a_result = False
        found = self._updates()
        self.assertEqual((found["news"], found["unseen"], sorted(found["unread"])), ([], 0, [first, second]))
        self._turn("All sites are healthy.")
        self._turn("The third job has ended.", "unknown")
        self._turn("All sites are healthy.")
        found = self._updates()
        self.assertEqual([update["headline"] for update in found["news"]], ["The third job has ended."])
        self.assertEqual((found["unseen"], found["quiet"]), (1, 2))
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            chat = self.line.chat_id.with_user(self.director)
            chat.see_seat_updates([second, found["news"][0]["id"]])
            among = [(update["headline"], update["is_new"]) for update in chat.seat_updates_among([second, first])]
        self.assertEqual(among, [("The first job has ended.", True), ("The second job has ended.", False)])
        self.assertEqual((self._updates()["unread"], self._updates()["unseen"]), ([first], 0))

    def test_a_seat_works_from_what_starts_a_turn_until_its_answer(self) -> None:
        self.assertFalse(self._updates()["works"])
        self._hears("user_message", message="Go", typed_by="unknown")
        self.assertTrue(self._updates()["works"])
        self.line.heard_at = session_line.now() - timedelta(minutes=3)
        self.assertFalse(self._updates()["works"])
        self.line.heard_at = session_line.now()
        self._hears("turn_complete", assistant_message="It's done now.")
        self.assertFalse(self._updates()["works"])


class TestHeadline(TestCase):
    def test_a_headline_is_what_opens_in_bold_or_else_the_first_sentence(self) -> None:
        for answer, headline in {
            "**The bot is live on your Mac.** It made a backup first.": "The bot is live on your Mac.",
            "**Done.** The bot is live. More follows.": "Done. The bot is live.",
            "## Three things are ready\n\nThe first one.": "Three things are ready",
            "- **Seats page:** it's up at v1.2.3 now. Try it.": "Seats page: it's up at v1.2.3 now.",
            "I looked at **both** files. They match.": "I looked at both files.",
            "word " * 40: "word " * 17 + "word…",
            "`uv sync` ran": "uv sync ran",
        }.items():
            with self.subTest(answer=answer):
                self.assertEqual(headline_of(formatted(answer)), headline)


class TestSeatsTab(SessionLineCase):
    def test_seats_are_listed_by_themselves_and_not_among_the_chats_with_people(self) -> None:
        friend = person(self.env, "friend", "base.group_user")
        channels: Any = self.env["discuss.channel"].with_user(self.director)
        seats, people = self.line.chat_id, channels._get_or_create_chat([friend["partner_id"].id])
        menu: Any = SeatsTab()

        def listed(tab: str, reader: Any = self.director) -> set[int]:  # noqa: ANN401
            with patch.object(SeatsTab, "env", channels.with_user(reader).env, create=True):
                found = channels.sudo().search(menu._get_menu_tab_domain(tab))
            return {*found.ids} & {*seats.ids, *people.ids}

        self.assertEqual(listed("launchplane_seats"), {*seats.ids})
        self.assertEqual(listed("chat"), {*people.ids})
        # A chat is pinned for the other side once something is written in it.
        self._writes("Hello")
        self.assertEqual((listed("launchplane_seats", self.seat), listed("chat", self.seat)), (set(), {*seats.ids}))


class TestTypedAnswers(SessionLineCase):
    def _asks(self, subject: str, seat: models.BaseModel | None = None, **values: object) -> int:
        asked = TestDecisions._question_values(**({"subject": subject, "choices": YES_NO} | values))  # pyright: ignore[reportPrivateUsage]
        return records(self.env, Question).with_user(seat or self.seat).create([asked]).ids[0]

    def _answers_to(self, *numbers: int) -> list[object]:
        return [records(self.env, Question).sudo().browse(number)["answer"] or None for number in numbers]

    def test_a_numbered_answer_typed_in_the_terminal_counts_at_once_and_shows_its_words(self) -> None:
        paint, sell, move = self._asks("Paint it?"), self._asks("Sell it?"), self._asks("Move it?")
        words = f"q{paint} yes, Q{sell} no"
        self._hears("user_message", message=words, typed_by="human")
        self.assertEqual(self._answers_to(paint, sell, move), ["Yes", "No", None])
        question = records(self.env, Question).browse(paint).with_user(self.director)
        self.assertEqual((question["current_id"]["turn_id"]["text"], question["current_id"]["confirmed_by"]), (words, self.director))
        self.assertIn("Answered in the terminal: Yes", session_line.words_typed_in(question["conversation"]))
        self.assertIn(words, session_line.words_typed_in(question["conversation"]))
        [_line, (author, shown)] = self._shown()
        self.assertEqual(author, "seat")
        self.assertIn(f"Settled in the terminal: Q{paint}, Yes. Change answer", shown)

    def test_a_line_that_does_not_say_a_person_typed_it_answers_nothing(self) -> None:
        paint = self._asks("Paint it?")
        for more in ({}, {"typed_by": "unknown"}, {"typed_by": "a new kind"}):
            with self.subTest(**more):
                self._says(f"Q{paint}: Should I paint it?")
                self._hears("user_message", message=f"Q{paint} yes", **more)
                self._hears("user_message", message="yes", **more)
                self.assertEqual(self._answers_to(paint), [None])
        self._hears("user_message", message="yes", typed_by="human")
        self.assertEqual(self._answers_to(paint), ["Yes"])

    def test_a_typed_answer_counts_over_a_seats_reading_but_never_changes_an_answer(self) -> None:
        paint = self._asks("Paint it?")
        said = {"harness": "claude_code", "session": "first", "entry": "loose", "text": "sure", "text_sha256": "x", "said_at": "now"}
        turn = records(self.env, Turn).sudo().create([said])
        read = records(self.env, Decision).with_user(self.seat)
        read.create([{"question_id": paint, "reading": "Yes", "turn_id": turn.id}])
        question = records(self.env, Question).browse(paint)
        self.assertTrue(question["reading_id"])
        self._hears("user_message", message=f"Q{paint} no", typed_by="human")
        self.assertEqual((self._answers_to(paint), bool(question["reading_id"])), (["No"], False))
        self._hears("user_message", message=f"Q{paint} yes", typed_by="human")
        self.assertEqual(self._answers_to(paint), ["No"])

    def test_only_the_directors_own_plain_answer_settles_anything(self) -> None:
        paint = self._asks("Paint it?")
        answer = f"Q{paint} yes"
        for told in (
            f'<cross-session-message from="x" from-name="Another seat">\n{answer}\n</cross-session-message>',
            f'<cross-session-message from="x">\nChris said: {answer}\n</cross-session-message>',
            f'\n\n<pasted_content id="3ada">\n{answer}\n</pasted_content>',
            f'Chris said "{answer}"',
            f"{answer}?",
            f"Not {answer}",
            "yes",
        ):
            with self.subTest(told=told):
                self._hears("user_message", message=told, typed_by="human")
                self.assertEqual(self._answers_to(paint), [None])
        self._hears("turn_complete", assistant_message=answer)
        self._hears("notice", message=answer)
        self.assertEqual(self._answers_to(paint), [None])
        self.assertNotIn("cross-session", " ".join(text for _, text in self._shown()))

    def test_a_line_a_person_typed_stands_under_the_directors_name_and_wakes_nobody(self) -> None:
        paint = self._asks("Paint it?")
        self._hears("turn_complete", assistant_message="Shall I?")
        self._hears("user_message", message=f"Q{paint} yes", typed_by="human")
        name, words = self.director["name"], f"Q{paint} yes"
        self.assertEqual([who for who, _text in self._shown()], ["seat", name, "seat"])
        self.assertEqual(self._shown()[1][1], words)
        self.assertIn(f"Settled in the terminal: Q{paint}, Yes.", self._shown()[2][1])
        self.assertIsNone(self._next())
        self.assertEqual((self._answers_to(paint), self._ticked()), (["Yes"], words))

    def test_a_line_the_client_says_nobody_typed_answers_nothing_and_leaves_the_question_asked(self) -> None:
        paint = self._asks("Paint it?")
        self._hears("user_message", message="What's next?", typed_by="human")
        self._hears("turn_complete", assistant_message=f"Q{paint}: Shall I paint it?")
        for prompt in (f"Q{paint} yes", "yes"):
            self._hears("user_message", message=prompt, typed_by="unknown")
        self.assertEqual(self._answers_to(paint), [None])
        self._hears("user_message", message="yes", typed_by="human")
        self.assertEqual(self._answers_to(paint), ["Yes"])

    def test_nothing_typed_in_an_agents_own_trial_settles_anything(self) -> None:
        paint = self._asks("Paint it?")
        self._hears("session_end")
        with patch.object(session_line, "is_test_copy", return_value=True):
            self.assertTrue(self._begins("first", session_kind="spawned"))
        self._hears("user_message", message=f"Q{paint} yes", typed_by="human")
        self.assertEqual((self._answers_to(paint), self._shown()), ([None], [("seat", f"Typed in the terminal:\nQ{paint} yes")]))

    def test_an_answer_that_cannot_count_says_why_there_and_on_its_question_and_the_others_count(self) -> None:
        paint, sell, move = self._asks("Paint it?"), self._asks("Sell it?"), self._asks("Move it?")
        other = self._asks("Keep it?", person(self.env, "other", "launchplane.group_agent"))
        self._hears("user_message", message=f"Q{sell} yes", typed_by="human")
        records(self.env, Question).browse(move).with_user(self.seat).withdraw("It moved by itself.")
        self._hears("user_message", message=f"Q{paint} yes, Q{sell} no, Q{move} yes, Q{other} yes", typed_by="human")
        self.assertEqual(self._answers_to(paint, sell, move, other), ["Yes", "Yes", None, None])
        told = self._shown()[-1][1]
        reasons = {sell: "it already has an answer", move: "it was withdrawn", other: "it's another seat's question"}
        for number, why in reasons.items():
            with self.subTest(why=why):
                self.assertIn(f"Q{number} didn't count: {why}.", told)
                question = records(self.env, Question).browse(number).with_user(self.director)
                self.assertIn(f"It didn't count: {why}.", session_line.words_typed_in(question["conversation"]))

    def test_a_typed_answer_replaces_an_older_decision_unless_its_choice_keeps_it(self) -> None:
        choices = [YES_NO[0], YES_NO[1] | {"keeps": True}]
        for typed, effect, in_force in (("yes", "It replaces “Yes”.", False), ("no", "“Yes” stays.", True)):
            with self.subTest(typed=typed):
                older = self._asks("Sell it?")
                self._hears("user_message", message=f"Q{older} yes", typed_by="human")
                decided = records(self.env, Question).browse(older)["current_id"]
                newer = self._asks("Sell it after all?", choices=choices, replaces_id=decided.id, replaces_why="The buyer left.")
                self._hears("user_message", message=f"Q{newer} {typed}", typed_by="human")
                self.assertIn(effect, self._shown()[-1][1])
                self.assertEqual(not records(self.env, Question).browse(older)["replaced_by_id"], in_force)

    def _says(self, *answers: str) -> None:
        for answer in answers:
            self._hears("turn_complete", assistant_message=answer)

    def test_a_plain_choice_answers_the_question_just_asked_through_ten_quiet_answers_and_a_reconnect(self) -> None:
        forms = {
            "a colon": "Q%s: Should I paint it?",
            "the usual form": "Ready.\n\n**Q%s. Should I paint it?**\n\nI recommend yes.",
            "a link": "**[Q%s](https://example.com/1): Should v3.5 go out?**",
        }
        for name, ask in forms.items():
            with self.subTest(form=name):
                paint = self._asks("Paint it?")
                self._hears("user_message", message="What's next?", typed_by="human")
                self._says(ask % paint)
                for check in range(10):
                    self._hears(
                        "user_message",
                        message='<cross-session-message from="x">\nIt is done.\n</cross-session-message>',
                        typed_by="unknown",
                    )
                    self._says(f"Check {check}: all is well. Q{paint} is still open.")
                self.assertTrue(self._begins("first", connection="again"))
                self._hears("user_message", connection="again", message="Yes.", typed_by="human")
                self.assertTrue(self._begins("first"))
                self.assertEqual(self._answers_to(paint), ["Yes"])
                self.assertIn(f"Settled in the terminal: Q{paint}, Yes.", self._shown()[-1][1])

    def test_a_plain_choice_settles_nothing_when_it_could_mean_something_else(self) -> None:
        paint, sell = self._asks("Paint it?"), self._asks("Sell it?")
        ask = f"Q{paint}: Should I paint it?"
        cases: dict[str, tuple[list[str], str]] = {
            "a question beside an open one": ([f"The bars are ready, do they look right? Q{paint} is still open."], "yes"),
            "a question after an open one": ([f"Still open: Q{paint}. Do the bars look right?"], "yes"),
            "a question about an open one": ([f"Shall I drop Q{paint}?"], "yes"),
            "a link beside an open one": ([f"Q{paint}: https://example.com/build?id=42\nDo the bars look right?"], "yes"),
            "a quoted question": ([f"> {ask}\n\nThat went out this morning."], "yes"),
            "a report": ([f"Q{paint} is still open."], "yes"),
            "two questions": ([f"{ask} Q{sell}: Should I sell it?"], "yes"),
            "two on one line": ([f"**{ask}** **Q{sell}: Sell it.**"], "yes"),
            "two in one": ([f"Yes to both Q{paint} and Q{sell}?"], "yes"),
            "another question in the same answer": ([f"{ask} And do the bars look right?"], "yes"),
            "another question later": ([ask, "Do the bars look right?"], "yes"),
            "more words": ([ask], "yes, but wait"),
            "a question back": ([ask], "yes?"),
        }
        for name, (answers, words) in cases.items():
            with self.subTest(name):
                self._says(*answers)
                self._hears("user_message", message=words, typed_by="human")
                self.assertEqual(self._answers_to(paint, sell), [None, None])
        between: dict[str, Callable[[], object]] = {
            "typed": lambda: self._hears("user_message", message="Wait a moment.", typed_by="human"),
            "written in the chat": lambda: self._writes("And the fence?"),
            "waiting in the terminal": lambda: self._hears("notice", message="Waiting for permission."),
            "a lost line": lambda: self.line._say_it_was_not_copied(
                Event(type="user_message", session_id="first", session_epoch="one")
            ),
            "a new session": lambda: (self._hears("session_end"), self._begins("first")),
        }
        for name, happens in between.items():
            with self.subTest(name):
                self._says(ask)
                happens()
                self._hears("user_message", message="yes", typed_by="human")
                self.assertEqual(self._answers_to(paint), [None])

    def test_a_question_put_without_a_question_mark_takes_the_place_of_the_one_before(self) -> None:
        paint, sell, keep = self._asks("Paint it?"), self._asks("Sell it?"), self._asks("Keep a month of backups.")
        self._hears("user_message", message=f"Q{sell} yes", typed_by="human")
        self._says(f"Q{paint}: Should I paint it?", f"**Q{keep}: Keep a month of backups.**", f"Q{sell}: answered.")
        self._hears("user_message", message="yes", typed_by="human")
        self.assertEqual(self._answers_to(paint, keep), [None, "Yes"])

    def test_a_numbered_answer_written_in_the_chat_counts_and_still_reaches_the_session(self) -> None:
        paint, sell = self._asks("Paint it?"), self._asks("Sell it?")
        self._says(f"Q{paint}: Should I paint it?")
        for words in ("yes", f"Q{paint} yes, but wait"):
            self._writes(words)
            self.assertEqual(self._next(), words)
            self._answers()
            self.assertEqual(self._answers_to(paint), [None])
        self._writes(f"Q{paint} yes, Q{sell} no")
        self.assertEqual(self._next(), f"Q{paint} yes, Q{sell} no")
        self.assertEqual(self._answers_to(paint, sell), ["Yes", "No"])
        question = records(self.env, Question).browse(paint).with_user(self.director)
        self.assertIn("Answered in the chat: Yes", session_line.words_typed_in(question["conversation"]))
        self.assertIn(f"Settled in the chat: Q{paint}, Yes. Change answer", self._shown()[-1][1])

    def test_an_answer_pressed_on_a_question_reaches_the_seats_session_once(self) -> None:
        paint = self._asks("Paint it?")
        other = self._asks("Keep it?", person(self.env, "other", "launchplane.group_agent"))
        for number in (other, paint):
            with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
                records(self.env, Question).with_user(self.director).browse(number).action_choose(0)
        self.assertEqual(self._shown(), [(self.director["name"], f"Q{paint}: Yes")])
        self.assertEqual(self._next(), f"Q{paint}: Yes")
        self._answers()
        self.assertIsNone(self._next())

    def _asked_a_while_ago(self, subject: str, seat: models.BaseModel | None = None) -> int:
        self.env.cr.execute("UPDATE launchplane_session_line SET create_date = now()::timestamp - '1 day'::interval")  # pyright: ignore[reportUnknownMemberType]
        return self._as_if_asked(self._asks(subject, seat), "1 hour ago")

    def _as_if_asked(self, number: int, when: str) -> int:
        # A test is one transaction, so everything in it is asked at its start.
        query = "UPDATE launchplane_question SET create_date = now()::timestamp + %s::interval WHERE id = %s"
        self.env.cr.execute(query, (when, number))  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()
        return number

    def _puts(
        self, number: int, words: str, reading: str = "It works.", seat: models.BaseModel | None = None, **more: object
    ) -> Decision:
        values = {"question_id": number, "reading": reading, "words": words} | more
        return records(self.env, Decision).with_user(seat or self.seat).create([values])

    def _refuses(self, number: int, words: str, why: str, seat: models.BaseModel | None = None) -> None:
        before = self._answers_to(number)
        with TestCase.assertRaises(self, UserError) as refused, self.env.cr.savepoint():
            self._puts(number, words, seat=seat)
        self.assertIn(why, str(refused.exception))
        self.env.invalidate_all()
        self.assertEqual(self._answers_to(number), before)

    def test_what_the_director_typed_closes_the_question_in_the_seats_sentence(self) -> None:
        number = self._asked_a_while_ago("Does the keyboard come up?")
        line = "It works in Safari and PWA\nand the tooltip is nice, but don't change it!"
        self._hears("turn_complete", assistant_message="Loads first in Purchase, no tile. Shall I?")
        self._hears("notice", message="A scheduled check ran.")
        self._hears("user_message", message=line, typed_by="human")
        answer = self._puts(number, "works in Safari  and PWA and the", "The keyboard comes up.")
        question = records(self.env, Question).browse(number).with_user(self.director)
        self.assertEqual((question["waiting_on"], question["answer"]), ("answered", "The keyboard comes up."))
        self.assertEqual(answer.sudo()["confirmed_by"], self.director)
        page = session_line.words_typed_in(question["conversation"])
        for shown in (
            *line.split("\n"),
            "Loads first in Purchase, no tile. Shall I?",
            "In the seat's words: The keyboard comes up.",
        ):
            self.assertIn(shown, page)
        self.assertNotIn("A scheduled check", page)
        self.assertIn(f"Q{number} is answered: The keyboard comes up. Change or retract it", self._shown()[-1][1])
        self.assertIsNone(self._next())

    def test_words_written_in_the_chat_count_too_and_one_line_may_answer_two_questions(self) -> None:
        first, second = self._asked_a_while_ago("Paint it?"), self._asked_a_while_ago("Sell it?")
        self._writes("Do both, please")
        self._puts(first, "Do both", "Paint it.")
        self._puts(second, "Do both", "Sell it.")
        self.assertEqual(self._answers_to(first, second), ["Paint it.", "Sell it."])

    def _writes_on(self, number: int, words: str) -> None:
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            records(self.env, Question).with_user(self.director).browse(number).action_write_back(words)

    def test_words_he_wrote_on_the_question_itself_count_as_those_in_the_chat_do(self) -> None:
        number, other = self._asked_a_while_ago("Paint it?"), self._asked_a_while_ago("Sell it?")
        self._writes_on(number, "Blue, but not\nthe door")
        self._refuses(other, "Blue, but not", "wrote no line")
        answer = self._puts(number, "but not the door", "Paint it blue, the door stays.")
        self.assertEqual(answer.sudo()["turn_id"]["text"], "Blue, but not\nthe door")
        self.assertEqual(self._answers_to(number, other), ["Paint it blue, the door stays.", None])
        page = session_line.words_typed_in(records(self.env, Question).sudo().browse(number)["conversation"])
        self.assertIn("In the seat's words: Paint it blue, the door stays.", page)
        question = records(self.env, Question).with_user(self.director).browse(number)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.with_context({"current_id": question["current_id"].id}).action_retract()  # pyright: ignore[reportUnknownMemberType]
        self._refuses(number, "but not the door", "wrote no line")

    def test_what_a_seat_says_that_he_said_never_counts_as_his_words(self) -> None:
        number = self._asked_a_while_ago("Paint it?")
        question = records(self.env, Question).with_user(self.seat).browse(number)
        question.message_post(body="Chris said in the terminal, word for word: paint it blue", message_type="comment")
        self._refuses(number, "paint it blue", "in your chat or on this question")
        self._writes_on(number, "Wait with it")
        # Captured words of a terminal, even with the number of his newest line.
        captured = {"harness": "claude_code", "session": "s", "entry": str(question.sudo()["message_ids"][:1].id)}
        said = {"text": "paint it blue", "text_sha256": "0", "said_at": "2027-01-01T12:00:00+00:00"}
        records(self.env, Turn).sudo().create([captured | said])
        self._refuses(number, "paint it blue", "in your chat or on this question")
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            records(self.env, Question).with_user(self.director).browse(number).action_not_quite()
        self._refuses(number, "Not quite", "wrote no line")

    def test_only_the_newest_of_his_words_on_a_question_settles_it(self) -> None:
        number = self._asked_a_while_ago("Paint it?")
        self._writes_on(number, "Yes, paint it")
        self._writes_on(number, "No, wait")
        self._refuses(number, "Yes, paint it", "wrote no line")
        self._puts(number, "No, wait", "It waits.")
        self.assertEqual(self._answers_to(number), ["It waits."])

    def test_only_a_line_the_director_wrote_since_the_question_was_asked_settles_it(self) -> None:
        self._hears("user_message", message="Sure, go", typed_by="human")
        late = self._as_if_asked(self._asks("Asked after the line?"), "1 minute")
        self._refuses(late, "Sure, go", "wrote no line")
        number = self._asked_a_while_ago("Paint it?")
        self._hears("turn_complete", assistant_message="The seat says: paint away")
        self._hears("user_message", message="Nobody typed: paint away", typed_by="unknown")
        self._hears("user_message", message="An older client: paint away")
        self._hears("user_message", message=f"Authorization: Bearer {invented_token(42)}", typed_by="human")
        for words in ("paint away", "never said", "ure, go", "", " ", LEFT_OUT, "Not copied"):
            with self.subTest(words=words):
                self._refuses(number, words, "wrote no line")

    def test_another_seats_question_and_an_answered_or_withdrawn_one_stay_as_they_are(self) -> None:
        other = person(self.env, "other", "launchplane.group_agent")
        theirs, paint, gone = (
            self._asked_a_while_ago("Theirs?", other),
            self._asked_a_while_ago("Paint it?"),
            self._asked_a_while_ago("Gone?"),
        )
        records(self.env, Question).with_user(self.seat).browse(gone).withdraw("No longer needed.")
        self._hears("user_message", message="Sure, go", typed_by="human")
        self._refuses(theirs, "Sure, go", "Only the seat that asked")
        self._refuses(theirs, "Sure, go", "no conversation", seat=other)
        self._refuses(gone, "Sure, go", "withdrawn")
        self._puts(paint, "Sure, go", "Paint it.")
        self._refuses(paint, "Sure, go", "already has an answer")

    def test_what_launchplane_words_for_a_press_and_what_stood_there_before_the_chat_was_on_settle_nothing(self) -> None:
        number, other = self._asked_a_while_ago("Paint it?"), self._asked_a_while_ago("Sell it?")
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            records(self.env, Question).with_user(self.director).browse(other).action_choose(0)
        self._refuses(number, "Yes", "wrote no line")
        self._hears("user_message", message="Sure, go", typed_by="human")
        self.env.cr.execute("UPDATE launchplane_session_line SET create_date = clock_timestamp()::timestamp + '1 minute'::interval")  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()
        self._refuses(number, "Sure, go", "wrote no line")

    def test_an_answer_stands_by_itself_once_the_older_one_it_would_replace_is_retracted(self) -> None:
        first = self._asked_a_while_ago("Keep the old name?")
        self._hears("user_message", message="Sure, go", typed_by="human")
        older = self._puts(first, "Sure, go", "Keep it.")
        choices = [YES_NO[0], YES_NO[1] | {"keeps": True}]
        newer = self._asks("Use the new name?", choices=choices, replaces_id=older.id, replaces_why="The old one is taken.")
        self._as_if_asked(newer, "1 hour ago")
        question = records(self.env, Question).with_user(self.director).browse(first)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.with_context({"current_id": question["current_id"].id}).action_retract()  # pyright: ignore[reportUnknownMemberType]
        self._hears("user_message", message="New name then", typed_by="human")
        answer = self._puts(newer, "New name then", "The new name.")
        self.assertIn(answer.sudo(), records(self.env, Decision).sudo()._in_force())  # pyright: ignore[reportPrivateUsage]

    def _someone_waits(self) -> None:
        owner = self.env.ref("base.user_admin")
        values = {"name": "bikes", "client_id": owner["partner_id"].id, "responsible_id": owner.id, "description": ODOO_DESCRIPTION}
        product = records(self.env, Product).create([values])
        self.seat.write({"launchplane_seat_product_ids": [fields.Command.set(product.ids)]})
        lane = self.env["launchplane.lane.registration"].create([{"product_id": product.id, "name": "testing"}])
        ring = self.env["launchplane.assistant.ring"].create([{"lane_id": lane.id, "rung_at": session_line.now()}])
        wait = {"ring_id": ring.id, "chat": 4, "message": 40, "who": "Pat Example", "since": session_line.now()}
        self.env["launchplane.assistant.wait"].create([wait])

    def _work_is_slow(self) -> None:
        owner = self.env.ref("base.user_admin")
        product = records(self.env, Product).create(
            [{"name": "bikes", "client_id": owner["partner_id"].id, "responsible_id": owner.id}]
        )
        self.seat.write({"launchplane_seat_product_ids": [fields.Command.set(product.ids)]})
        values = {"product": "bikes", "product_id": product.id, "lane": "testing", "work": "checking", "build": "b"}
        request = self.env["launchplane.request"].create([values | {"stands": "working"}])
        attempt = self.env["launchplane.attempt"].create([{"request_id": request.id}])
        began = [session_line.now() - timedelta(minutes=31), attempt.id]
        self.env.cr.execute("UPDATE launchplane_attempt SET create_date = %s WHERE id = %s", began)  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()

    def test_a_line_about_a_waiting_person_and_the_turn_it_starts_never_count_as_the_directors_words(self) -> None:
        self._check_a_line_of_our_own(self._someone_waits, "waits for an answer")

    def test_a_line_about_slow_work_and_the_turn_it_starts_never_count_as_the_directors_words(self) -> None:
        self._check_a_line_of_our_own(self._work_is_slow, "has been at work since")

    def _check_a_line_of_our_own(self, happen: Callable[[], None], said: str) -> None:
        number = self._asked_a_while_ago("Paint it?")
        happen()
        handed = self.line._next_message("now")
        text = handed["text"]
        self._answers(command=handed["command_id"])
        # Claude Code never records such a line as a person's. The client leaves out its echo, or reports it in one of these ways.
        echo = f'<channel source="plugin:dui:dui" command_id="{handed["command_id"]}">\n{text}\n</channel>'
        for message in (text, echo):
            for typed_by in ("unknown", None):
                self._hears("user_message", message=message, typed_by=typed_by)
        self._hears("turn_complete", assistant_message="I answered someone on Testing.")
        self.assertIn("lp_update", str(self.line.chat_id.message_ids[0].body))
        for words in (said, text.splitlines()[0], "I answered someone"):
            with self.subTest(words=words):
                self._refuses(number, words, "wrote no line")
        self.assertEqual({who for who, _text in self._shown()}, {"seat"})
        self._hears("user_message", message="Sure, go", typed_by="human")
        self._puts(number, "Sure, go", "Paint it.")
        self.assertEqual(self._answers_to(number), ["Paint it."])

    def test_nothing_from_a_session_an_agent_started_settles_a_question(self) -> None:
        number = self._asked_a_while_ago("Paint it?")
        self.line["is_an_agents_trial"] = True
        self._hears("user_message", message="Sure, go", typed_by="human")
        self._refuses(number, "Sure, go", "no conversation")
        self.line["is_an_agents_trial"] = False
        self._refuses(number, "Sure, go", "wrote no line")

    def test_a_retracted_answer_is_not_put_back_with_the_same_line_or_with_launchplanes_own_wording(self) -> None:
        number = self._asked_a_while_ago("Paint it?")
        self._hears("user_message", message="Sure, go", typed_by="human")
        self._puts(number, "Sure, go", "Paint it.")
        question = records(self.env, Question).with_user(self.director).browse(number)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.with_context({"current_id": question["current_id"].id}).action_retract()  # pyright: ignore[reportUnknownMemberType]
        self._refuses(number, "Sure, go", "wrote no line")
        self._refuses(number, "Paint it", "wrote no line")
        self._hears("user_message", message="Sure, go now", typed_by="human")
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.action_write_back("Wait, not yet")
        self._refuses(number, "Sure, go now", "wrote no line")
        self._puts(number, "not yet", "It waits.")
        self.assertEqual(self._answers_to(number), ["It waits."])

    def test_what_the_director_writes_on_a_question_reaches_the_seat_and_is_no_answer(self) -> None:
        paint = self._asks("Paint it?")
        question = records(self.env, Question).with_user(self.director).browse(paint)

        def hears(words: str, action: str, *args: object) -> None:
            with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
                getattr(question, action)(*args)
            self.assertEqual(self._next(), words)
            self._answers()

        hears(f"Q{paint}, not an answer yet: Yes, but where?", "action_write_back", "Yes, but where?")
        hears(f"Q{paint}, not an answer yet: Not quite.", "action_not_quite")
        self.assertEqual(self._answers_to(paint), [None])
        hears(f"Q{paint}: Yes", "action_choose", 0)
        hears(f"Q{paint}, not a new answer: Thanks.", "action_write_back", "Thanks.")
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.action_write_back("word " * session_line.LONGEST_REPLY)
        told = str(self._next())
        self.assertEqual(len(told), session_line.LONGEST_REPLY)
        self.assertTrue(told.endswith("The rest is on the question."))

    def test_the_seats_session_hears_that_an_answer_was_retracted(self) -> None:
        paint = self._asks("Paint it?")
        question = records(self.env, Question).with_user(self.director).browse(paint)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.action_choose(0)
            self.assertEqual(self._next(), f"Q{paint}: Yes")
            self._answers()
            question.with_context({"current_id": question["current_id"].id}).action_retract()  # pyright: ignore[reportUnknownMemberType]
        told = f"Q{paint}: I take back “Yes”. Don't act on it. If you already have, tell me what you did."
        self.assertEqual(self._next(), told)
        self.assertEqual(self._answers_to(paint), [None])

    def test_a_pressed_answer_counts_even_when_the_session_cannot_be_told(self) -> None:
        def presses(name: str) -> None:
            question = self._asks("Paint it?")
            with self.subTest(name), TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
                records(self.env, Question).with_user(self.director).browse(question).action_choose(0)
                self.assertEqual(self._answers_to(question), ["Yes"])

        self._begins("first", capabilities=[])
        presses("a session that takes no messages")
        self._hears("session_end")
        presses("a session that ended")
        chat = self.env.registry["discuss.channel"]
        with patch.object(chat, "_hand_to_session", side_effect=UserError("No.")), self.assertLogs(session_line.__name__):
            presses("a chat that refuses it")
        self.line.unlink()
        presses("a chat that was switched off")

    def test_a_question_never_gets_the_number_of_a_decision_on_github_or_of_an_earlier_question(self) -> None:
        first = self._asks("Paint it?")
        records(self.env, Question).init()
        self.assertGreater(self._asks("Sell it?"), first)
        self.assertGreater(first, 2000)

    def test_what_the_director_just_typed_is_not_unread_to_them(self) -> None:
        member: Any = [("channel_id", "=", self.line.chat_id.id), ("partner_id", "=", self.director["partner_id"].id)]
        reader: Any = self.env["discuss.channel.member"].with_user(self.director).search(member)
        self._hears("user_message", message="Hello", typed_by="human")
        self.assertEqual(reader.message_unread_counter, 0)
        self._hears("turn_complete", assistant_message="Hi.")
        self.assertEqual(reader.message_unread_counter, 1)
        self._hears("user_message", message="And?", typed_by="human")
        self.assertEqual(reader.message_unread_counter, 0)


class TestSessionSocket(TransactionCase):
    def test_a_message_not_handed_over_or_not_confirmed_goes_again_at_the_next_heartbeat(self) -> None:
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.on_its_way, socket.one_at_a_time = "now", None, Lock()
        message = {"command_id": "message-1"}
        beat = Event(type="heartbeat", session_id="first", session_epoch="one").model_dump_json()
        # Each time it first asks for an answer to a prompt.
        prompt, heard = None, None
        answers = [PoolError("busy"), heard, prompt, message, prompt, message, heard, prompt, message]
        with (
            patch.object(SessionSocket, "with_line", side_effect=answers),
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

    def _hears_one(self, answer: object, number: int | None = 4) -> tuple[list[Any], list[Any]]:
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.key, socket.on_its_way, socket.identity = (
            "now",
            "key",
            None,
            {"session_id": "first", "session_epoch": "one"},
        )
        event = Event(type="turn_complete", session_id="first", session_epoch="one", assistant_message="Done.", event_seq=number)
        with (
            patch.object(session_socket.requests, "post", side_effect=[answer]),
            patch.object(SessionSocket, "with_line") as line,
            patch.object(SessionSocket, "say") as say,
            patch.object(SessionSocket, "hang_up") as hang_up,
            self.assertLogs(session_socket.__name__) if isinstance(answer, Exception) else nullcontext(),
        ):
            socket.hear(event.model_dump_json())
        self.assertEqual(line.call_count, int(isinstance(answer, Exception) and not hang_up.called))
        return [call.args[0] for call in say.call_args_list], hang_up.call_args_list

    def test_a_numbered_line_is_confirmed_once_stored_and_comes_again_when_it_could_not_be(self) -> None:
        confirmed = {"type": "event_ack", "session_id": "first", "session_epoch": "one", "event_seq": 4}
        stored, refused = Mock(), Mock()
        stored.json.return_value, refused.json.return_value = {"copied": True}, {"copied": False}
        self.assertEqual(self._hears_one(stored), ([confirmed], []))
        self.assertEqual(self._hears_one(stored, number=None), ([], []))
        for not_stored in (refused, ConnectionError("The web part restarts.")):
            said, hung_up = self._hears_one(not_stored)
            self.assertEqual((said, len(hung_up)), ([], 1))
        self.assertEqual(self._hears_one(ConnectionError("The web part restarts."), number=None), ([], []))
        self.assertEqual(self._hears_one(HTTPError("That line breaks it.")), ([confirmed], []))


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
