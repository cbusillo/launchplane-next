import json
import os
from datetime import timedelta
from threading import Lock
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from lxml import html
from odoo.exceptions import AccessError, UserError

from launchplane.instance import SITE_LANE_VARIABLE

from .. import session_prompts
from ..requests import records
from ..session_line import Event, words_typed_in
from ..session_prompts import SessionPrompt, prompts_shown_to
from ..session_socket import SessionSocket
from ..session_tools import AFTER_A_NAME, BETWEEN_PARTS, Part, words_of
from .test_decisions import TestDecisions, invented_token
from .test_own_sessions import OwnSessionCase, hello
from .test_session_line import person

COMMAND = "git push origin work/door && echo '<b>done</b>'"


# Reordering, invisible, blank, joining, another alphabet's a, a wide space, and a dash and a semicolon that aren't.
MISLEADING = (0x202E, 0x200B, 0x3164, 0x2800, 0x034F, 0xFE0F, 0x05D0, 0x0430, 0xA0, 0x2013, 0xFF1B, 0x0D, 0x1B)


class PromptCase(OwnSessionCase):
    def setUp(self) -> None:
        super().setUp()
        self.chat: Any = self.line.chat_id

    def _asks(self, number: str = "p1", command: str = COMMAND, connection: str = "now", **more: Any) -> Any:  # noqa: ANN401
        said = {"command_text": command, "cwd": "/Users/someone/Developer/workshop", "reason": "Push the branch"} | more
        self._hears(str(said.pop("type", "approval_request")), connection, approval_id=number, **said)
        prompts: Any = records(self.env, SessionPrompt).sudo()
        return prompts.search([("line_id", "=", self.line.id), ("number", "=", number)])

    def _presses(self, prompt: Any, words: str = COMMAND, *, allow: bool = True, who: Any = None, offer: int = 0) -> Any:  # noqa: ANN401
        user = who or self.director
        prompts: Any = records(self.env(user=user.ids[0], su=False), SessionPrompt)
        with TestDecisions._session(user.ids[0]):  # pyright: ignore[reportPrivateUsage]
            return prompts.answer_it(prompt.id, offer or prompt.offer, allow, words)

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
            "The session says: Push the branch",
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
            prompts.answer_it(prompt.id, prompt.offer, True, COMMAND)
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
        for number, is_sent, before in (("p1", False, "away"), ("p2", True, "unsure")):
            with self.subTest(is_sent=is_sent):
                prompt = self._asks(number, connection="now")
                self._presses(prompt)
                if is_sent:
                    self.assertEqual(self._sent(), [(number, "approved")])
                self._comes_back("newer")
                self.assertEqual((prompt._shown()["state"], self._sent(), self._sent("newer")), (before, [], []))
                with TestCase.assertRaises(self, UserError):
                    self._presses(prompt)
                self._asks(number, connection="newer")
                shown = prompt._shown()
                self.assertEqual((shown["state"], shown["by"], self._sent("newer")), ("waiting", "", []))
                self.assertIn("Nothing was allowed", str(shown["note"]))
                self._comes_back("now")

    def test_a_press_on_its_way_while_the_prompt_is_offered_anew_answers_nothing(self) -> None:
        prompt = self._asks()
        seen = prompt.offer
        self._comes_back("newer")
        self._asks(connection="newer")
        with TestCase.assertRaises(self, UserError):
            self._presses(prompt, offer=seen)
        self.assertEqual(self._sent("newer"), [])
        self._presses(prompt)
        self.assertEqual(self._sent("newer"), [("p1", "approved")])

    def test_only_the_one_that_went_out_is_unsure_when_a_run_ends(self) -> None:
        sent, waiting = self._asks("p1"), self._asks("p2", "ls")
        self._presses(sent)
        self._sent()
        self._hears("session_end")
        self.assertEqual([each._shown()["state"] for each in (sent, waiting)], ["unsure", "gone"])
        self.assertEqual(waiting._shown()["answer"], "")

    def test_a_press_whose_confirmation_was_lost_stays_named_as_unsure(self) -> None:
        for number, kind, state in (("p1", "", "unsure"), ("p2", "approval_decision_ack", "allowed")):
            prompt = self._asks(number)
            self._presses(prompt)
            self._sent()
            self._comes_back("newer")
            self.assertEqual((prompt._shown()["state"], prompt._shown()["is_over"]), ("unsure", False))
            if kind:
                self._hears(kind, "now", approval_id=number)
            self._hears("session_end", "newer")
            shown = prompt._shown()
            self.assertEqual((shown["state"], shown["by"], shown["answer"]), (state, "director", "allowed"))
            self._comes_back("now")

    def test_a_press_that_got_stuck_is_void_and_never_goes_out_late(self) -> None:
        prompt = self._asks()
        self._presses(prompt)
        prompt.pressed_at -= session_prompts.GOES_OUT_WITHIN + timedelta(seconds=1)
        self.assertEqual(self._sent(), [])
        self.assertEqual((prompt._shown()["state"], prompt._shown()["by"]), ("waiting", ""))

    def test_the_same_number_never_stands_for_something_else(self) -> None:
        for number, pressed in (("p1", False), ("p2", True)):
            prompt = self._asks(number)
            if pressed:
                self._presses(prompt)
            self._asks(number, "rm -r /")
            self.assertEqual((prompt._shown()["state"], self._sent(), prompt.words), ("gone", [], COMMAND))

    def test_offering_it_again_on_the_same_connection_leaves_a_press_alone(self) -> None:
        prompt = self._asks()
        self._presses(prompt)
        self._asks()
        self.assertEqual(self._sent(), [("p1", "approved")])

    def test_an_earlier_connection_offers_nothing_on_the_newer_one(self) -> None:
        self._comes_back("newer")
        self.assertFalse(self._asks(connection="now"))
        self.assertEqual(self._asks(connection="newer")._shown()["state"], "waiting")

    def test_the_buttons_go_when_the_connection_ends(self) -> None:
        prompt = self._asks()
        self.line._hung_up("an earlier one")
        self.assertEqual(prompt._shown()["state"], "waiting")
        self.line._hung_up("now")
        self.assertEqual(prompt._shown()["state"], "away")
        with TestCase.assertRaises(self, UserError):
            self._presses(prompt)
        self.line._ring_for_prompt("p1", "now")
        self.assertFalse(prompt.has_rung)

    def test_only_the_director_can_ask_how_a_prompt_stands(self) -> None:
        prompt = self._asks()
        for user, sees in ((self.director, True), (self.seat, False), (self.own, False)):
            prompts: Any = records(self.env(user=user.ids[0], su=False), SessionPrompt)
            with TestDecisions._session(user.ids[0]):  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(bool(prompts.how_it_stands(prompt.message_id.id)), sees)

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

        def asks(given: object, **more: object) -> dict[str, Any]:
            said = given if isinstance(given, str) else json.dumps({"tool": "mcp__x__y", "input": given})
            return {"command_text": None, "content_text": said, "approval_kind": "tool"} | more

        odd_sign = json.dumps({"tool": "Edit", "input": {"file_path": f"/a{BETWEEN_PARTS}/b", "old_string": "", "new_string": ""}})
        secret = f"curl -H 'Authorization: Bearer {invented_token(42)}' https://example.com"
        in_a_part = json.dumps({"tool": "Write", "input": {"file_path": "/a", "content": secret}})
        refused: dict[str, dict[str, Any]] = {
            "secret": {"command": secret},
            "long": {"command": "x" * (session_prompts.LONGEST + 1)},
            **{f"character {each:x}": {"command": f"rm -r a{chr(each)}b"} for each in MISLEADING},
            "a folder": {"cwd": "/work/\u202etxt"},
            "only breaks": {"command": "\n \n"},
            "plan": {"command_text": None, "content_text": plan, "approval_kind": "tool"},
            "unknown kind": {"command_text": None, "content_text": write, "approval_kind": "permissions"},
            "odd name": asks({"path\nFile": "/etc"}),
            "nested lines": asks({"edits": [{"old": "a\nb"}]}),
            "nested sign": asks({"edits": {"a\u202eb": 1}}),
            "twice": asks('{"tool": "x", "input": {"a": "1", "a": "2"}}'),
            "more around it": asks('{"tool": "x", "input": {}, "note": "y"}'),
            "no input": asks('{"tool": "x"}'),
            "no number": asks('{"tool": "x", "input": {"a": NaN}}'),
            "too big a number": asks('{"tool": "x", "input": {"a": 1e400}}'),
            "a setting nobody knows": asks('{"tool": "Bash", "input": {"command": "ls", "as_root": true}}'),
            "a setting of another kind": asks('{"tool": "Bash", "input": {"command": "ls", "timeout": "long"}}'),
            "an edit with more": asks('{"tool": "Edit", "input": {"file_path": "/a", "File": "/b"}}'),
            "long names": asks({f"{number:0>120}": "" for number in range(40)}),
            "a secret in two words": asks({"a": "Authorization: Bearer", "b": invented_token(42)}),
            "two at once": asks({"a": "b"}, command_text="ls"),
            "a secret by its name": asks({"api_key": invented_token(40)}),
            "a secret in two parts": asks({"a": f"Authorization: Bearer {invented_token(42)[:9]}", "b": invented_token(42)[9:]}),
            "odd sign": {"command_text": None, "content_text": odd_sign, "approval_kind": "tool"},
            "a secret in a part": {"command_text": None, "content_text": in_a_part, "approval_kind": "tool"},
            "no json": {"command_text": None, "content_text": "Write it", "approval_kind": "tool"},
            "nothing": {"command_text": None},
        }
        for number, more in refused.items():
            prompt = self._asks(number.replace(" ", "-"), **more)
            with self.subTest(number):
                self.assertEqual((prompt._shown()["state"], prompt.words), ("elsewhere", False))
                with TestCase.assertRaises(self, UserError):
                    self._presses(prompt, words="")
        self._asks("secret-folder", cwd=f"/work/Authorization: Bearer {invented_token(42)}")
        self.assertNotIn("Bearer", str([message.body for message in self.chat.message_ids]))
        plain = self._asks("plain", "git commit -m 'Zoë says: done → next'")
        self.assertEqual(plain._shown()["state"], "waiting")
        shown = self._asks("write", command_text=None, content_text=write, approval_kind="tool", cwd="")
        self.assertEqual(
            (shown._shown()["state"], shown.words),
            ("waiting", words_of([Part("Tool", "Write"), Part("File", "/a"), Part("New content", "b")])),
        )
        loop = "for each in a b; do\n  printf '%s\\n' $each\ndone"
        self.assertEqual(self._asks("loop", loop).words, loop)
        self.assertIn("The session began in /Users/someone/Developer/workshop", words_typed_in(shown.message_id.body))

    # What the page reads out of the boxes.
    def _boxes(self, prompt: Any) -> list[tuple[str, str]]:  # noqa: ANN401
        page: Any = html.fragment_fromstring(str(prompt.message_id.body), create_parent="div")
        boxes: list[tuple[str, str]] = []
        found: list[Any] = page.find_class("lp_prompt_part")
        for box in found:
            [name], [words] = box.find_class("lp_prompt_name"), box.find_class("lp_prompt_words")
            boxes.append((str(name.text_content()), str(words.text_content())))
        return boxes

    def test_an_edit_shows_its_file_and_its_old_and_new_lines_each_by_itself(self) -> None:
        pretends = "\n\nFile\n/etc/passwd\n</pre><b>New</b>\n\tlast & least\n"
        given = {"file_path": "/work/door.py", "old_string": pretends, "new_string": "", "replace_all": False}
        edit = json.dumps({"tool": "Edit", "input": given})
        prompt = self._asks("edit", command_text=None, content_text=edit, approval_kind="tool", cwd="")
        boxes = [
            ("Tool", "Edit"),
            ("File", "/work/door.py"),
            ("Old", pretends),
            ("New (empty)", ""),
            ("Everywhere in the file", "no"),
        ]
        self.assertEqual(self._boxes(prompt), boxes)
        self.assertEqual(prompt.words, words_of([Part(*box) for box in boxes]))
        for shown, other in (("/work/door.py", "/work/other.py"), ("Old", "New"), (AFTER_A_NAME, ""), (BETWEEN_PARTS, "\n")):
            with self.subTest(shown), TestCase.assertRaises(self, UserError):
                self._presses(prompt, words=prompt.words.replace(shown, other, 1))
        self._presses(prompt, words=prompt.words)
        self.assertEqual(self._sent(), [("edit", "approved")])

    def test_another_tool_shows_everything_it_gets_under_its_own_names_and_of_what_kind_it_is(self) -> None:
        where = {"room": "Küche", "doors": [1, 2]}
        given = {
            "file_path": "/a",
            "Tool": "no",
            "fast": False,
            "count": 3,
            "said": "3",
            "none": None,
            "where": where,
            "note": "x" * 90,
        }
        asked = json.dumps({"tool": "mcp__house.v2__paint", "input": given})
        prompt = self._asks("tool", command_text=None, content_text=asked, approval_kind="tool")
        boxes = [
            ("Tool", "mcp__house.v2__paint"),
            ("file_path:", "/a"),
            ("Tool:", "no"),
            ("fast (yes or no):", "no"),
            ("count (number):", "3"),
            ("said:", "3"),
            ("none (nothing):", "null"),
            ("where (group):", json.dumps(where, ensure_ascii=False, indent=2)),
            ("note:", "x" * 90),
        ]
        self.assertEqual(self._boxes(prompt), boxes)

    def test_a_command_says_how_it_runs(self) -> None:
        given = {"command": "make\nmake door", "description": "Build it", "timeout": 600000}
        given |= {"run_in_background": True, "dangerouslyDisableSandbox": True}
        asked = json.dumps({"tool": "Bash", "input": given})
        prompt = self._asks("settings", command_text=None, content_text=asked, approval_kind="tool")
        boxes = [
            ("Tool", "Bash"),
            ("Command", "make\nmake door"),
            ("The session says", "Build it"),
            ("Time limit in milliseconds", "600000"),
            ("Goes on in the background", "yes"),
            ("Runs without the sandbox", "yes"),
        ]
        self.assertEqual(self._boxes(prompt), boxes)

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
            self.line._ring_for_prompt("slow", "an earlier one")
            self.assertEqual(rang, [])
            for number in ("quick", "slow", "slow", "unknown"):
                self.line._ring_for_prompt(number, "now")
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
