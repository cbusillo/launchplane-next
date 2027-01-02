from datetime import UTC, timedelta
from typing import Any

from .. import session_line
from ..in_between import InBetween
from ..requests import records
from ..session_line import LEFT_OUT
from ..session_prompts import SessionPrompt
from .test_decisions import TestDecisions, invented_token
from .test_session_line import SessionLineCase, person


class TestInBetween(SessionLineCase):
    def _writes_on_the_way(self, text: str, minutes_ago: int = 0) -> None:
        at = (session_line.now() - timedelta(minutes=minutes_ago)).replace(tzinfo=UTC).timestamp()
        self._hears("in_between", message=text, at=at)

    def _page(self, person_: Any = None) -> tuple[dict[str, Any], list[str]]:  # noqa: ANN401
        who = person_ or self.director
        with TestDecisions._session(who.ids[0]):  # pyright: ignore[reportPrivateUsage]
            chat = self.line.chat_id.with_user(who)
            state = chat.seat_state(0, 2**31 - 1)
            notes: list[dict[str, Any]] = state["notes"]
            return state, [each["text"] for each in chat.read_in_between([note["after"] for note in notes])]

    def _notes(self) -> Any:  # noqa: ANN401
        return records(self.env, InBetween).sudo().search([("line_id", "=", self.line.id)], order="id")

    def test_texts_on_the_way_are_no_messages_and_stand_together_until_something_else_is_said(self) -> None:
        self._hears("user_message", message="Look at the door", typed_by="human")
        before = self.line.chat_id.message_ids
        before.date = session_line.now() - timedelta(minutes=10)
        self._writes_on_the_way("I look at it.", 9)
        self._writes_on_the_way("It's the hinge.", 7)
        self.assertEqual(self.line.chat_id.message_ids, before)
        self._hears("user_message", message="And the window", typed_by="human")
        self.line.chat_id.message_ids[0].date = session_line.now() - timedelta(minutes=5)
        self._writes_on_the_way("The window too.", 3)
        first, second = self._notes()
        self.assertEqual((first.after_id, second.after_id), (before[0].id, self.line.chat_id.message_ids[0].id))
        self.assertEqual(first.ended_at - first.began_at, timedelta(minutes=2))
        self.assertEqual(self._page()[1], ["I look at it.", "It's the hinge.", "The window too."])

    def test_routine_ends_stand_among_them_in_order_of_time(self) -> None:
        self.assertTrue(self._begins("first", client_features=["routine"]))
        after = self.line.chat_id.message_ids[:1].id
        self.line.chat_id.message_ids.date = session_line.now() - timedelta(minutes=10)
        self._writes_on_the_way("I start.", 9)
        self._hears("turn_complete", assistant_message="Routine: all is well.", is_by_nobody=True)
        end = self.line.chat_id.message_ids[0]
        end.date = session_line.now() - timedelta(minutes=5)
        self._writes_on_the_way("I go on.", 2)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            rows: list[dict[str, str]] = self.line.chat_id.with_user(self.director).read_in_between([after, end.id])
        self.assertEqual([row.get("text") or "END" for row in rows], ["I start.", "END", "I go on."])
        self.assertIn("all is well.", rows[1]["end"])

    def test_a_text_that_is_read_late_still_stands_where_it_was_written(self) -> None:
        self._hears("user_message", message="Publish it", typed_by="human")
        asked = self.line.chat_id.message_ids[0]
        asked.date = session_line.now() - timedelta(minutes=5)
        self._hears("approval_request", approval_id="one", command_text="npm publish", cwd="/work")
        self._writes_on_the_way("I publish it now, so I need your yes.", 2)
        self.assertEqual(self._notes().after_id, asked.id)

    def test_a_text_from_before_everything_else_is_kept_too(self) -> None:
        self._writes_on_the_way("I begin by myself.", 60)
        self.assertEqual((self._notes().after_id, self._page()[1]), (0, ["I begin by myself."]))

    def test_a_secret_on_the_way_is_left_out(self) -> None:
        secret = f"password = {invented_token(40)}"
        self._writes_on_the_way(f"The file says {secret}")
        self.assertEqual((self._page()[1], secret in str(self._notes().texts)), ([LEFT_OUT], False))

    def test_only_the_director_reads_them(self) -> None:
        self._writes_on_the_way("I look at it.")
        colleague = person(self.env, "colleague", "base.group_system", "launchplane.group_director")
        for who in (colleague, self.seat):
            with self.subTest(who=who):
                state, texts = self._page(who)
                self.assertEqual((state["state"], state["notes"], texts), ("", [], []))

    def test_the_page_hears_only_of_notes_among_what_it_has_loaded(self) -> None:
        self._writes_on_the_way("Before.")
        self._hears("user_message", message="Go on", typed_by="human")
        self._writes_on_the_way("After.")
        last = self.line.chat_id.message_ids[0].id
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            found: Any = self.line.chat_id.with_user(self.director).seat_state(last, last)["notes"]
        self.assertEqual([note["after"] for note in found], [last])

    def test_the_state_follows_what_the_program_says_and_a_lost_session_is_away(self) -> None:
        self._hears("status_changed", message="Turn started", works=True)
        self.assertEqual((self._page()[0]["state"], self._page()[0]["since"]), ("works", False))
        self._hears("turn_complete", assistant_message="Done.")
        state = self._page()[0]
        self.assertEqual((state["state"], bool(state["since"])), ("idle", True))
        self._writes_on_the_way("I go on.")
        self.assertEqual(self._page()[0]["state"], "works")
        self._hears("status_changed", message="Waiting at the prompt", works=False)
        self.assertEqual(self._page()[0]["state"], "idle")
        self.line.heard_at = session_line.now() - timedelta(minutes=3)
        self.assertEqual(self._page()[0]["state"], "away")

    def test_nothing_makes_an_idle_or_a_new_session_seem_to_work(self) -> None:
        self._hears("user_message", message="Go on", typed_by="human")
        self.assertEqual(self._page()[0]["state"], "works")
        self._hears("status_changed", message="Waiting at the prompt", works=False)
        self.assertEqual(self._page()[0]["state"], "idle")
        self._writes_on_the_way("This was before.", 1)
        self.assertEqual(self._page()[0]["state"], "idle")
        for ends in ("error", "session_end"):
            with self.subTest(ends):
                self._hears("status_changed", message="Turn started", works=True)
                self._hears(ends, message="It ended.")
                self.assertTrue(self._begins("first"))
                self.assertEqual(self._page()[0]["state"], "idle")
        self._hears("status_changed", message="Turn started", works=True)
        self.assertTrue(self._begins("first", session_epoch="two"))
        self.assertEqual(self._page()[0]["state"], "idle")

    def test_a_prompt_counts_until_it_was_answered_anywhere_also_one_that_only_the_terminal_can_answer(self) -> None:
        for number, command in (("one", "git push"), ("two", "x" * 5000)):
            self._hears("approval_request", approval_id=number, command_text=command, cwd="/work")
        prompts = self._page()[0]["prompts"]
        self.assertEqual(sorted(prompts), sorted(self.line.chat_id.message_ids[:2].ids))
        self._hears("approval_resolved", approval_id="two")
        self.assertEqual(len(self._page()[0]["prompts"]), 1)
        records(self.env, SessionPrompt).sudo().search([("number", "=", "one")]).answer = "allowed"
        self.assertEqual(self._page()[0]["prompts"], [])

    def test_they_go_after_thirty_days_and_the_messages_stay(self) -> None:
        self._writes_on_the_way("Old.")
        self._hears("turn_complete", assistant_message="Done.")
        self._writes_on_the_way("New.")
        old, new = self._notes()
        old.ended_at = session_line.now() - timedelta(days=31)
        messages = self.line.chat_id.message_ids
        records(self.env, InBetween).sudo()._forget_what_is_old()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((self._notes(), self.line.chat_id.message_ids), (new, messages))
