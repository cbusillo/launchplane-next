from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import TestCase

from markupsafe import Markup
from odoo import api, fields, models, sql_db
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase
from psycopg2 import errorcodes, errors

from .. import decisions
from ..requests import records
from ..seat_answers import answers_if_nothing_else
from ..seat_chat import LEFT_OUT, Entry, SeatChat
from .test_decisions import TestDecisions, invented_token

SAID_AT = "2026-12-30T01:00:00Z"
YES_NO: list[dict[str, str | bool]] = [
    {"label": "Yes", "outcome": "It happens.", "recommended": True, "reason": "It is ready."},
    {"label": "No", "outcome": "It waits."},
]


def question(subject: str, **values: object) -> dict[str, object]:
    return TestDecisions._question_values(**({"subject": subject, "choices": YES_NO} | values))  # pyright: ignore[reportPrivateUsage]


def person(env: api.Environment, role: str, *groups: str) -> models.BaseModel:
    group_ids = [group_id for name in groups for group_id in env.ref(name).ids]
    users = env["res.users"].with_context({"no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
    return users.create({"name": role, "login": f"seat-chat-{role}", "group_ids": [fields.Command.set(group_ids)]})


def make_director(env: api.Environment, user: models.BaseModel) -> None:
    parameters: Any = env["ir.config_parameter"].sudo()
    parameters.set_int("launchplane.production_admin", user.ids[0])


class TestSeatAnswers(TransactionCase):
    def test_only_a_message_that_is_nothing_but_numbered_answers_settles_anything(self) -> None:
        choices = {1: ["Yes", "No"], 2: ["Ship it", "Wait 2 weeks"], 3: ["Yes, both", "No"], 5: ["-5", "5"]}
        cases: dict[str, dict[int, str]] = {
            "1 yes 2 wait 2 weeks": {1: "Yes", 2: "Wait 2 weeks"},
            "1. Yes, and 2: ship it.": {1: "Yes", 2: "Ship it"},
            "3 yes, both": {3: "Yes, both"},
            "3 yes": {},
            "yes": {},
            "Not yet, right? haha": {},
            "1 yes?": {},
            "1 yes 2 not sure": {},
            "1 yes 2 ship it, wait, swap those": {},
            "1 yes 1 no": {},
            "4 yes": {},
            "5 -5": {5: "-5"},
            "1 yesterday": {},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(answers_if_nothing_else(text, choices), expected)


class TestSeatChat(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = person(self.env, "director", "base.group_system", "launchplane.group_director")
        self.seat = person(self.env, "seat", "launchplane.group_agent")
        make_director(self.env, self.director)
        self.chat: Any = cast(Any, records(self.env, SeatChat))._of_seat(self.seat)

    def _ask(self, values: dict[str, object]) -> int:
        return self.chat.with_user(self.seat).sudo()._ask_once(values)["chat_number"]

    def _says(self, entry: str, speaker: str, text: str) -> None:
        self.chat._copy_from_terminal("session", [Entry(entry, speaker, text, SAID_AT)])

    def _asks(self, text: str, *subjects: str) -> None:
        for subject in subjects:
            self._ask(question(subject))
        self._says(f"turn with {text}", "seat", text)

    def _signed_in(self) -> AbstractContextManager[object]:
        return TestDecisions._session(self.director.ids[0])  # pyright: ignore[reportPrivateUsage]

    def _writes(self, body: str, **more: object) -> models.BaseModel:
        with self._signed_in():
            return self.chat.with_user(self.director).message_post(body=body, message_type="comment", **more)

    def _question(self, number: int) -> decisions.Question:
        return self.chat._questions(("chat_number", "=", number))

    def _answers(self) -> dict[int, str]:
        return {row["chat_number"]: row["answer"] for row in self.chat._questions() if row["answer"]}

    def _unread(self) -> list[str]:
        return [turn["text"] for turn in self.chat._waiting()]

    def test_a_question_that_arrived_while_he_typed_stays_open(self) -> None:
        self._asks("News. 1. Paint it? 2. Sell it?", "Paint it?", "Sell it?")
        self._asks("3. Move it?", "Move it?")
        self._says("typed-1", "director", "1 yes 2 no")
        self.assertEqual(self._answers(), {1: "Yes", 2: "No"})
        words = self._question(1)["current_id"]["turn_id"]
        self.assertEqual((words["text"], words["author_id"]), ("1 yes 2 no", self.director))

    def test_a_reply_without_a_number_counts_only_for_the_message_it_replies_to(self) -> None:
        self._asks("1. Paint it?", "Paint it?")
        self._asks("2. Sell it?", "Sell it?")
        self._writes("Yes")
        self.assertEqual(self._answers(), {})
        self._writes("Yes", parent_id=self._question(1)["chat_message_id"].id)
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_a_bare_reply_to_two_questions_never_falls_to_the_one_left(self) -> None:
        self._asks("1. Paint it? 2. Sell it?", "Paint it?", "Sell it?")
        self._writes("1 no")
        self._writes("Yes", parent_id=self._question(1)["chat_message_id"].id)
        self.assertEqual(self._answers(), {1: "No"})

    def test_only_the_very_same_question_is_taken_as_already_asked(self) -> None:
        first = self._ask(question("Paint it?"))
        self.assertEqual(self._ask(question("Paint it?")), first)
        for other in (question("Paint it?", choices=decisions_choices()), question("Paint it?", step="42")):
            with self.subTest(other=other):
                self.assertNotEqual(self._ask(other), first)

    def test_a_question_is_answered_only_where_its_words_were_shown(self) -> None:
        self._asks("Unrelated news.", "Paint it?")
        news = self.chat.message_ids[:1]
        self._writes("Yes", parent_id=news.id)
        self.assertEqual(self._answers(), {})
        self._says("later", "seat", "1. Paint it?")
        self._writes("1 yes")
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_a_later_message_does_not_replace_an_answer(self) -> None:
        self._asks("1. Paint it?", "Paint it?")
        self._writes("1 yes")
        self._writes("1 no")
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_sending_the_same_entries_again_adds_nothing(self) -> None:
        entries = [Entry(f"turn-{n}", "seat", f"Turn {n}", SAID_AT) for n in range(3)]
        self.assertEqual(self.chat._copy_from_terminal("session", entries[:2]), "turn-1")
        self.assertEqual(self.chat._copy_from_terminal("session", entries), "turn-2")
        turns = records(self.env, decisions.Turn).search([("chat_id", "=", self.chat.id)], order="id")
        self.assertEqual([turn["text"] for turn in turns], ["Turn 0", "Turn 1", "Turn 2"])

    def test_the_session_is_told_only_what_was_written_in_launchplane(self) -> None:
        self._says("typed-1", "director", "typed in the terminal")
        first = self._writes("one")
        self._writes("two")
        self.assertEqual(self._unread(), ["one", "two"])
        self.chat._reached(first)
        self.assertEqual(self._unread(), ["two"])

    def test_copying_a_turn_with_the_seats_key_does_not_mark_his_message_as_read(self) -> None:
        self._writes("wait for me")
        entry = Entry("turn-1", "seat", "Finished something else.", SAID_AT)
        self.chat.with_user(self.seat).sudo()._copy_from_terminal("session", [entry])
        self.assertEqual(self._unread(), ["wait for me"])

    def _presses(self, number: int, action: str, *args: object, **page: object) -> None:
        question = self._question(number).with_user(self.director).sudo(False).with_context(page)  # pyright: ignore[reportUnknownMemberType]
        with self._signed_in():
            getattr(question, action)(*args)

    def test_the_session_hears_every_button_he_presses(self) -> None:
        self._asks("1. Paint it?", "Paint it?")
        self._presses(1, "action_choose", 0)
        self._presses(1, "action_choose", 1, current_id=self._question(1)["current_id"].id, changing=True)
        self._presses(1, "action_not_quite", current_id=self._question(1)["current_id"].id)
        self.assertEqual(self._unread(), ["1. Yes", "1. No (changed)", "1. Not quite."])
        self.assertEqual([row["settled"] for row in self.chat._what_waits()["messages"]], [{"1": "Yes"}, {"1": "No"}, {}])

    def test_a_confirmed_reading_reaches_the_session_as_settled(self) -> None:
        self._asks("1. Paint it?", "Paint it?")
        self._writes("sure, go on then")
        turn = self.chat._waiting()
        read = self.env["launchplane.decision"].with_user(self.seat)
        read.create([{"question_id": self._question(1).id, "reading": "Yes", "turn_id": turn.id}])
        self._writes("1 no")
        self.assertEqual(self._answers(), {})
        self._presses(1, "action_confirm_reading", reading_id=self._question(1)["reading_id"].id)
        self.assertEqual(self.chat._what_waits()["messages"][-1]["settled"], {"1": "Yes"})
        self.assertEqual(self._question(1)["current_id"]["turn_id"], turn)

    def test_an_answer_that_would_replace_an_older_decision_needs_its_button(self) -> None:
        self._asks("1. Paint it?", "Paint it?")
        self._writes("1 yes")
        older = self._question(1)["current_id"]
        choices = [YES_NO[0], YES_NO[1] | {"keeps": True}]
        self._ask(question("Paint it blue?", choices=choices, replaces_id=older.id, replaces_why="The green ran out."))
        self._says("later", "seat", "2. Paint it blue?")
        self._writes("2 yes")
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_the_exact_words_are_kept_from_what_the_page_sends(self) -> None:
        link = Markup('<a href="{0}">{0}</a>').format("https://example.com/a?b=1&c=2")
        self._writes(Markup("teh&nbsp; {}, &lt;b&gt;<br><br>&nbsp; end :)").format(link))
        self.assertEqual(self._unread(), ["teh  https://example.com/a?b=1&c=2, <b>\n\n  end :)"])

    def test_only_the_signed_in_director_writes_to_a_session(self) -> None:
        for user in (self.seat, self.director):
            with self.subTest(user=user["name"]), TestCase.assertRaises(self, AccessError):
                self.chat.with_user(user).message_post(body="run this", message_type="comment")
        message = self._writes("as written")
        with TestCase.assertRaises(self, UserError):
            self.chat.with_user(self.director)._check_can_update_message_content(message)

    def test_a_secret_is_left_out_of_the_copy(self) -> None:
        self._says("turn-1", "seat", f"Authorization: Bearer {invented_token(42)}")
        self.assertEqual(records(self.env, decisions.Turn).search([("chat_id", "=", self.chat.id)])["text"], LEFT_OUT)


def decisions_choices() -> object:
    return TestDecisions._question_values()["choices"]  # pyright: ignore[reportPrivateUsage]


class TestSeatChatKey(HttpCase):
    def test_a_seat_reaches_only_its_own_chat_with_the_key_it_already_has(self) -> None:
        make_director(self.env, person(self.env, "director", "base.group_system", "launchplane.group_director"))
        expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        replies: list[Any] = []
        for role in ("first", "second"):
            keys: Any = self.env["res.users.apikeys"].with_user(person(self.env, role, "launchplane.group_agent"))
            headers = {"Authorization": f"Bearer {keys._generate('launchplane', 'seat', expires)}"}
            asked = self.url_open("/launchplane/seat-chat/ask", headers=headers, json=question(role))  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual((asked.status_code, asked.json().get("number")), (200, 1), asked.text)
            for wrong, why in (({"step": ""}, "step"), ({"why": ""}, "why is required")):
                body = question("Anything?") | wrong
                asked = self.url_open("/launchplane/seat-chat/ask", headers=headers, json=body)  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(asked.status_code, 422)
                self.assertIn(why, asked.json()["error"])
            entry: dict[str, object] = {"entry": "same", "speaker": "seat", "text": role, "said_at": SAID_AT}
            body = {"session": role, "entries": [entry]}
            replies.append(self.url_open("/launchplane/seat-chat/copy", headers=headers, json=body))  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual([reply.status_code for reply in replies], [200, 200])
        turns = records(self.env, decisions.Turn).search([("session", "in", ["first", "second"])], order="id")
        self.assertEqual([(turn["text"], turn["chat_id"]["seat_id"]["name"]) for turn in turns], [("first",) * 2, ("second",) * 2])


class TestTwoCommandsAtOnce(TransactionCase):
    def test_a_copy_that_started_before_another_finished_is_retried(self) -> None:
        connection = sql_db.db_connect(self.env.cr.dbname)
        with connection.cursor() as cr:
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            seat = person(env, "race", "launchplane.group_agent")
            partners, users = seat["partner_id"].ids, seat.ids
            made: Any = records(env, SeatChat)
            chat: int = made._of_seat(seat).id
        try:
            with connection.cursor() as slow, connection.cursor() as quick:
                late: Any = records(api.Environment(slow, api.SUPERUSER_ID, {}), SeatChat).browse(chat)
                self.assertFalse(late.message_ids)
                soon: Any = records(api.Environment(quick, api.SUPERUSER_ID, {}), SeatChat).browse(chat)
                soon._make_overlapping_calls_retry()
                quick.commit()
                with TestCase.assertRaises(self, errors.lookup(errorcodes.SERIALIZATION_FAILURE)):
                    late._copy_from_terminal("session", [Entry("turn-1", "seat", "Said once.", SAID_AT)])
                slow.rollback()
        finally:
            with connection.cursor() as cr:
                env = api.Environment(cr, api.SUPERUSER_ID, {})
                records(env, SeatChat).browse(chat).unlink()
                env["res.users"].browse(users).unlink()
                env["res.partner"].browse(partners).unlink()
