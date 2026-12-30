from markupsafe import Markup
from odoo import api, fields, models, sql_db
from odoo.addons.launchplane.tests.test_decisions import TestDecisions as Asking
from odoo.addons.launchplane.tests.test_decisions import invented_token
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase
from psycopg2 import errorcodes, errors

from ..answers import plain_answers
from ..chat import LEFT_OUT, Entry

YES_NO = [
    {"label": "Yes", "outcome": "It happens.", "recommended": True, "reason": "It is ready."},
    {"label": "No", "outcome": "It waits."},
]


class TestPlainAnswers(TransactionCase):
    def test_only_a_message_that_is_nothing_but_numbered_answers_settles_anything(self) -> None:
        choices = {1: ["Yes", "No"], 2: ["Ship it", "Wait 2 weeks"], 3: ["Yes, both", "No"], 5: ["-5", "5"]}
        for text, expected in {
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
        }.items():
            with self.subTest(text=text):
                self.assertEqual(plain_answers(text, choices), expected)


class TestSeatChat(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.chris = self._user("chris", "base.group_system", "launchplane.group_director")
        self.seat = self._user("seat", "launchplane.group_agent")
        self.env["ir.config_parameter"].sudo().set_int("launchplane.production_admin", self.chris.id)
        self.chat = self.env["discuss.channel"]._seat_chat(self.seat)

    def _user(self, role: str, *groups: str) -> models.BaseModel:
        group_ids = [self.env.ref(name).id for name in groups]
        users = self.env["res.users"].with_context({"no_reset_password": True})
        return users.create({"name": role, "login": f"seat-chat-{role}", "group_ids": [fields.Command.set(group_ids)]})

    def _ask(self, subject: str) -> int:
        values = Asking._question_values(subject=subject, choices=YES_NO)
        return self.chat.with_user(self.seat).sudo()._ask(values)["chat_number"]

    def _says(self, entry: str, speaker: str, text: str, *questions: int) -> None:
        self.chat._copy("session", [Entry(entry, speaker, text, "2026-12-30T01:00:00Z", list(questions))])

    def _writes(self, body: str, **more: object) -> models.BaseModel:
        with Asking._session(self.chris.id):
            return self.chat.with_user(self.chris).message_post(body=body, message_type="comment", **more)

    def _answers(self) -> dict[int, str]:
        return {row["chat_number"]: row["answer"] for row in self.chat._questions([]) if row["answer"]}

    def test_a_question_that_arrived_while_he_typed_stays_open(self) -> None:
        self._says("turn-1", "seat", "News. 1. Paint it? 2. Sell it?", self._ask("Paint it?"), self._ask("Sell it?"))
        self._says("turn-2", "seat", "3. Move it?", self._ask("Move it?"))
        self._says("typed-1", "chris", "1 yes 2 no")
        self.assertEqual(self._answers(), {1: "Yes", 2: "No"})
        words = self.chat._questions([("chat_number", "=", 1)])["current_id"]["turn_id"]
        self.assertEqual((words["text"], words["author_id"]), ("1 yes 2 no", self.chris))

    def test_a_reply_without_a_number_counts_only_for_the_message_it_replies_to(self) -> None:
        self._says("turn-1", "seat", "1. Paint it?", self._ask("Paint it?"))
        self._says("turn-2", "seat", "2. Sell it?", self._ask("Sell it?"))
        self._writes("Yes")
        self.assertEqual(self._answers(), {})
        self._writes("Yes", parent_id=self.chat._questions([("chat_number", "=", 1)])["chat_message_id"].id)
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_a_bare_reply_to_two_questions_never_falls_to_the_one_left(self) -> None:
        self._says("turn-1", "seat", "1. Paint it? 2. Sell it?", self._ask("Paint it?"), self._ask("Sell it?"))
        self._writes("1 no")
        self._writes("Yes", parent_id=self.chat._questions([("chat_number", "=", 1)])["chat_message_id"].id)
        self.assertEqual(self._answers(), {1: "No"})

    def test_only_the_very_same_question_is_taken_as_already_asked(self) -> None:
        first = self._ask("Paint it?")
        self.assertEqual(self._ask("Paint it?"), first)
        for other in ({}, {"choices": YES_NO, "step": "42"}):
            with self.subTest(other=other):
                values = Asking._question_values(subject="Paint it?", **other)
                self.assertNotEqual(self.chat.with_user(self.seat).sudo()._ask(values)["chat_number"], first)

    def test_a_later_message_does_not_replace_an_answer(self) -> None:
        self._says("turn-1", "seat", "1. Paint it?", self._ask("Paint it?"))
        self._writes("1 yes")
        self._writes("1 no")
        self.assertEqual(self._answers(), {1: "Yes"})

    def test_sending_the_same_entries_again_adds_nothing(self) -> None:
        entries = [Entry(f"turn-{n}", "seat", f"Turn {n}", "2026-12-30T01:00:00Z", []) for n in range(3)]
        self.assertEqual(self.chat._copy("session", entries[:2]), "turn-1")
        self.assertEqual(self.chat._copy("session", entries), "turn-2")
        turns = self.env["launchplane.turn"].search([("chat_id", "=", self.chat.id)])
        self.assertEqual(turns.sorted("id").mapped("text"), ["Turn 0", "Turn 1", "Turn 2"])

    def test_the_session_is_told_only_what_was_written_in_launchplane(self) -> None:
        self._says("typed-1", "chris", "typed in the terminal")
        first, second = self._writes("one"), self._writes("two")
        self.assertEqual([row["text"] for row in self.chat._tell()["messages"]], ["one", "two"])
        self.chat._reached(first)
        self.assertEqual([row["id"] for row in self.chat._tell()["messages"]], [second.id])

    def test_the_exact_words_are_kept_from_what_the_page_sends(self) -> None:
        link = Markup('<a href="{0}">{0}</a>').format("https://example.com/a?b=1&c=2")
        self._writes(Markup("teh&nbsp; {}, &lt;b&gt;<br><br>&nbsp; end :)").format(link))
        self.assertEqual(self.chat._tell()["messages"][0]["text"], "teh  https://example.com/a?b=1&c=2, <b>\n\n  end :)")

    def test_only_the_signed_in_director_writes_to_a_session(self) -> None:
        for user in (self.seat, self.chris):
            with self.subTest(user=user["name"]), self.assertRaises(AccessError):
                self.chat.with_user(user).message_post(body="run this", message_type="comment")
        message = self._writes("as written")
        with self.assertRaises(UserError):
            self.chat.with_user(self.chris)._check_can_update_message_content(message)

    def test_a_secret_is_left_out_of_the_copy(self) -> None:
        self._says("turn-1", "seat", f"Authorization: Bearer {invented_token(42)}")
        self.assertEqual(self.env["launchplane.turn"].search([("chat_id", "=", self.chat.id)]).text, LEFT_OUT)


class TestTwoCommandsAtOnce(TransactionCase):
    def test_a_copy_that_started_before_another_finished_is_retried(self) -> None:
        entry = Entry("turn-1", "seat", "Said once.", "2026-12-30T01:00:00Z", [])
        connection = sql_db.db_connect(self.env.cr.dbname)
        with connection.cursor() as cr:
            env = api.Environment(cr, api.SUPERUSER_ID, {"no_reset_password": True})
            values = {
                "name": "race",
                "login": "seat-chat-race",
                "group_ids": [fields.Command.set(env.ref("launchplane.group_agent").ids)],
            }
            seat = env["res.users"].create(values)
            partners = seat["partner_id"].ids
            chat, users = env["discuss.channel"]._seat_chat(seat).ids, seat.ids
        try:
            with connection.cursor() as slow, connection.cursor() as quick:
                late = api.Environment(slow, api.SUPERUSER_ID, {})["discuss.channel"].browse(chat)
                self.assertFalse(late.message_ids)
                api.Environment(quick, api.SUPERUSER_ID, {})["discuss.channel"].browse(chat)._lock()
                quick.commit()
                with self.assertRaises(errors.lookup(errorcodes.SERIALIZATION_FAILURE)):
                    late._copy("session", [entry])
                slow.rollback()
        finally:
            with connection.cursor() as cr:
                env = api.Environment(cr, api.SUPERUSER_ID, {})
                env["discuss.channel"].browse(chat).unlink()
                env["res.users"].browse(users).unlink()
                env["res.partner"].browse(partners).unlink()
