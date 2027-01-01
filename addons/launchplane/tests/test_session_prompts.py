import json
import os
from threading import Lock
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.exceptions import AccessError, UserError

from launchplane.instance import SITE_LANE_VARIABLE

from .. import session_prompts
from ..requests import records
from ..session_line import Event, words_typed_in
from ..session_prompts import SessionPrompt, prompts_shown_to
from ..session_socket import SessionSocket
from .test_decisions import TestDecisions, invented_token
from .test_own_sessions import OwnSessionCase, hello
from .test_session_line import person

COMMAND = "git push origin work/door && echo '<b>done</b>'"


class PromptCase(OwnSessionCase):
    def setUp(self) -> None:
        super().setUp()
        self.chat: Any = self.line.chat_id

    def _asks(self, number: str = "p1", command: str = COMMAND, **more: Any) -> Any:  # noqa: ANN401
        said = {"command_text": command, "cwd": "/Users/someone/Developer/workshop", "reason": "Push the branch"} | more
        self._hears(str(said.pop("type", "approval_request")), approval_id=number, **said)
        prompts: Any = records(self.env, SessionPrompt).sudo()
        return prompts.search([("line_id", "=", self.line.id), ("number", "=", number)])

    def _presses(self, prompt: Any, *, allow: bool = True, words: str = COMMAND, who: models.BaseModel | None = None) -> Any:  # noqa: ANN401
        user = who or self.director
        prompts: Any = records(self.env(user=user.ids[0], su=False), SessionPrompt)
        with TestDecisions._session(user.ids[0]):  # pyright: ignore[reportPrivateUsage]
            return prompts.answer_it(prompt.id, allow, words)

    def _sent(self, connection: str = "now") -> list[tuple[str, str]]:
        sent: list[tuple[str, str]] = []
        while decision := self.line._next_decision(connection):
            sent.append((decision["approval_id"], decision["decision"]))
        return sent

    def _comes_back(self, connection: str, **more: Any) -> None:  # noqa: ANN401
        self.assertTrue(self.line._begin(hello("first", **more), connection))


