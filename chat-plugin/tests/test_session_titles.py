from __future__ import annotations

import time
import unittest

from launchplane_chat.session_titles import INPUT_LIMIT, LABEL_LIMIT, SessionLabel, substantial, typed_prompt


class SessionLabelTests(unittest.TestCase):
    def test_low_information_prompts_and_tags_do_not_name_a_session(self) -> None:
        for prompt in (
            "Continue",
            "go",
            "ok thanks",
            "Yes, go ahead. Proceed!",
            "/clear",
            '<pasted_content id="fc27">',
            "<system-reminder>You must follow these rules carefully</system-reminder> ok",
            "<command-name>/model</command-name><command-args>haiku please now</command-args>",
            "   ",
        ):
            with self.subTest(prompt=prompt):
                self.assertIsNone(substantial(prompt))

    def test_labels_are_short_plain_and_cut_at_a_word_boundary(self) -> None:
        cases = {
            "Fix the flaky\n  login test": "Fix the flaky login test",
            '<pasted_content id="fc27">log</pasted_content> Summarize this "incident" report for me': (
                "Summarize this incident report for me"
            ),
            "Read https://example.com/very/long/path and fix the failing deploy": "Read and fix the failing deploy",
            "I notice it just says codex-lab and the Codex session shows the repo and continue": (
                "I notice it just says codex-lab and the Codex"
            ),
        }
        for prompt, label in cases.items():
            with self.subTest(prompt=prompt):
                shown = substantial(prompt)
                self.assertEqual(shown, label)
                assert shown is not None
                self.assertLessEqual(len(shown), LABEL_LIMIT)
                self.assertFalse(shown.endswith("…"))

    def test_tag_stripping_takes_linear_time_on_a_huge_paste(self) -> None:
        pastes = {
            "void tags": "<br>" * 1_000_000 + " Fix the flaky login test",
            "unclosed tags": "<div><span>" * 500_000 + " Fix the flaky login test",
            # The reviewer's input: one unterminated tag whose name keeps going.
            "unterminated hyphenated tag": "<" + "a-" * 32768,
        }
        for case, paste in pastes.items():
            with self.subTest(case):
                started = time.process_time()
                substantial(paste)
                # A rescan per unmatched tag took seconds on 64 KB; one bounded pass takes milliseconds.
                self.assertLess(time.process_time() - started, 0.5)

    def test_an_unclosed_system_wrapper_hides_the_rest_but_other_tags_do_not(self) -> None:
        self.assertIsNone(substantial("<system-reminder>Follow these rules before you answer the user"))
        # Pasted content never labels a session, even when its closing tag is missing.
        self.assertIsNone(substantial('<pasted_content id="fc27"> Summarize this incident report'))
        self.assertEqual(substantial("Fix the <b>bold</b> header <br> spacing today please"), "Fix the header spacing today please")

    def test_a_credential_in_an_oversized_paste_never_reaches_the_label(self) -> None:
        # The paste outgrows the bounded input, so its closing tag is cut off.
        prompt = '<pasted_content id="p1">DB_PASSWORD=hunter2-prod-secret ' + "x " * 5000 + "</pasted_content> Fix login"
        self.assertIsNone(substantial(prompt))
        self.assertIsNone(SessionLabel(prompt=prompt).current)

    def test_precedence_is_name_then_auto_title_then_first_substantial_prompt(self) -> None:
        label = SessionLabel(name="Continue", prompt="Continue")
        # Codex names a thread "Continue" by itself; that is not a name.
        self.assertIsNone(label.current)
        self.assertEqual(label.update(prompt="Fix the flaky login test"), "Fix the flaky login test")
        self.assertIsNone(label.update(prompt="Now update the release notes"))
        self.assertEqual(label.update(auto="Login flake investigation"), "Login flake investigation")
        self.assertEqual(label.update(name="auth-refactor"), "auth-refactor")
        self.assertIsNone(label.update(auto="Something newer"))
        # Clearing the name falls back to the auto title.
        self.assertEqual(label.update(clear_name=True), "Something newer")


# Prompts Claude Code injects itself, as its UserPromptSubmit hook reports them.
HARNESS_PROMPTS = {
    "task-notification": (
        "<task-notification>\n<task-id>b7x</task-id>\n<status>completed</status>\n"
        "<summary>Background command finished with the full test run</summary>\n</task-notification>"
    ),
    "agent-message": '<agent-message from="a5df">\n[Subagent hand-back] The review found four medium issues\n</agent-message>',
    "system-reminder": "  <system-reminder>\nThe user has changed the working directory for this session\n</system-reminder>",
    "local-command-stdout": "<local-command-stdout>Compacted the conversation history for you</local-command-stdout>",
    "local-command-caveat": (
        "<local-command-caveat>Caveat: the messages below were generated by the user while running local "
        "commands.</local-command-caveat>"
    ),
    "unclosed": "<task-notification>\n" + "Background output that keeps going " * (INPUT_LIMIT // 20),
}


class TypedPromptTests(unittest.TestCase):
    def test_prompts_claude_code_injects_are_not_typed_prompts_or_labels(self) -> None:
        for kind, prompt in HARNESS_PROMPTS.items():
            with self.subTest(kind=kind):
                self.assertIsNone(typed_prompt(prompt))
                self.assertIsNone(SessionLabel().update(prompt=prompt))

    def test_a_slash_command_becomes_its_name_and_arguments(self) -> None:
        prompt = (
            "<command-message>review is running…</command-message>\n<command-name>/review</command-name>\n"
            "<command-args>152   high</command-args>"
        )

        self.assertEqual(typed_prompt(prompt), "/review 152 high")
        self.assertEqual(typed_prompt("<command-name>/clear</command-name>"), "/clear")
        self.assertIsNone(SessionLabel().update(prompt=prompt))

    def test_typed_prompts_pass_through_unchanged(self) -> None:
        for prompt in ("Fix the login bug", "<b>bold</b> is how HTML marks it", "Explain <task-notification> tags"):
            with self.subTest(prompt=prompt):
                self.assertEqual(typed_prompt(prompt), prompt)

    def test_filtering_a_huge_prompt_takes_linear_time(self) -> None:
        started = time.perf_counter()
        for prompt in ("<agent-message " + "<a" * 500_000, "<command-name>" + "<x>" * 500_000, "<" * 1_000_000):
            typed_prompt(prompt)
        self.assertLess(time.perf_counter() - started, 1.0)
