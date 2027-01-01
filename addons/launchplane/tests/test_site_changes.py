from contextlib import nullcontext
from dataclasses import replace
from http import HTTPStatus
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.exceptions import AccessError
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.git_host import Commit, GitHostError, MergeHost, MergeReadiness, MovedBase, NoMergeKey, OpenChange
from launchplane.judge import Work
from launchplane.record import Stands
from launchplane.secret_boundary import JsonValue

from .. import approved_merges, client_asks, merges, moves, pressed_merges, site_changes
from ..operations import Reply
from ..preview_idle import PreviewReading, preview_link
from ..reports import PRELAUNCH
from ..requests import MoveRequest, records
from .test_merges import BASE, BUILD, CHANGE, HEAD, LANDED, NOTHING, PRODUCT, TREE, UNSEEN, MergeFixture, review_client

OPENED = OpenChange(CHANGE.number, "Internal fix", "## Client test notes\n\nOrder totals include shipping.", HEAD)


class TestSiteChanges(MergeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.host.open_changes.return_value = [OPENED]
        self.reader = Mock(spec=MergeHost)
        self.reader.open_changes.return_value = [OPENED]
        self.reader.change.return_value = CHANGE
        self.reader.review_body.return_value = OPENED.body
        for target, value in (
            ("merge_host", Mock(return_value=nullcontext(self.host))),
            ("review_host", Mock(return_value=nullcontext(self.reader))),
            ("call_operation", self._list_in_worker),
            ("lane_host", Mock()),
        ):
            TestCase.enterContext(self, patch.object(site_changes, target, value))
        self.site: Any = self.product.with_user(self.admin)

    def _list_in_worker(self, _env: object, _operation: str, arguments: dict[str, JsonValue], **_options: float) -> Reply:
        return site_changes.read_open_changes(self.env(user=self.admin.ids[0], su=False), arguments)

    def _row(self) -> Any:  # noqa: ANN401 its computed fields have no static type
        self.request.session.uid = self.admin.ids[0]
        self.assertEqual(self.site.read_changes(), "")
        self.site.invalidate_recordset()
        row = self.site["site_changes"]
        row.invalidate_recordset()
        self.assertEqual(len(row), 1)
        return row

    def _show_version(self, head: str) -> None:
        self.host.open_changes.return_value = [replace(OPENED, head=head)]
        self.host.change.return_value = replace(CHANGE, head=head)

    def _shown(self) -> tuple[str, str, bool, bool]:
        row = self._row()
        return row.status, row.who, row.can_ask or row.can_ask_again, row.can_merge

    def test_a_change_says_who_acts_next_from_asking_until_the_client_agrees(self) -> None:
        client = self._assign_client()
        name = self.product["client_id"].display_name
        row = self._row()
        self.assertEqual((row.title, row.status), ("Order totals include shipping.", "ready_to_show"))
        self.assertEqual((row.who, row.can_ask, row.can_ask_again, row.can_merge), ("You", True, False, False))
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(row.action_ask()["params"]["message"], f"{name} is asked.")
            self.assertEqual(row.action_ask()["params"]["message"], f"{name} is already asked.")
            review = self.receipts.search([("change", "=", CHANGE.number)], order="id desc", limit=1)
            self.assertEqual(self._shown(), ("with_client", name, True, False))
            self._decide(client, review, approve=False)
            self.assertEqual(self._shown(), ("declined", "An agent", False, False))
            self._show_version(LANDED)
            self.assertEqual(self._shown(), ("declined", "An agent", False, False))
            self.host.same_change.return_value = False
            self.assertEqual(self._shown(), ("ready_to_show", "You", True, False))
            self.assertIn("declined", self._row().detail)
            fresh = self._open_review()
            self._decide(client, fresh, approve=False)
            self.assertEqual(self._row().action_ask()["params"]["message"], f"{name} said it isn't right.")
            self._show_version(HEAD)
            self._decide(client, self._open_review())
            self._show_version(LANDED)
            self.assertEqual(self._shown(), ("ready_to_show", "You", True, True))
            self.assertIn("an earlier version", self._row().detail)
            self.host.same_change.return_value = True
            self.assertEqual(self._shown(), ("approved", "Launchplane", False, True))
            self._show_version(HEAD)
        self.assertEqual(self._shown(), ("approved", "Launchplane", False, True))
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        self.assertEqual(self._shown(), ("approved", "Launchplane", False, False))
        self.assertIn(f"{name} said it looks right.", self._row().detail)
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.CONFLICT)
        self.assertEqual(self._shown(), ("in_progress", "An agent", False, False))
        self.assertIn(f"{name} said it looks right.", self._row().detail)

    def test_an_approved_change_names_a_person_only_when_launchplane_cannot_go_on(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._decide(client, review)
        for result, shown in (
            (merges.waiting("Bringing the change up to date.", "Launchplane"), ("approved", "Launchplane")),
            (merges.unknown("GitHub did not answer."), ("approved", "Launchplane")),
            (merges.behind(), ("approved", "Launchplane")),
            (merges.waiting(merges.BUILD_WAIT, "CI"), ("in_progress", "GitHub")),
            (merges.waiting("GitHub refused the update.", "Change author"), ("in_progress", "An agent")),
            (merges.waiting("GitHub refused the merge."), ("stuck", "You")),
        ):
            approved_merges.keep_waits(self.env.registry, review.ids, result)
            self.assertEqual(self._shown()[:2], shown, result.reason)
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        self.assertEqual(self._shown()[:2], ("approved", "Launchplane"))
        approved_merges.keep_waits(self.env.registry, review.ids, merges.waiting("GitHub refused the update.", "Change author"))
        self.assertEqual(self._shown()[:2], ("in_progress", "An agent"))

    def test_a_note_that_cannot_be_read_does_not_stop_the_question(self) -> None:
        self._assign_client()
        self.reader.review_body.side_effect = GitHostError("Host unavailable")
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._row().action_ask()
        self.assertFalse(self._open_review().title)

    def test_a_refused_ask_keeps_its_wake_up_and_shows_the_same_reason_as_the_check(self) -> None:
        self._assign_client()
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.REQUIREMENTS)
        self.host.checks_passed.return_value = False
        row = self._row()
        self.assertEqual((row.status, row.who, row.can_ask), ("in_progress", "An agent", False))
        action = row.action_ask()
        self.assertEqual((action or {})["target"], "new")
        self.assertIn(row.who, str(row.blocked))
        for shown in (row.detail, row.blocked):
            self.assertIn(site_changes.REASONS[merges.CHECKS_WAIT], shown)
        self.assertFalse(self.receipts.search_count([("change", "=", CHANGE.number)]))

    def test_an_internal_merge_needs_its_reason_and_lands_only_the_change_the_window_showed(self) -> None:
        self.product.production_use = PRELAUNCH
        self.host.open_changes.return_value = [replace(OPENED, body="## Client test notes\n\nNothing for the Client to test.")]
        row = self._row()
        self.assertEqual(row.title, OPENED.title)
        self.assertEqual((row.status, row.can_ask, row.can_merge), ("ready_to_merge", False, True))
        row.action_merge()
        self.assertEqual((row.blocked, row.asks_reason, row.ready_head), (False, True, HEAD))
        window = row.with_context(head=row.ready_head)
        window.action_confirm_merge()
        self.assertIn("Give the reason", str(row.blocked))
        self.host.change.return_value = replace(CHANGE, head=LANDED)
        row.action_merge()
        row.reason = "Only agents use this page."
        window.action_confirm_merge()
        self.assertFalse(row.ready_head)
        self.host.submit_merge.assert_not_called()
        self.host.change.return_value = CHANGE
        row.action_merge()
        self.assertFalse(row.reason)
        row.reason = "Only agents use this page."
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(window.action_confirm_merge()["tag"], "display_notification")
        self.assertEqual(self.receipts.search([("landed", "=", LANDED)]).reason, "Only agents use this page.")
        self.site.invalidate_recordset()
        self.assertFalse(self.site["site_changes"])

    def test_pressing_merge_on_a_change_that_is_only_behind_hands_it_to_launchplane(self) -> None:
        late = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        self.host.change.return_value = late
        self.assertEqual(self._shown(), ("ready_to_merge", "You", False, True))
        row = self._row()
        row.action_merge()
        self.assertEqual((row.blocked, row.asks_reason, row.ready_head), (False, True, HEAD))
        row.reason = "Only agents use this page."
        with patch.object(pressed_merges, "review_host", Mock(return_value=nullcontext(self.host))):
            told = row.with_context(head=row.ready_head).action_confirm_merge()
        self.assertEqual(told["tag"], "display_notification")
        self.assertTrue(pressed_merges.find_press(self.env, self.product, CHANGE.number))
        self.assertEqual(self._shown(), ("preparing", "Launchplane", False, False))
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.CONFLICT)
        self.assertEqual(self._shown(), ("in_progress", "An agent", False, False))
        self.host.change.return_value = CHANGE
        press = pressed_merges.find_press(self.env, self.product, CHANGE.number)
        press.write({"merge_wait": "GitHub refused the merge.", "merge_next_actor": "Administrator", "ended": "refused"})
        self.assertEqual(self._shown(), ("stuck", "You", False, True))
        press.write({"ended": "withdrawn"})
        self.assertEqual(self._shown(), ("ready_to_merge", "You", False, True), "One that was withdrawn leaves nothing on the page.")
        self.host.submit_merge.assert_not_called()

    def test_the_merge_window_still_works_when_another_change_lands_while_it_opens(self) -> None:
        row = self._row()
        self.host.rules.side_effect = MovedBase("The default branch moved.")
        row.action_merge()
        self.assertEqual((row.blocked, row.ready_head), (False, HEAD))

    def test_a_client_who_says_no_shows_over_an_earlier_press(self) -> None:
        client = self._assign_client()
        late = replace(UNSEEN, readiness=MergeReadiness.BEHIND)
        self.host.change.return_value = self.host.confirm_change.return_value = late
        self.host.open_changes.return_value = [replace(OPENED, body=NOTHING)]
        with patch.object(pressed_merges, "review_host", Mock(return_value=nullcontext(self.host))):
            pressed = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number, HEAD)
        self.assertEqual((pressed.outcome, self._shown()[:2]), ("updating", ("preparing", "Launchplane")))
        self.assertIn(self.product["client_id"].display_name, self._row().detail)
        self.host.change.return_value = UNSEEN
        self._decide(client, self._open_review(), approve=False)
        self.assertEqual(self._shown(), ("declined", "An agent", False, False))

    def test_a_change_with_nothing_to_test_says_why_nobody_is_asked_and_merges_without_a_reason(self) -> None:
        client = self._assign_client()
        name = self.product["client_id"].display_name
        self.host.change.return_value = self.host.confirm_change.return_value = UNSEEN
        self.host.open_changes.return_value = [replace(OPENED, body=NOTHING)]
        told = f"{name} isn't asked. The notes say there's nothing to test."
        self.assertEqual((*self._shown(), self._row().detail), ("ready_to_merge", "You", True, True, told))
        self.host.change.return_value = replace(UNSEEN, readiness=MergeReadiness.BEHIND)
        waits = f"{told} Launchplane updates it first."
        self.assertEqual((*self._shown(), self._row().detail), ("ready_to_merge", "You", False, True, waits))
        self.host.change.return_value = UNSEEN
        row = self._row()
        row.action_merge()
        self.assertEqual((row.blocked, row.asks_reason, row.ready_head), (False, False, HEAD))
        self._decide(client, self._open_review(), approve=False)
        self.assertEqual(self._shown(), ("declined", "An agent", False, False))
        # The next Client was never asked, but this change was not one to merge without asking.
        self.product["client_id"] = review_client(self.env, "later-client")["partner_id"]
        self.assertEqual(self._shown(), ("ready_to_show", "You", True, False))

    def _work(self) -> None:
        offline = patch.object(merges, "http", SimpleNamespace(request=None))
        with offline, patch.object(merges, "call_operation", side_effect=AssertionError("The worker has no session.")):
            client_asks.continue_asks(self.env.registry, Event())

    def _press_while_the_preview_starts(self) -> Any:  # noqa: ANN401 its computed fields have no static type
        row = self._row()
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self.assertIsNone(row.action_ask())
        return row

    def _end_preview_start(self, stands: Stands, work: Work = Work.MOVE) -> MoveRequest:
        lane = f"preview-{CHANGE.number}"
        start = {"product": PRODUCT, "product_id": self.product.id, "lane": lane, "work": work, "run": "1", "build": BUILD}
        return records(self.env, MoveRequest).create(start | {"stands": stands})

    def test_one_press_asks_when_the_preview_is_ready_with_no_page_open(self) -> None:
        self._assign_client()
        name = self.product["client_id"].display_name
        self._press_while_the_preview_starts()
        self.assertEqual(self._shown(), ("preparing", "Launchplane", False, False))
        self.assertIn(name, self._row().detail)
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self._work()
        self.assertFalse(self.receipts.search_count([("change", "=", CHANGE.number)]))
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.REQUIREMENTS)
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._work()
        self.host.checks_passed.assert_called()
        self.assertEqual(self._shown(), ("with_client", name, True, False))
        self.assertFalse(records(self.env, client_asks.ClientAsk).search_count([]))

    def test_a_waiting_ask_ends_for_a_newer_version_a_new_client_or_a_person_who_may_no_longer_ask(self) -> None:
        self._assign_client()
        asks = records(self.env, client_asks.ClientAsk)
        ready = patch.object(merges, "read_preview", return_value=PreviewReading(BUILD))
        self._press_while_the_preview_starts()
        self.host.change.return_value = replace(CHANGE, head=LANDED)
        with ready:
            self._work()
        self.assertEqual(self._shown()[:3], ("ready_to_show", "You", True))
        self.host.change.return_value = CHANGE
        self._press_while_the_preview_starts()
        other = review_client(self.env, "second-client")
        self.product.write({"client_id": other["partner_id"].id})
        with ready:
            self._work()
        self.assertEqual(self._shown()[:3], ("ready_to_show", "You", True))
        self.assertIn(client_asks.NEW_CLIENT, self._row().detail)
        self._press_while_the_preview_starts()
        asks.search([]).write({"actor_id": other.ids[0]})
        with ready:
            self._work()
        self.assertTrue(asks.search([]).stopped)
        self.assertFalse(self.receipts.search_count([("change", "=", CHANGE.number)]))

    def test_a_waiting_ask_never_overrules_an_answer(self) -> None:
        client = self._assign_client()
        self._press_while_the_preview_starts()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._decide(client, self._open_review(), approve=False)
            self._work()
        self.assertEqual(self._shown()[0], "declined")

    def test_a_cancelled_or_failed_start_says_so_and_the_next_press_starts_it_again(self) -> None:
        self._assign_client()
        self._press_while_the_preview_starts()
        accepted = SimpleNamespace(status_code=HTTPStatus.ACCEPTED)
        for stands, status, who, reason in (
            (Stands.FAILED, "in_progress", "An agent", merges.PREVIEW_FAILED),
            (Stands.CANCELLED, "ready_to_show", "You", merges.PREVIEW_CANCELLED),
        ):
            ended = self._end_preview_start(stands)
            with patch.object(merges, "read_preview", return_value=PreviewReading("")):
                self._work()
            self.assertEqual(self._shown()[:3], (status, who, True))
            self.assertIn(reason, self._row().detail)
            with patch.object(moves, "admit_request", return_value=accepted) as admit:
                self._press_while_the_preview_starts()
            (_, asked, key), _ = admit.call_args
            self.assertEqual((asked.lane, asked.run, key), (ended.lane, 1, f"restart-preview:{ended.id}"))
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self._work()
        self.assertEqual(self._shown()[0], "preparing")

    def test_an_ask_ends_when_its_start_failed_and_the_preview_slept_before_anyone_looked(self) -> None:
        self._assign_client()
        self._press_while_the_preview_starts()
        self._end_preview_start(Stands.FAILED)
        self._end_preview_start(Stands.DONE, Work.BEGIN_MAINTENANCE)
        asleep = patch.object(merges, "read_preview", return_value=PreviewReading("", paused=True))
        with asleep, patch.object(merges, "queue_wake") as wake:
            self._work()
        wake.assert_not_called()
        self.assertEqual(self._shown()[:3], ("in_progress", "An agent", True))
        self.assertIn(merges.PREVIEW_FAILED, self._row().detail)

    def test_an_ask_the_worker_first_looks_at_goes_past_a_start_cancelled_before_it(self) -> None:
        self._assign_client()
        cancelled = self._end_preview_start(Stands.CANCELLED)
        ask = {"product_id": self.product.id, "change": CHANGE.number, "head": HEAD, "client_id": self.product["client_id"].id}
        ask |= {"actor_id": self.admin.id, "ended_request": cancelled.id, "reason": merges.PREVIEW_CHECKING}
        asked = records(self.env, client_asks.ClientAsk).create([ask])
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self._work()
        self.assertEqual((asked.stopped, asked.started), (False, True))

    def test_a_cancelled_second_ask_leaves_the_question_with_the_client(self) -> None:
        self._assign_client()
        self._open_review()
        self._press_while_the_preview_starts()
        self.assertEqual(self._shown()[0], "preparing")
        self._end_preview_start(Stands.CANCELLED)
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self._work()
        name = self.product["client_id"].display_name
        self.assertEqual(self._shown(), ("with_client", name, True, False))

    def test_an_ask_that_stopped_for_a_draft_can_go_on_when_the_draft_is_ready(self) -> None:
        self._assign_client()
        self._press_while_the_preview_starts()
        self.host.change.return_value = self.reader.change.return_value = replace(CHANGE, state="draft")
        self._work()
        self.assertEqual(self._shown()[:2], ("in_progress", "An agent"))
        self.host.change.return_value = self.reader.change.return_value = CHANGE
        self.assertEqual(self._shown()[:3], ("ready_to_show", "You", True))

    def test_a_start_already_under_way_at_the_press_still_ends_the_ask_when_it_is_cancelled(self) -> None:
        self._assign_client()
        start = self._end_preview_start(Stands.WAITING)
        self._press_while_the_preview_starts()
        start.write({"stands": Stands.CANCELLED})
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            self._work()
        self.assertEqual(self._shown()[0], "ready_to_show")
        self.assertIn(merges.PREVIEW_CANCELLED, self._row().detail)

    def test_an_ask_kept_before_the_preview_could_start_requests_the_start_later_and_only_once(self) -> None:
        self._assign_client()
        row = self._row()
        with patch.object(merges, "read_preview", return_value=PreviewReading(None)):
            self.assertIsNone(row.action_ask())
        self.assertEqual(self._shown()[0], "preparing")
        with (
            patch.object(merges, "read_preview", return_value=PreviewReading("")),
            patch.object(merges, "keep_wake", return_value=True) as wake,
        ):
            self._work()
            self._work()
        wake.assert_called_once()
        with (
            patch.object(merges, "read_preview", return_value=PreviewReading("")),
            patch.object(
                merges,
                "wake_reason",
                side_effect=["Waiting for a readable host for preview-42.", "Waiting to confirm the open previews."],
            ),
        ):
            self._work()
            self.assertEqual(self._shown()[0], "preparing")
            self._work()
        self.assertEqual(self._shown()[0], "preparing")

    def test_a_decline_given_while_the_ask_is_prepared_stands(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self._press_while_the_preview_starts()

        def decline_meanwhile(*_reading: object) -> PreviewReading:
            review.write({"finished": True, "declined_by_id": client})
            return PreviewReading(BUILD)

        with patch.object(merges, "read_preview", side_effect=decline_meanwhile):
            self._work()
        self.assertEqual(self.receipts.search_count([("change", "=", CHANGE.number)]), 1)
        self.assertEqual(self._shown()[0], "declined")

    def test_a_preview_without_a_server_says_so_and_asks_after_one_is_picked(self) -> None:
        self._assign_client()
        with patch.object(site_changes, "lane_host", return_value=None):
            row = self._row()
            self.assertEqual((row.status, row.can_ask), ("ready_to_show", True))
            self.assertIn("Choose a server", row.detail)
            self.assertEqual((row.action_ask() or {})["target"], "new")
        self.assertTrue(row.blocked and row.needs_server)
        row.host_id = self.env["launchplane.host"].new({"name": "spare"})
        with (
            patch.object(type(self.product), "assign_lane_host") as assign,
            patch.object(merges, "read_preview", return_value=PreviewReading("")),
        ):
            self.assertIsNone(row.action_assign_server())
        assign.assert_called_once()
        self.assertEqual(self._shown()[0], "preparing")

    def test_a_reason_nobody_has_seen_before_follows_who_acts_next(self) -> None:
        self._assign_client()
        for actor, shown in (
            ("Administrator", ("stuck", "You")),
            ("Change author", ("in_progress", "An agent")),
            ("CI", ("in_progress", "GitHub")),
            ("CI or change author", ("in_progress", "An agent")),
            ("Reviewer", ("in_progress", "Reviewer")),
            ("Git host", ("in_progress", "GitHub")),
        ):
            with patch.object(site_changes, "check_readiness", return_value=merges.waiting("Something new.", actor)):
                self.assertEqual(self._shown()[:2], shown)
                self.assertIn("Something new.", self._row().detail)

    def test_a_kept_ask_waits_for_you_only_when_the_worker_has_stopped_and_you_can_act(self) -> None:
        self._assign_client()
        self._press_while_the_preview_starts()
        ask = records(self.env, client_asks.ClientAsk).search([])
        for reason, actor, stopped, shown in (
            ("Something new.", "Administrator", False, ("preparing", "Launchplane")),
            (merges.HOST_CHECKING, "Git host", False, ("in_progress", "GitHub")),
            ("Something new.", "Administrator", True, ("stuck", "You")),
            ("Something new.", "Change author", True, ("in_progress", "An agent")),
            (merges.BUILD_WAIT, "CI", True, ("in_progress", "GitHub")),
            (merges.CHECKS_WAIT, "CI or change author", True, ("ready_to_show", "You")),
            (merges.QUESTION_CHANGED, "Administrator", True, ("ready_to_show", "You")),
            (merges.NEEDS_SERVER, "Administrator", True, ("ready_to_show", "You")),
        ):
            ask.write({"reason": reason, "next_actor": actor, "stopped": stopped})
            self.assertEqual(self._shown()[:2], shown, (reason, actor, stopped))

    def test_a_site_without_the_merge_app_still_lists_its_changes(self) -> None:
        self._assign_client()
        with patch.object(site_changes, "merge_host", side_effect=NoMergeKey):
            self.assertEqual(self._shown(), ("ready_to_show", "You", True, False))
            self.reader.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
            self.assertEqual(self._shown()[0], "stuck")
            self.assertIn("can't read this change's checks", self._row().detail)
        self.reader.checks_passed.assert_not_called()

    def test_a_change_launchplane_may_not_touch_shows_why_and_no_buttons(self) -> None:
        self._assign_client()
        self.product["description"] = dict(self.product["description"]) | {
            "single_instance": True,
            "health_path": "/health",
            "port": 8787,
        }
        status, who, can_ask, can_merge = self._shown()
        self.assertEqual(status, "stuck")
        self.assertIn("no preview for a Client to review", self._row().detail)
        self.assertEqual((who, can_ask, can_merge), ("You", False, False))

    def test_launchplanes_own_changes_wait_for_an_agent_and_offer_no_buttons(self) -> None:
        for module in (merges, site_changes):
            TestCase.enterContext(self, patch.object(module, "CONTROL_PRODUCT", PRODUCT))
        self.assertEqual(self._shown(), ("in_progress", "An agent", False, False))
        self._assign_client()
        self.assertEqual(self._shown(), ("in_progress", "An agent", False, False))

    def test_opening_a_change_shows_it_and_only_the_merge_window_can_merge(self) -> None:
        self.product.production_use = PRELAUNCH
        row = self._row()
        window = row.action_merge()["views"][0][0]
        self.assertNotIn("action_confirm_merge", row.get_view(view_type="form")["arch"])
        self.assertIn("action_confirm_merge", row.get_view(window, "form")["arch"])

    def test_a_closed_change_leaves_the_list_and_a_failed_read_says_so(self) -> None:
        self._row()
        self.host.open_changes.side_effect = merges.GitHostError("GitHub did not answer.")
        self.assertEqual(self.site.read_changes(), "GitHub did not answer.")
        self.host.open_changes.side_effect = None
        self.host.open_changes.return_value = []
        self.assertEqual(self.site.read_changes(), "")
        self.site.invalidate_recordset()
        self.assertFalse(self.site["site_changes"])

    def test_only_a_preview_that_can_open_gets_a_link(self) -> None:
        self._end_preview_start(Stands.FAILED)
        self.assertFalse(self._row().preview)
        self._end_preview_start(Stands.DONE)
        self.assertEqual(self._row().preview, preview_link(PRODUCT, CHANGE.number))
        self._end_preview_start(Stands.DONE, Work.RETIRE)
        self.assertFalse(self._row().preview)

    def test_one_administrators_window_never_reaches_another_and_a_client_reads_nothing(self) -> None:
        row = self._row()
        other: Any = new_test_user(self.env, login="second-admin", groups="base.group_system")  # pyright: ignore[reportUnknownVariableType]
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(other).read(["title"])
        client = self._assign_client()
        self.request.session.uid = client
        with cast(TestCase, self).assertRaises(AccessError):
            self.site.with_user(client).read_changes()
        with cast(TestCase, self).assertRaises(AccessError):
            self.site.with_user(client).read(["site_changes"])