class TestSessionPrompts(PromptCase):
    def test_the_card_names_the_session_and_the_folder_and_shows_the_whole_command(self) -> None:
        prompt = self._asks()
        shown = words_typed_in(prompt.message_id.body)
        for part in (
            "workshop asks for your permission",
            "In /Users/someone/Developer/workshop",
            COMMAND,
            "It says: Push the branch",
        ):
            self.assertIn(part, shown)
        self.assertEqual((prompt.words, prompt._shown()["state"]), (COMMAND, "waiting"))
        self.assertNotIn("<b>done</b>", str(prompt.message_id.body))

    def test_one_press_sends_one_answer_once_and_stays_readable_with_who_and_when(self) -> None:
        first, second = self._asks("p1"), self._asks("p2", "rm -r build")
        self._presses(first)
        self.assertEqual(self._sent(), [("p1", "approved")])
        self.assertEqual(self._sent(), [])
        self._hears("approval_decision_ack", approval_id="p1")
        shown = first._shown()
        self.assertEqual((shown["state"], shown["by"], bool(shown["at"])), ("allowed", "director", True))
        self.assertIn(COMMAND, words_typed_in(first.message_id.body))
        self.assertEqual(second._shown()["state"], "waiting")
        self._presses(second, allow=False, words="rm -r build")
        self.assertEqual(self._sent(), [("p2", "denied")])
        with TestCase.assertRaises(self, UserError):
            self._presses(first, allow=False)

    def test_only_the_director_signed_in_on_the_live_site_can_press(self) -> None:
        prompt = self._asks()
        another = person(self.env, "another", "base.group_system", "launchplane.group_director")
        for user in (self.seat, self.own, another):
            with self.subTest(user=user["name"]), TestCase.assertRaises(self, AccessError):
                self._presses(prompt, who=user)
        prompts: Any = records(self.env(user=self.director.ids[0], su=False), SessionPrompt)
        with TestCase.assertRaises(self, AccessError):
            prompts.answer_it(prompt.id, True, COMMAND)
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "testing"}), TestCase.assertRaises(self, AccessError):
            self._presses(prompt)
        for words in ("yes", "Allow", "Allow once"):
            self._writes(words)
            self._hears("user_message", message=words, typed_by="human")
        self.assertEqual((self._sent(), prompt._shown()["state"]), ([], "waiting"))

    def test_a_press_counts_only_for_the_words_on_the_page(self) -> None:
        prompt = self._asks()
        for words in ("", "git push", f"{COMMAND} "):
            with self.subTest(words=words), TestCase.assertRaises(self, UserError):
                self._presses(prompt, words=words)
        self.assertEqual(self._sent(), [])

    def test_a_press_that_a_broken_connection_swallowed_allows_nothing_and_the_buttons_come_back(self) -> None:
        for is_sent in (False, True):
            number = f"sent-{is_sent}"
            prompt = self._asks(number)
            self._presses(prompt)
            if is_sent:
                self.assertEqual(self._sent(), [(number, "approved")])
            self._comes_back("newer")
            self.assertEqual((prompt._shown()["state"], self._sent(), self._sent("newer")), ("away", [], []))
            with TestCase.assertRaises(self, UserError):
                self._presses(prompt)
            self._asks(number)
            shown = prompt._shown()
            self.assertEqual((shown["state"], shown["by"], self._sent("newer")), ("waiting", "", []))
            self.assertIn("Nothing was allowed", str(shown["note"]))
            self._comes_back("now")
            self._asks(number)
            prompt._close("gone")

    def test_a_prompt_closes_when_it_is_answered_elsewhere_or_its_session_goes(self) -> None:
        prompt = self._asks("p1")
        self._hears("approval_resolved", approval_id="p1")
        self.assertEqual(prompt._shown()["state"], "terminal")
        refused = self._asks("p2")
        self._presses(refused)
        self._sent()
        self._hears("approval_decision_reject", approval_id="p2", reason="That was already answered.")
        self.assertEqual((refused._shown()["state"], refused._shown()["by"]), ("gone", ""))
        left = self._asks("p3")
        self._hears("session_end")
        self.assertEqual(left._shown()["state"], "gone")
        for closed in (prompt, refused, left):
            with TestCase.assertRaises(self, UserError):
                self._presses(closed)

    def test_another_run_is_named_in_the_chat_and_takes_no_prompt_along(self) -> None:
        self._comes_back("now", event_stream="one")
        prompt = self._asks()
        self._comes_back("newer", event_stream="one")
        self.assertNotIn("took over", str(self._shown()[-1]))
        self._comes_back("thief", event_stream="two")
        self.assertIn("Another run took over this conversation.", str(self._shown()[-1]))
        self.assertEqual(prompt._shown()["state"], "gone")
        self._hears("session_end", "thief")
        said = len(self._shown())
        self._comes_back("later", event_stream="three")
        self.assertEqual(len(self._shown()), said, "The run before had said goodbye.")

    def test_what_cannot_be_shown_whole_and_plainly_is_left_to_the_terminal(self) -> None:
        plan = json.dumps({"tool": "ExitPlanMode", "input": {}})
        write = json.dumps({"tool": "Write", "input": {"file_path": "/a", "content": "b"}})
        secret = f"curl -H 'Authorization: Bearer {invented_token(42)}' https://example.com"
        refused: dict[str, dict[str, Any]] = {
            "secret": {"command": secret},
            "long": {"command": "x" * (session_prompts.LONGEST + 1)},
            "reordered": {"command": "echo \u202etxt.exe"},
            "invisible": {"command": "echo a\u200bb"},
            "wide space": {"command": "rm\u00a0-r build"},
            "first line": {"command": "\nls"},
            "plan": {"command_text": None, "content_text": plan, "approval_kind": "tool"},
            "unknown kind": {"command_text": None, "content_text": write, "approval_kind": "permissions"},
            "no json": {"command_text": None, "content_text": "Write it", "approval_kind": "tool"},
            "nothing": {"command_text": None},
        }
        for number, more in refused.items():
            prompt = self._asks(number.replace(" ", "-"), **more)
            with self.subTest(number):
                self.assertEqual((prompt._shown()["state"], prompt.words), ("elsewhere", False))
                with TestCase.assertRaises(self, UserError):
                    self._presses(prompt, words="")
        self.assertNotIn("Bearer", str([message.body for message in self.chat.message_ids]))
        shown = self._asks("write", command_text=None, content_text=write, approval_kind="tool", cwd="")
        self.assertEqual((shown._shown()["state"], shown.words), ("waiting", write))
        self.assertIn("In /Users/someone/Developer/workshop", words_typed_in(shown.message_id.body))

    def test_a_question_window_shows_that_the_terminal_waits(self) -> None:
        self._hears("request_user_input", call_id="q1", questions=[])
        prompt: Any = self.line._open_prompts()
        self.assertEqual(prompt._shown()["state"], "elsewhere")
        self.assertIn("workshop asks something", words_typed_in(prompt.message_id.body))
        self._hears("request_user_input_resolved", call_id="q1")
        self.assertEqual(prompt._shown()["state"], "terminal")

    def test_a_prompt_rings_once_if_it_still_waits_and_never_says_what_it_is_about(self) -> None:
        devices: Any = type(self.env["mail.push.device"])
        rang: list[tuple[object, ...]] = []

        def ring(_devices: object, *said: object) -> None:
            rang.append(said)

        with patch.object(devices, "ring", ring):
            self._asks("quick")
            self._hears("approval_resolved", approval_id="quick")
            self._asks("slow")
            for number in ("quick", "slow", "slow", "unknown"):
                self.line._ring_for_prompt(number)
        self.assertEqual(rang, [("workshop asks", "It waits for your permission.", self.chat)])

    def test_prompts_are_offered_only_where_they_can_be_answered(self) -> None:
        answers = {"capabilities": ["reply", "approval_decision"]}
        self.assertEqual(prompts_shown_to(hello("a", **answers)), ["command_text", "tool_content"])
        self.assertEqual(prompts_shown_to(hello("a")), [])
        self.assertEqual(prompts_shown_to(hello("a", session_kind="spawned", **answers)), [])
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "preview"}):
            self.assertEqual(prompts_shown_to(hello("a", **answers)), [])


