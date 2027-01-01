import json
import os
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import DEFAULT, Mock, patch

from odoo import fields, models
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.container_host import PreviewRoom
from launchplane.git_host import (
    Change,
    Commit,
    GitHostError,
    MergeReadiness,
    MergeRefused,
    MovedBase,
    NoMergeKey,
    OpenChange,
    PreviewSigns,
)
from launchplane.host_secrets import HostSecrets
from launchplane.instance import ProxySeen
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import SITE_ARCHIVED, Gate, Stands

from .. import approved_merges, client_asks, event_intake, merges, pressed_merges, preview_idle
from ..people import SEAT
from ..preview_idle import PreviewReading
from ..requests import LaneRegistration, MoveRequest, records
from ..store import EVENT_ACTOR, ROOM_WAIT, RequestStore, check_event_requests
from .test_merges import BASE, BUILD, CHANGE, FIXTURE, HEAD, LANDED, PRODUCT, SOURCE, TREE, MergeFixture

UPDATED = "f" * 40
BEHIND = replace(CHANGE, readiness=MergeReadiness.BEHIND)


def same_or_default(reviewed: str, head: str, _target: str) -> object:
    return True if head == reviewed else DEFAULT


class TestApprovedMerges(MergeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.host.checks_running.return_value = False
        self.host.was_only_updated.return_value = False
        self.host.was_only_updated.side_effect = same_or_default
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.now = {CHANGE.number: CHANGE}
        self.host.change.side_effect = self._read_change
        self.host.open_changes.side_effect = self._open_changes
        self.host.submit_merge.side_effect = self._land
        TestCase.enterContext(self, patch.object(approved_merges, "merge_host", Mock(return_value=nullcontext(self.host))))
        TestCase.enterContext(self, patch.object(pressed_merges, "review_host", Mock(return_value=nullcontext(self.host))))

    def _read_change(self, number: int) -> Change:
        return self.now[number]

    def _read_only_later(self, number: int) -> Change:
        if number == CHANGE.number:
            raise GitHostError("GitHub did not answer.")
        return self.now[number]

    def _open_changes(self) -> list[OpenChange]:
        return [OpenChange(each.number, each.title, "", each.head) for each in self.now.values() if not each.merged]

    def _land(self, change: Change) -> None:
        self.now[change.number] = replace(change, merged=True, state="closed", candidate=LANDED)

    # The worker's pass. It has no request, and nobody is signed in.
    def _work(self) -> bool:
        with patch.object(merges, "http", SimpleNamespace(request=None)):
            return approved_merges.merge_approved_changes(self.env.registry, SOURCE.repository, FIXTURE.repository_id, Event())

    def test_the_worker_merges_what_the_client_approved_and_records_whose_approval_it_was(self) -> None:
        review = self._approved()
        [wake] = event_intake.pending_wakes(self.env.registry)
        self.assertEqual((wake.repository, wake.repository_id), (SOURCE.repository, FIXTURE.repository_id))
        self.host.submit_merge.assert_not_called()
        self.assertFalse(self._work())
        self.assertFalse(self._work())
        self.host.submit_merge.assert_called_once_with(CHANGE)
        receipt = self.receipts.search([("landed", "=", LANDED), ("tree", "!=", False)])
        self.assertEqual((receipt["review_id"], receipt.reason), (review, "The Client approved this change."))
        self.assertEqual(review.landed, LANDED)

    def test_nothing_merges_without_a_standing_approval_from_the_current_client(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self._work()
        self._decide(client, review, approve=False)
        self._work()
        self.host.same_change.return_value = False
        self.now[CHANGE.number] = replace(CHANGE, head=UPDATED)
        fresh = self._open_review()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._decide(client, fresh)
        self.product["client_id"] = self.env.ref("base.public_user")["partner_id"].id
        self._work()
        self.product["client_id"] = self.admin["partner_id"].id
        self._work()
        self.host.submit_merge.assert_not_called()

    def test_an_approval_taken_back_never_merges_even_while_the_checks_are_read(self) -> None:
        review = self._approved()
        client = review["approved_by_id"].id

        def take_back(_change: Change) -> None:
            self.assertEqual(self._decide(client, review, approve=False).outcome, "declined")

        self.host.confirm_change.side_effect = take_back
        self._work()
        self.host.confirm_change.side_effect = None
        self._work()
        self.host.submit_merge.assert_not_called()
        self.assertTrue(merges.is_current_decline(review))

    def test_an_approval_cannot_be_taken_back_once_the_merge_is_sent_and_a_lost_answer_never_merges_twice(self) -> None:
        review = self._approved()
        client = review["approved_by_id"].id

        def lose_answer(change: Change) -> None:
            self._land(change)
            raise GitHostError("The connection was lost.")

        self.host.submit_merge.side_effect = lose_answer
        self.assertTrue(self._work())
        late = self._decide(client, review, approve=False)
        self.assertEqual((late.status, late.reason), (HTTPStatus.CONFLICT, merges.ALREADY_MERGING))
        self.assertFalse(self._work())
        self.assertEqual(review.landed, LANDED)
        self.host.submit_merge.assert_called_once()

    def test_a_landing_that_could_not_be_verified_is_verified_on_a_later_look(self) -> None:
        review = self._approved()
        landed = self.host.landed.return_value
        self.host.landed.return_value = None
        self.assertTrue(self._work())
        self.assertFalse(review.landed)
        late = self._decide(review["approved_by_id"].id, review, approve=False)
        self.assertEqual(late.reason, merges.ALREADY_MERGING)
        self.host.landed.return_value = landed
        self._work()
        self.assertEqual(review.landed, LANDED)
        self.host.submit_merge.assert_called_once()

    def test_a_change_behind_main_is_brought_up_to_date_and_merges_with_the_same_content(self) -> None:
        review = self._approved()
        self.now[CHANGE.number] = BEHIND
        self.assertTrue(self._work())
        self.host.update_branch.assert_called_once_with(BEHIND)
        updated = replace(CHANGE, base=TREE, head=UPDATED, readiness=MergeReadiness.CHECKS)
        self.now[CHANGE.number] = updated
        self.host.checks_running.return_value = True
        self.assertTrue(self._work())
        self.host.submit_merge.assert_not_called()
        ready = replace(updated, readiness=MergeReadiness.READY)
        self.now[CHANGE.number] = ready
        self.host.merge_base.return_value = TREE
        self.host.commit.return_value = Commit(CHANGE.candidate, TREE, (TREE, UPDATED))
        self.host.landed.return_value = Commit(LANDED, TREE, (TREE, UPDATED))
        self.assertFalse(self._work())
        self.host.submit_merge.assert_called_once_with(ready)
        self.host.same_change.assert_called_with(BASE, HEAD, TREE, UPDATED, strict=False)
        self.assertEqual(review.landed, LANDED)

    def _waiting(self) -> pressed_merges.PressedMerge:
        return pressed_merges.waiting_presses(self.env, self.product)

    def _press(self) -> merges.Result:
        return merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number, HEAD, "Only agents see it.")

    def _show_updated(self, readiness: MergeReadiness) -> Change:
        self.host.was_only_updated.return_value = True
        self.host.merge_base.return_value = TREE
        self.host.commit.return_value = Commit(CHANGE.candidate, TREE, (TREE, UPDATED))
        self.host.landed.return_value = Commit(LANDED, TREE, (TREE, UPDATED))
        self.now[CHANGE.number] = updated = replace(CHANGE, base=TREE, head=UPDATED, readiness=readiness)
        return updated

    def test_one_press_on_a_change_behind_main_updates_it_and_merges_it_once_its_checks_pass(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self.assertEqual(self._press().outcome, "updating")
        self.host.update_branch.assert_not_called()
        self.assertTrue(event_intake.pending_wakes(self.env.registry))
        self.assertTrue(self._work())
        self.host.update_branch.assert_called_once_with(BEHIND)
        self._show_updated(MergeReadiness.CHECKS)
        self.host.checks_running.return_value = True
        self.assertTrue(self._work())
        self.host.submit_merge.assert_not_called()
        ready = self._show_updated(MergeReadiness.READY)
        self.assertFalse(self._work())
        self.assertFalse(self._work())
        self.host.submit_merge.assert_called_once_with(ready)
        receipt = self.receipts.search([("landed", "=", LANDED)])
        self.assertEqual((receipt.reason, receipt["actor_id"]), ("Only agents see it.", self.admin))
        self.assertFalse(self._waiting())

    def test_a_change_that_lands_while_a_pressed_one_is_checked_does_not_lose_the_press(self) -> None:
        self.host.confirm_change.side_effect = MovedBase("The default branch moved.")
        self.assertEqual(self._press().outcome, "updating")
        self.now[CHANGE.number] = BEHIND
        self._work()
        self.host.update_branch.assert_called_once_with(BEHIND)
        self.host.submit_merge.assert_not_called()

    def test_a_press_never_merges_what_somebody_pushed_afterward(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._press()
        self._show_updated(MergeReadiness.READY)
        self.host.same_change.return_value = False
        self.assertFalse(self._work())
        self.assertFalse(self._waiting())
        self.host.submit_merge.assert_not_called()

    def _assert_press_is_dropped(self, what: str) -> None:
        self.assertFalse(self._work())
        self.assertFalse(self._waiting(), what)
        self.host.submit_merge.assert_not_called()
        self.host.update_branch.assert_not_called()

    def test_a_press_counts_only_for_the_content_target_and_repository_it_was_made_on(self) -> None:
        self.host.was_only_updated.return_value = True
        self.now[CHANGE.number] = BEHIND
        self.assertEqual(self._press().outcome, "updating")
        self.host.merge_base.return_value = TREE
        self.host.same_change.return_value = False
        self._assert_press_is_dropped("The same version can carry other content once its base moved.")
        self.host.same_change.assert_called_with(BASE, HEAD, TREE, HEAD, strict=True)
        self.host.same_change.return_value = True
        self.assertEqual(self._press().outcome, "updating")
        self.now[CHANGE.number] = replace(CHANGE, target="next", default_branch="next")
        self._assert_press_is_dropped("The change now goes somewhere else.")
        self.now[CHANGE.number] = BEHIND
        self.assertEqual(self._press().outcome, "updating")
        self.now[CHANGE.number] = CHANGE
        self.host.identity = FIXTURE.model_copy(update={"repository_id": 99})
        self._assert_press_is_dropped("Another repository took over the name.")

    def test_a_press_survives_a_comparison_github_could_not_answer(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._press()
        self._show_updated(MergeReadiness.READY)

        def fail_to_compare(*_versions: str, strict: bool = False) -> bool:
            if strict:
                raise GitHostError("GitHub did not answer.")
            return False

        self.host.same_change.side_effect = fail_to_compare
        self.assertTrue(self._work())
        self.host.submit_merge.assert_not_called()
        self.host.same_change.side_effect = None
        self.assertFalse(self._work())
        self.host.submit_merge.assert_called_once()

    def test_an_older_look_never_ends_a_newer_press(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._press()
        newer = replace(BEHIND, head=UPDATED)

        def press_again(*_versions: str, **_options: bool) -> bool:
            self.now[CHANGE.number] = newer
            merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number, UPDATED, "Pressed again.")
            return False

        self.host.same_change.side_effect = press_again
        self._work()
        self.assertEqual(self._waiting().reason, "Pressed again.")

    def test_a_bot_gets_the_regular_look_too(self) -> None:
        with (
            patch.object(event_intake.RequestStore, "is_bot", return_value=True),
            patch.object(event_intake.git_host, "has_reader", return_value=True),
            patch.object(event_intake.git_host, "reader", return_value=nullcontext(None)),
            patch.object(event_intake.git_host, "repository_id", return_value=FIXTURE.repository_id),
            patch.object(event_intake.git_host, "preview_signs", return_value=frozenset()),
            patch.object(event_intake, "keep_wake", side_effect=[False, True]) as wake,
        ):
            seen: dict[int, PreviewSigns] = {}
            for _ in range(3):
                event_intake.wake_previews(self.env.registry, self.product.ids[0], seen)
            # A refused wake is asked for again, and a kept one isn't.
            self.assertEqual(wake.call_count, 2)

    def test_a_press_never_stands_in_for_a_client(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._assign_client()
        self.assertEqual(self._press().reason, merges.ASK_FIRST)
        self.assertFalse(self._waiting())
        self.product["client_id"] = self.admin["partner_id"].id
        self.assertEqual(self._press().outcome, "updating")
        self.product["client_id"] = self.env.ref("base.public_user")["partner_id"].id
        self._show_updated(MergeReadiness.READY)
        self._work()
        self.host.submit_merge.assert_not_called()

    def test_asking_the_client_ends_an_earlier_press(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._press()
        self._assign_client()
        self._open_review()
        self.now[CHANGE.number] = CHANGE
        self._work()
        self.assertFalse(self._waiting())
        self.host.submit_merge.assert_not_called()

    def test_a_press_is_kept_while_github_works_out_again_whether_the_change_can_merge(self) -> None:
        self.now[CHANGE.number] = replace(CHANGE, readiness=MergeReadiness.UNKNOWN)
        with patch.object(merges, "MERGEABILITY_RECHECK_DELAY", 0):
            self.assertEqual(self._press().outcome, "updating")
            self.assertTrue(self._work())
        self.host.submit_merge.assert_not_called()
        self.now[CHANGE.number] = CHANGE
        self._work()
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_a_press_ends_with_the_right_to_merge_and_with_the_change(self) -> None:
        self.now[CHANGE.number] = BEHIND
        self._press()
        self._show_updated(MergeReadiness.READY)
        with patch.object(pressed_merges, "can_say_ready", return_value=False):
            self.assertFalse(self._work())
        self.host.submit_merge.assert_not_called()
        self.assertFalse(self._waiting())
        self.now[CHANGE.number] = BEHIND
        self._press()
        self.assertTrue(self._waiting())
        self.now[CHANGE.number] = replace(BEHIND, state="closed")
        self.assertFalse(self._work())
        self.assertFalse(self._waiting())

    def test_an_approved_change_merges_while_its_preview_makes_way_for_the_updated_version(self) -> None:
        name, lane = str(self.product.name), f"preview-{CHANGE.number}"
        registration = records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": lane})
        base = {"product": name, "product_id": self.product.id, "lane": lane, "lane_id": registration.id, "asked_by": EVENT_ACTOR}
        update = records(self.env, MoveRequest).create(base | {"work": Work.MOVE, "build": BUILD, "error": ROOM_WAIT})
        host, proxy = Mock(), Mock()
        awake = {(name, lane): (500, datetime.now(UTC))}
        host.room_for_previews.return_value = PreviewRoom(0, {(name, "testing"): 500}, awake)
        host.storage.is_nearly_full.return_value = False
        host.read_log_since.return_value = ""
        proxy.read.return_value = ProxySeen(True, True)
        store = RequestStore(self.env.registry, Gate(HostSecrets()))
        with patch.object(store, "transaction", side_effect=lambda: nullcontext(self.env)):
            self.assertTrue(preview_idle.has_room(store, host, proxy, update.ids[0]), "The server has room for one copy.")
        update.write({"stands": Stands.WORKING, "error": False})
        review = self._approved()
        self.assertFalse(self._work())
        self.assertEqual(review.landed, LANDED)
        self.assertEqual(update.stands, Stands.WORKING, "The merge leaves the preview's own work alone.")
        check_event_requests(update, Work.RETIRE)  # Closing the change is not refused either.

    def test_the_client_is_asked_again_when_only_the_update_changed_the_content(self) -> None:
        review = self._approved()
        self.now[CHANGE.number] = replace(CHANGE, head=UPDATED)
        self.host.commit.return_value = Commit(CHANGE.candidate, TREE, (BASE, UPDATED))
        self.host.same_change.return_value = False
        asks = records(self.env, client_asks.ClientAsk)
        self.host.was_only_updated.return_value = False
        self.assertFalse(self._work())
        self.assertFalse(asks.search_count([]))
        self.host.was_only_updated.return_value = True
        # Main moved again first. The Client is asked once the change is up to date and green, not before.
        self.now[CHANGE.number] = late = replace(BEHIND, head=UPDATED)
        self.assertTrue(self._work())
        self.host.update_branch.assert_called_once_with(late)
        self.assertFalse(asks.search_count([]))
        self.now[CHANGE.number] = replace(CHANGE, head=UPDATED)
        self._work()
        self._work()
        asks.search([]).ensure_one().write({"stopped": True, "next_actor": "CI"})
        self._work()
        ask = asks.search([]).ensure_one()
        self.assertFalse(ask.stopped)
        self.assertEqual((ask.head, ask["actor_id"], ask["client_id"]), (UPDATED, self.admin, review["client_id"]))
        self.host.submit_merge.assert_not_called()

    def test_after_an_undone_decline_the_one_who_asked_first_asks_again(self) -> None:
        client = self._assign_client()
        self._decide(client, review := self._open_review(), approve=False)
        merges.undo_answer(self.env(user=client, su=False), review.ids[0])
        reopened = merges.current_review(self.env, self.product, CHANGE.number)
        self.assertEqual(reopened["actor_id"].id, client)
        self.assertEqual(client_asks.last_asker(reopened), self.admin)
        left = new_test_user(self.env, login="left-admin", groups="base.group_system")  # pyright: ignore[reportUnknownVariableType]
        reopened["actor_id"] = left
        left["active"] = False
        self.assertEqual(client_asks.last_asker(reopened), self.admin)

    def test_the_seat_sees_why_a_newer_version_was_not_asked_about_and_not_the_older_approval(self) -> None:
        review = self._approved()
        wait = merges.waiting("Waiting for a verified build of this change.", "CI")
        client_asks.keep_ask(self.product, self.product["client_id"], CHANGE.number, UPDATED, 0, wait)
        ask = records(self.env, client_asks.ClientAsk).search([]).ensure_one()
        ask.write({"stopped": True})
        shown = client_asks.describe_question(self.product, CHANGE.number)
        self.assertEqual((shown["did"], shown["waiting"], shown["head"]), ("Not asked", wait.reason, UPDATED))
        seat = self.env(user=self._seat(self.product.ids).ids[0], su=False)
        client_asks.ask_from_seat(seat, PRODUCT, CHANGE.number, HEAD)
        self.assertEqual(client_asks.describe_question(self.product, CHANGE.number)["did"], "The Client approved it")
        client_asks.keep_ask(self.product, self.product["client_id"], CHANGE.number, UPDATED, 0, wait)
        records(self.env, client_asks.ClientAsk).search([]).write({"stopped": True})
        self._decide(review["approved_by_id"].id, review, approve=False)
        self.assertEqual(client_asks.describe_question(self.product, CHANGE.number)["did"], "The Client said it isn't right")

    def test_a_push_after_the_approval_is_neither_updated_nor_merged(self) -> None:
        self._approved()
        self.now[CHANGE.number] = replace(BEHIND, head=UPDATED)
        self.host.same_change.return_value = False
        self.assertFalse(self._work())
        self.host.update_branch.assert_not_called()
        self.host.submit_merge.assert_not_called()

    def test_only_one_late_change_is_updated_at_a_time_and_none_while_checks_run(self) -> None:
        self._approved()
        later = replace(CHANGE, number=CHANGE.number + 1)
        self.receipts.create(
            {
                "repository": str(FIXTURE.repository_id),
                "product_id": self.product.id,
                "client_id": self.product["client_id"].id,
                "approved_by_id": self.product["client_id"]["user_ids"].id,
                "change": later.number,
                "target": later.target,
                "head": HEAD,
                "base": BASE,
                "preview_build": BUILD,
                "reason": "Review",
                "actor_id": self.admin.id,
                "finished": False,
            }
        )
        self.now = {CHANGE.number: BEHIND, later.number: replace(later, readiness=MergeReadiness.BEHIND)}
        self.assertTrue(self._work())
        self.host.update_branch.assert_called_once_with(BEHIND)
        self.now[CHANGE.number] = replace(CHANGE, readiness=MergeReadiness.CHECKS)
        self.host.checks_running.return_value = True
        self.assertTrue(self._work())
        self.host.update_branch.assert_called_once()
        self.host.checks_running.return_value = False
        self.host.change.side_effect = self._read_only_later
        self.assertTrue(self._work())
        self.host.change.side_effect = self._read_change
        self.assertEqual(self.host.update_branch.call_args.args, (self.now[later.number],))

    def test_a_real_obstacle_is_left_for_the_next_event_and_an_outage_is_tried_again(self) -> None:
        self._approved()
        for blocked in (
            replace(CHANGE, readiness=MergeReadiness.CONFLICT),
            replace(CHANGE, readiness=MergeReadiness.CHECKS),
            replace(CHANGE, state="draft"),
        ):
            self.now[CHANGE.number] = blocked
            self.assertFalse(self._work(), blocked)
            shown = client_asks.describe_question(self.product, CHANGE.number)
            self.assertEqual(shown["next_actor"], "CI or change author" if blocked.readiness == "checks" else "Change author")
        self.host.open_changes.side_effect = GitHostError("GitHub did not answer.")
        self.assertTrue(self._work())
        self.host.open_changes.side_effect = NoMergeKey
        self.assertFalse(self._work())
        waits = client_asks.describe_question(self.product, CHANGE.number)
        self.assertEqual((waits["waiting"], waits["next_actor"]), ("An administrator has to look at this.", "Administrator"))
        self.host.open_changes.side_effect = self._open_changes
        self.now[CHANGE.number] = CHANGE
        self.host.submit_merge.side_effect = MergeRefused("The git host refused the merge.")
        self.assertFalse(self._work())
        self.host.submit_merge.side_effect = self._land
        self.assertFalse(self._work())
        self.assertTrue(self.now[CHANGE.number].merged)

    def test_an_unreadable_product_never_stops_the_worker(self) -> None:
        self._approved()
        with patch.object(approved_merges, "publisher_for", side_effect=ProductError("The description can't be read.")):
            self.assertTrue(self._work())

    def test_a_decline_stands_for_every_way_of_asking_until_it_is_undone_or_the_change_changes(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self._decide(client, review, approve=False)
        seat = self._seat(self.product.ids)
        updated = replace(CHANGE, base=TREE, head=UPDATED)
        for change in (CHANGE, updated):
            self.now[CHANGE.number] = change
            for actor in (self.admin, seat):
                self.request.session.uid = self.admin.ids[0]
                with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
                    asked = merges.prepare_review(self.env(user=actor.ids[0], su=False), PRODUCT, CHANGE.number)
                self.assertEqual((asked.review, asked.reason), (None, merges.CLIENT_DECLINED), (change.head, actor))
        self.now[CHANGE.number] = replace(updated, head=LANDED)
        self.host.same_change.return_value = False
        self.assertTrue(self._open_review())
        self.host.submit_merge.assert_not_called()

    def test_an_undone_approval_asks_again_and_merges_nothing(self) -> None:
        review = self._approved()
        client = review["approved_by_id"].id

        def undo(_change: Change) -> None:
            self.request.session.uid = client
            undone = merges.undo_answer(self.env(user=client, su=False), review.ids[0])
            self.assertEqual((undone.outcome, bool(undone.review)), ("review_reopened", True))

        self.host.confirm_change.side_effect = undo
        self._work()
        self.host.confirm_change.side_effect = None
        self._work()
        self.host.submit_merge.assert_not_called()
        reopened = merges.current_review(self.env, self.product, CHANGE.number)
        self.assertEqual(merges.client_says(reopened), merges.Said.ASKED)
        self.assertFalse(merges.can_undo_answer(review, client))
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self._decide(client, reopened)
        self.now[CHANGE.number] = replace(CHANGE, merged=True, state="closed", candidate=LANDED)
        late = merges.undo_answer(self.env(user=client, su=False), reopened.ids[0])
        self.assertEqual(late.reason, merges.ALREADY_MERGING)

    def test_an_undo_of_looks_right_never_takes_back_a_later_not_right(self) -> None:
        review = self._approved()
        client = review["approved_by_id"].id

        def decline_meanwhile(number: int) -> Change:
            self.host.change.side_effect = self._read_change
            self.assertEqual(self._decide(client, review, approve=False).outcome, "declined")
            return self._read_change(number)

        self.host.change.side_effect = decline_meanwhile
        self.request.session.uid = client
        self.assertEqual(merges.undo_answer(self.env(user=client, su=False), review.ids[0]).status, HTTPStatus.CONFLICT)
        self.assertEqual(merges.client_says(review), merges.Said.DECLINED)

    def test_a_decline_undone_after_an_update_asks_again_about_the_updated_version(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self._decide(client, review, approve=False)
        self.now[CHANGE.number] = replace(CHANGE, base=TREE, head=UPDATED)
        self.request.session.uid = client
        undone = merges.undo_answer(self.env(user=client, su=False), review.ids[0])
        self.assertEqual((undone.outcome, undone.next_actor), ("review_reopened", "Launchplane"))
        self.assertIsNone(merges.standing_decline(self.env, self.host, self.product, self.now[CHANGE.number]))
        ask = records(self.env, client_asks.ClientAsk).search([]).ensure_one()
        self.assertEqual((ask.head, ask["actor_id"]), (UPDATED, self.admin))
        with (
            patch.object(merges, "http", SimpleNamespace(request=None)),
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
        ):
            client_asks.continue_asks(self.env.registry, Event())
        self.assertEqual(merges.client_says(merges.current_review(self.env, self.product, CHANGE.number)), merges.Said.ASKED)

    def test_nothing_is_merged_updated_or_asked_while_a_site_is_archived_and_its_approval_goes_on_afterward(self) -> None:
        review = self._approved()
        seat = self.env(user=self._seat(self.product.ids).ids[0], su=False)
        self.product["active"] = False
        self._work()
        self.host.open_changes.assert_not_called()
        self.assertEqual(self._merge().reason, SITE_ARCHIVED)
        asked = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual((asked.review, asked.reason), (None, SITE_ARCHIVED))
        answer = client_asks.ask_from_seat(seat, PRODUCT, CHANGE.number, UPDATED)
        self.assertEqual((answer.status_code, SITE_ARCHIVED in answer.get_data(as_text=True)), (HTTPStatus.CONFLICT, True))
        self.host.submit_merge.assert_not_called()
        self.product["active"] = True
        self._work()
        self.host.submit_merge.assert_called_once_with(CHANGE)
        self.assertEqual(review.landed, LANDED)

    def test_archiving_a_site_stops_a_merge_that_is_already_being_prepared(self) -> None:
        self._approved()

        def archive(*_change: object) -> None:
            self.product["active"] = False

        self.host.confirm_change.side_effect = archive
        self._work()
        self.host.submit_merge.assert_not_called()
        self.product["active"] = True
        self.now[CHANGE.number] = BEHIND

        def archive_and_list() -> list[OpenChange]:
            archive()
            return self._open_changes()

        self.host.open_changes.side_effect = archive_and_list
        self._work()
        self.host.update_branch.assert_not_called()

    def test_an_approval_that_no_longer_fits_asks_again_once_the_site_is_back_and_not_before(self) -> None:
        self._approved()
        self.now[CHANGE.number] = replace(CHANGE, head=UPDATED)
        self.host.commit.return_value = Commit(CHANGE.candidate, TREE, (BASE, UPDATED))
        self.host.same_change.return_value = False
        self.host.was_only_updated.return_value = True
        asks = records(self.env, client_asks.ClientAsk)
        self.product["active"] = False
        self._work()
        self.assertFalse(asks.search_count([]))
        self.product["active"] = True
        self._work()
        ask = asks.search([]).ensure_one()
        self.assertEqual(ask.head, UPDATED)
        # A question that waits for its preview rests with its site, and goes on with it.
        for active in (False, True):
            self.product["active"] = active
            with (
                patch.object(merges, "http", SimpleNamespace(request=None)),
                patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
            ):
                client_asks.continue_asks(self.env.registry, Event())
            self.assertEqual(bool(ask.exists()), not active)
        self.assertEqual(merges.client_says(merges.current_review(self.env, self.product, CHANGE.number)), merges.Said.ASKED)
        self.host.submit_merge.assert_not_called()

    def test_a_comparison_that_cannot_be_made_never_lifts_a_decline(self) -> None:
        client = self._assign_client()
        self._decide(client, self._open_review(), approve=False)
        self.host.same_change.side_effect = GitHostError("Could not compare the two versions of this change.")
        self.request.session.uid = self.admin.ids[0]
        asked = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual((asked.review, asked.status), (None, HTTPStatus.SERVICE_UNAVAILABLE))

    def test_a_second_caller_at_the_same_moment_never_sends_the_merge_again(self) -> None:
        self._approved()
        landed_meanwhile: list[merges.Result] = []

        def land_first(_change: Change) -> None:
            self.host.confirm_change.side_effect = None
            landed_meanwhile.append(self._merge())

        self.host.confirm_change.side_effect = land_first
        self.request.session.uid = self.admin.ids[0]
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.assertEqual([each.landed for each in landed_meanwhile], [LANDED])
        self.host.submit_merge.assert_called_once()

    def test_only_the_newest_question_can_be_answered(self) -> None:
        client = self._assign_client()
        old = self._open_review()
        first = self.product["client_id"]
        self.product["client_id"] = self.env.ref("base.public_user")["partner_id"].id
        self._open_review()
        self.product["client_id"] = first.id
        self.assertEqual(self._decide(client, old, approve=False).reason, merges.REVIEW_ENDED)
        fresh = self._open_review()
        self.assertEqual(self.receipts.search([("finished", "=", False)]), fresh)
        # A question left open by an earlier version of Launchplane.
        old.finished = False
        self.assertEqual(self._decide(client, old, approve=False).reason, merges.REVIEW_ENDED)

    def test_a_client_in_between_never_wipes_out_the_first_clients_decline(self) -> None:
        client = self._assign_client()
        self._decide(client, self._open_review(), approve=False)
        first = self.product["client_id"]
        self.product["client_id"] = self.env.ref("base.public_user")["partner_id"].id
        self.assertNotEqual(self._open_review()["client_id"], first)
        self.product["client_id"] = first.id
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.request.session.uid = self.admin.ids[0]
            asked = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual((asked.review, asked.reason), (None, merges.CLIENT_DECLINED))

    def test_an_approval_that_was_taken_back_reads_as_declined_everywhere(self) -> None:
        review = self._approved()
        client = review["approved_by_id"].id
        self._decide(client, review, approve=False)
        self.assertTrue(review["approved_by_id"] and review["declined_by_id"])
        self.assertEqual(merges.change_label(review), "Declined")
        review.finished = False
        self.assertIsNotNone(merges.check_approval(self.product, review))
        self._work()
        self.host.submit_merge.assert_not_called()

    def test_a_new_versions_private_check_leaves_the_merge_to_the_serving_worker(self) -> None:
        self._approved()
        with patch.dict(os.environ, {"LAUNCHPLANE_PRIVATE_WORKER_CHECK": "1"}):
            self.assertTrue(self._work())
        self.host.submit_merge.assert_not_called()

    def test_a_wake_stays_while_a_merge_waits(self) -> None:
        self._approved()
        stopped = Event()

        def wait_once(*_reading: object) -> bool:
            stopped.set()
            return True

        with (
            patch.object(event_intake, "reconcile", return_value=""),
            patch.object(approved_merges, "merge_approved_changes", side_effect=wait_once),
            patch.object(event_intake, "WAKE_INTERVAL", 0),
        ):
            event_intake.run_wakes(self.env.registry, stopped)
        self.assertEqual(event_intake.wake_reason(self.env, SOURCE.repository), event_intake.APPROVED_CHANGE)

    def _seat(self, products: list[int]) -> models.BaseModel:
        return self.env["res.users"].create(
            {
                "name": "Seat",
                "login": f"seat-{len(products)}",
                "group_ids": [fields.Command.set(self.env.ref(SEAT).ids)],
                "launchplane_seat_product_ids": [fields.Command.set(products)],
            }
        )

    def _say_ready(self, seat: models.BaseModel, head: str = HEAD) -> merges.Result:
        env = self.env(user=seat.ids[0], su=False)
        return pressed_merges.keep_press(env, PRODUCT, CHANGE.number, head, "Seat said it is ready.")

    def test_a_change_the_seat_calls_ready_merges_once_its_checks_pass_and_nobody_presses(self) -> None:
        self.product["merges_finished"] = True
        seat = self._seat(self.product.ids)
        self.now[CHANGE.number] = pending = replace(CHANGE, readiness=MergeReadiness.CHECKS)
        self.assertEqual(self._say_ready(seat).outcome, "updating")
        ready_at = self._waiting().ready_at
        self.assertTrue(ready_at)
        self.host.checks_running.return_value = False
        self._work()
        self.assertEqual(self._waiting().merge_wait, merges.CHECKS_PENDING, "A failed check that is run again still counts.")
        self.assertEqual(self._waiting().ready_at, ready_at)
        self.host.submit_merge.assert_not_called()
        self.now[CHANGE.number] = ready = replace(pending, readiness=MergeReadiness.READY)
        self._work()
        self.host.submit_merge.assert_called_once_with(ready)
        receipt = self.receipts.search([("landed", "=", LANDED)])
        self.assertEqual((receipt["actor_id"], receipt.reason), (seat, "Seat said it is ready."))
        self.assertFalse(self._waiting())

    def test_only_the_holding_seat_can_say_ready_and_only_when_the_director_is_the_client(self) -> None:
        self.product["merges_finished"] = True
        seat, other = self._seat(self.product.ids), self._seat([])
        for who, may in ((seat, True), (other, False)):
            self.assertEqual(pressed_merges.can_say_ready(self.env(user=who.ids[0], su=False), self.product), may)
        self._say_ready(seat)
        self._assign_client()
        self.assertFalse(pressed_merges.can_say_ready(self.env(user=seat.ids[0], su=False), self.product))
        self._work()
        self.host.submit_merge.assert_not_called()
        self.assertFalse(self._waiting(), "It ends when the product gets a Client of its own.")

    def _offer_update(self) -> None:
        self.host.open_changes.side_effect = None
        self.host.open_changes.return_value = [OpenChange(CHANGE.number, CHANGE.title, "", HEAD, merges.RENOVATE)]
        self.host.signed_messages.return_value = ['Renovate-Updates: [{"depName":"it","updateType":"digest"}]']

    def test_nothing_is_saved_or_merged_by_itself_until_the_products_merges_are_switched_on(self) -> None:
        seat = self._seat(self.product.ids)
        self._offer_update()
        self.assertFalse(pressed_merges.can_say_ready(self.env(user=seat.ids[0], su=False), self.product))
        self._work()
        self.assertFalse(pressed_merges.pressed_merges(self.env).search_count([]))
        self.host.open_changes.assert_not_called()
        self.product["merges_finished"] = True
        self.host.checks_running.return_value = True
        self.now[CHANGE.number] = replace(CHANGE, readiness=MergeReadiness.CHECKS)
        self._work()
        self.assertTrue(self._waiting())
        self.product["merges_finished"] = False
        self.now[CHANGE.number] = CHANGE
        self._work()
        self.assertEqual(pressed_merges.find_press(self.env, self.product, CHANGE.number).ended, "withdrawn")
        self._work()
        self.host.submit_merge.assert_not_called()
        self.product["merges_finished"] = True
        self._work()
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_launchplanes_own_changes_never_merge_by_themselves_even_when_switched_on(self) -> None:
        own = self.product.copy({"name": merges.CONTROL_PRODUCT, "description": self.product["description"]})
        own.write({"client_id": self.admin["partner_id"].id, "merges_finished": True})
        self._offer_update()
        with patch.object(pressed_merges, "review_host", Mock(return_value=nullcontext(self.host))):
            pressed_merges.press_updates(own, SOURCE)
            env = self.env(user=self._seat(own.ids).ids[0], su=False)
            said = pressed_merges.keep_press(env, merges.CONTROL_PRODUCT, CHANGE.number, HEAD, "Ready.")
        self.assertEqual((said.outcome, said.status), ("waiting", HTTPStatus.CONFLICT))
        self.assertFalse(pressed_merges.pressed_merges(self.env).search_count([]))

    def test_a_push_or_a_refusal_needs_a_new_ready(self) -> None:
        self.product["merges_finished"] = True
        seat = self._seat(self.product.ids)
        self._say_ready(seat)
        self.now[CHANGE.number] = replace(CHANGE, head=UPDATED)
        self._work()
        self.assertFalse(self._waiting(), "The same content pushed by someone else still counts as a new version.")
        self.now[CHANGE.number] = CHANGE
        self._say_ready(seat)
        self.host.submit_merge.side_effect = MergeRefused("GitHub refused the merge.")
        self._work()
        self._work()
        self.host.submit_merge.assert_called_once()
        self.assertEqual(pressed_merges.describe_press(self.product, CHANGE.number)["did"], "Stopped")
        self.host.submit_merge.side_effect = self._land
        self._say_ready(seat)
        self._work()
        self.assertEqual(self.host.submit_merge.call_count, 2)

    def test_small_renovate_updates_merge_by_themselves_and_every_other_change_waits(self) -> None:
        self.product["merges_finished"] = True

        def update(kind: str, version: str = "2.1.0") -> str:
            return "Update it\n\nRenovate-Updates: " + json.dumps([{"depName": "it", "updateType": kind, "currentVersion": version}])

        for messages, small in (
            ([update("digest")], True),
            ([update("minor")], True),
            ([update("minor", "0.4.1")], False),
            ([update("major")], False),
            ([update("patch"), "Fix the update"], False),
            ([update("patch").replace("[{", "{")], False),
            ([update("patch"), "Renovate-Updates: []"], False),
            ([update("minor", "")], False),
            ([], False),
        ):
            self.assertEqual(pressed_merges.is_small_update(messages), small, messages)
        by_renovate = [OpenChange(CHANGE.number, CHANGE.title, "", HEAD, merges.RENOVATE)]
        self.host.open_changes.side_effect = None
        self.host.open_changes.return_value = [replace(by_renovate[0], author="someone")]
        self.host.signed_messages.return_value = [update("digest")]
        self._work()
        self.host.open_changes.return_value = by_renovate
        self.host.signed_messages.return_value = [update("major")]
        self._work()
        self.host.signed_messages.return_value = [update("digest")]
        self._assign_client()
        self._work()
        self.host.submit_merge.assert_not_called()
        self.product["client_id"] = self.admin["partner_id"].id
        self._work()
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_the_seat_that_holds_a_product_asks_its_client_and_can_do_nothing_more(self) -> None:
        self._assign_client()
        seat, other = self._seat(self.product.ids), self._seat([])
        env = self.env(user=seat.ids[0], su=False)
        self.assertEqual(client_asks.ask_from_seat(env, PRODUCT, CHANGE.number, HEAD).status_code, HTTPStatus.ACCEPTED)
        with (
            patch.object(merges, "http", SimpleNamespace(request=None)),
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
        ):
            client_asks.continue_asks(self.env.registry, Event())
            refused = merges.prepare_review(self.env(user=other.ids[0], su=False), PRODUCT, CHANGE.number)
        review = merges.current_review(self.env, self.product, CHANGE.number)
        self.assertEqual((review["actor_id"], review.head, review["approved_by_id"].ids), (seat, HEAD, []))
        self.assertEqual(client_asks.describe_question(self.product, CHANGE.number)["next_actor"], "Client")
        self.assertEqual(refused.status, HTTPStatus.FORBIDDEN)
        self.assertEqual(merges.run(env, PRODUCT, CHANGE.number, HEAD).status, HTTPStatus.FORBIDDEN)
        self._decide(self.product["client_id"]["user_ids"].id, review, approve=False)
        client_asks.ask_from_seat(env, PRODUCT, CHANGE.number, HEAD)
        self.assertFalse(records(self.env, client_asks.ClientAsk).search_count([]))