class TestPromptSocket(PromptCase):
    def test_an_answer_is_marked_as_sent_before_it_goes_out(self) -> None:
        prompt = self._asks()
        self._presses(prompt)
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.on_its_way, socket.one_at_a_time, socket.told = "now", None, Lock(), set[str]()
        said: list[tuple[object, bool]] = []

        def with_line(act: Any) -> Any:  # noqa: ANN401
            return act(self.line)

        def say(message: dict[str, object]) -> None:
            said.append((message["type"], prompt.is_sent))

        with (
            patch.object(socket, "with_line", with_line),
            patch.object(socket, "say", say),
        ):
            socket.hand_over()
            socket.hand_over()
        self.assertEqual(said, [("approval_decision", True)])

    def test_a_prompt_that_was_kept_rings_later(self) -> None:
        socket: Any = SessionSocket.__new__(SessionSocket)
        socket.name, socket.identity = "now", {}
        event = Event(type="approval_request", session_id="first", session_epoch="one", approval_id="p1", event_seq=3)
        for stored, rings in ((True, 1), (False, 0)):
            with (
                patch.object(socket, "copy", return_value=stored),
                patch.object(socket, "say"),
                patch.object(socket, "hang_up"),
                patch.object(socket, "ring_later") as ring,
            ):
                socket.hear(event.model_dump_json())
            self.assertEqual(ring.call_count, rings)
