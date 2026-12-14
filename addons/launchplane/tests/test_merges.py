from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import models
from odoo.tests import TransactionCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from psycopg2 import OperationalError

from launchplane.git_host import (
    Change,
    CheckedChange,
    Commit,
    GitHostError,
    MergeFixture,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    Publication,
)
from launchplane.workflow import Publisher

from .. import merges
from ..preview_idle import preview_link
from ..reports import FIRST_LIVE_RELEASE, PRELAUNCH, Product
from ..requests import LaneRegistration, records
from ..store import PreviewPaused

BASE = "a" * 40
HEAD = "b" * 40
CANDIDATE = "c" * 40
LANDED = "d" * 40
TREE = "e" * 40
SOURCE = Publisher("fixture/site", ".github/workflows/publish.yml", "example.com/site")
BUILD = f"{SOURCE.image}@sha256:{'a' * 64}"
FIXTURE = MergeFixture.model_validate(
    {
        "product": "merge-site",
        "repository": SOURCE.repository,
        "repository_id": 42,
    }
)
CHANGE = Change(42, "Internal fix", "main", BASE, HEAD, "open", MergeReadiness.READY, CANDIDATE, False, "main")


class TestMerges(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        self.env["ir.config_parameter"].create({"key": "launchplane.production_admin", "value": str(self.admin.ids[0])})
        self.product = records(self.env, Product).create(
            {
                "name": FIXTURE.product,
                "description": {"publisher": {"repository": SOURCE.repository, "workflow": SOURCE.workflow, "image": SOURCE.image}},
                "client_id": self.admin["partner_id"].id,
                "responsible_id": self.admin.ids[0],
            }
        )
        self.host = Mock(spec=MergeHost)
        self.host.target = "main"
        self.host.fixture = FIXTURE
        self.host.change.return_value = CHANGE
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (BASE, HEAD))
        self.host.includes_base.return_value = True
        self.host.candidate_publication.return_value = CheckedChange(Commit(CANDIDATE, TREE, (BASE, HEAD)), Publication(1, 1, BUILD))
        self.receipts = records(self.env, merges.MergeReceipt)
        self.request = SimpleNamespace(session=SimpleNamespace(uid=self.admin.ids[0]), httprequest=SimpleNamespace(headers={}))
        TestCase.enterContext(self, patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)))
        TestCase.enterContext(self, patch.object(self.env.cr, "commit", side_effect=self.env.flush_all))
        for target, value in (
            ("merge_fixture", Mock(return_value=FIXTURE)),
            ("fixture_host", Mock(return_value=nullcontext(self.host))),
            ("current", self.request),
            ("http", SimpleNamespace(request=self.request)),
        ):
            context = patch.object(merges, target, value)
            context.start()
            TestCase.addCleanup(self, context.stop)

    def _assign_client(self) -> int:
        client = cast(
            models.BaseModel,
            new_test_user(self.env, login="merge-review-fixture", groups="launchplane.group_client"),
        )
        self.product.write({"client_id": client["partner_id"].id})
        TestCase.enterContext(self, patch.object(self.env.cr, "rollback"))
        return client.ids[0]

    def _open_review(self) -> merges.MergeReceipt:
        self.request.session.uid = self.admin.ids[0]
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, CHANGE.number)
        self.assertEqual(result.outcome, "client_review", result.reason)
        if result.review is None:
            raise AssertionError("The prepared preview needs a review record.")
        return self.receipts.browse(result.review)

    def _approve(self, actor: int, review: merges.MergeReceipt, build: str = BUILD) -> merges.Result:
        self.request.session.uid = actor
        return merges.approve_client_review(self.env(user=actor, su=False), review.ids[0], CANDIDATE, build)

    def test_ready_review_updates_a_behind_change_before_it_holds_the_repository(self) -> None:
        self._assign_client()
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, CHANGE.number)
        self.assertEqual(result.next_actor, "CI")
        self.host.update_branch.assert_called_once_with(self.host.change.return_value)
        self.assertFalse(merges.held_review(self.env, FIXTURE))

    def test_the_client_reviews_only_after_the_tested_build_reaches_the_preview(self) -> None:
        self._assign_client()
        with patch.object(merges, "preview_build", return_value=""), patch.object(merges, "admit_event") as admit:
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, CHANGE.number)
        self.assertEqual(result.next_actor, "Preview worker")
        self.assertFalse(merges.held_review(self.env, FIXTURE))
        self.assertEqual(admit.call_args.args[-2:], (f"preview-{CHANGE.number}", Publication(1, 1, BUILD)))

    def test_a_paused_preview_asks_the_administrator_to_open_it(self) -> None:
        self._assign_client()
        with patch.object(merges, "preview_build", return_value=""), patch.object(merges, "admit_event", side_effect=PreviewPaused):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, CHANGE.number)
        self.assertEqual(result.next_actor, "Administrator")
        self.assertFalse(merges.held_review(self.env, FIXTURE))

    def test_an_odoo_clients_review_uses_the_products_declared_publisher(self) -> None:
        self._assign_client()
        self.product["description"] = {
            "database": {"image": "postgres:16"},
            "odoo": {
                "repository": SOURCE.repository,
                "workflow": SOURCE.workflow,
                "image": SOURCE.image,
                "addons_path": ["/odoo/addons"],
                "modules": ["base"],
                "attachment": "Fixture",
                "sha256": "a" * 64,
            },
        }
        self._open_review()
        self.host.candidate_publication.assert_called_once_with(
            SOURCE, self.host.change.return_value, self.host.commit.return_value, preview=True
        )

    def test_prelaunch_merges_without_a_client_hold_only_until_first_live_release(self) -> None:
        self._assign_client()
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.public_address = "https://merge-site.example"
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        self.product.production_use = PRELAUNCH
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = merges.prepare_client_review(admin, FIXTURE.product, CHANGE.number)
        self.assertIsNone(result.review)
        self.assertFalse(merges.held_review(self.env, FIXTURE))
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, FIXTURE.product, CHANGE.number, HEAD, "Before launch").landed, LANDED)
        self.host.change.side_effect = None
        self.product.production_use = FIRST_LIVE_RELEASE
        self.assertEqual(merges.run(admin, FIXTURE.product, CHANGE.number, HEAD, "Before launch").status, HTTPStatus.CONFLICT)
        self._open_review()
        self.product.production_use = PRELAUNCH
        self.assertFalse(merges.held_review(self.env, FIXTURE))
        self.assertEqual(merges.run(admin, FIXTURE.product, CHANGE.number).outcome, "ready")

    def test_first_live_review_reconciles_a_lost_prelaunch_merge_reply(self) -> None:
        self._assign_client()
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.production_use = PRELAUNCH
        self.host.merge.side_effect = GitHostError("Lost reply.")
        self.assertEqual(
            merges.run(admin, FIXTURE.product, CHANGE.number, HEAD, "Before launch").status, HTTPStatus.SERVICE_UNAVAILABLE
        )
        receipt = merges.in_flight(self.receipts, FIXTURE)
        self.product.production_use = FIRST_LIVE_RELEASE
        later = replace(CHANGE, number=CHANGE.number + 1)
        self.host.change.side_effect = [replace(CHANGE, merged=True, candidate=LANDED), later]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        with patch.object(merges, "preview_build", return_value=BUILD):
            self.assertIsNotNone(merges.prepare_client_review(admin, FIXTURE.product, later.number).review)
        self.assertEqual(receipt.landed, LANDED)
        self.host.delete_branch.assert_called_once_with(replace(CHANGE, merged=True, candidate=LANDED), HEAD)

    def test_an_unsettled_client_send_cannot_offer_a_retry_in_prelaunch(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self.host.submit_merge.side_effect = GitHostError("Lost reply.")
        with patch.object(merges, "preview_build", return_value=BUILD):
            self.assertEqual(self._approve(client, review).status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.product.production_use = PRELAUNCH
        self.assertFalse(merges.client_review(self.env(user=client, su=False)))
        self.assertTrue(merges.in_flight(self.receipts, FIXTURE))

    def test_the_client_approves_the_exact_preview_of_a_product_with_production(self) -> None:
        client = self._assign_client()
        self.product.public_address = "https://merge-site.example"
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        review = self._open_review()
        self.assertEqual(review.preview_build, BUILD)
        self.assertEqual(review.candidate, CANDIDATE)
        self.assertTrue(merges.held_review(self.env, FIXTURE))

        rejected = self._approve(client, review, f"{SOURCE.image}@sha256:{'b' * 64}")
        self.assertEqual(rejected.status, HTTPStatus.CONFLICT)
        self.assertFalse(review["approval_requested_by_id"])
        self.host.submit_merge.assert_not_called()

        def submit(change: Change) -> None:
            self.assertFalse(merges.held_review(self.env, FIXTURE))
            self.assertEqual((change.head, change.base, change.candidate), (HEAD, BASE, CANDIDATE))

        self.host.submit_merge.side_effect = submit
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = self._approve(client, review)
        self.assertEqual(result.outcome, "merged", result.reason)
        self.assertEqual(review["approval_requested_by_id"].id, client)
        self.assertEqual(review.landed, LANDED)
        self.assertTrue(review.review_ended)
        self.host.delete_branch.assert_called_once_with(replace(CHANGE, merged=True, candidate=LANDED), HEAD)

    def test_a_default_branch_move_invalidates_the_review_before_a_write(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self.host.change.return_value = replace(CHANGE, base=LANDED)
        self.host.check_change.side_effect = MergeHost.check_change
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = self._approve(client, review)
        self.assertEqual(result.next_actor, "Administrator")
        self.assertTrue(review.finished)
        self.assertFalse(merges.held_review(self.env, FIXTURE))
        self.host.submit_merge.assert_not_called()

    def test_a_new_preview_build_refuses_the_old_invitation(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "preview_build", return_value=f"{SOURCE.image}@sha256:{'b' * 64}"):
            result = self._approve(client, review)
        self.assertEqual(result.next_actor, "Administrator")
        self.assertTrue(review.finished)
        self.host.submit_merge.assert_not_called()

    def test_unreadable_preview_cannot_let_another_merge_pass_an_approval(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "preview_build", return_value=""):
            result = self._approve(client, review)
        self.host.submit_merge.assert_not_called()
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.assertFalse(merges.held_review(self.env, FIXTURE))
        self.request.session.uid = self.admin.ids[0]
        admin = self.env(user=self.admin.ids[0], su=False)
        with patch.object(self.host, "change") as read:
            pending = merges.prepare_client_review(admin, FIXTURE.product, CHANGE.number + 1)
            self.assertEqual(pending.status, HTTPStatus.CONFLICT)
            read.assert_not_called()
        self.assertEqual(merges.in_flight(self.receipts, FIXTURE), review)
        review.review_until = datetime.now(UTC).replace(tzinfo=None)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))

    def test_the_same_approved_preview_can_retry_after_git_host_refusal(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self.host.submit_merge.side_effect = MergeRefused("Git host unavailable.")
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = self._approve(client, review)
        self.assertEqual(result.next_actor, "Git host")
        self.assertFalse(review.finished)
        self.assertFalse(review.merge_attempt)
        self.assertEqual(merges.in_flight(self.receipts, FIXTURE), review)
        review.review_until = datetime.now(UTC).replace(tzinfo=None)
        with patch.object(merges.http.request, "render", create=True) as render:
            merges.show_review(merges.client_review(self.env(user=client, su=False), review.ids[0]))
        self.assertEqual(render.call_args.args[1]["link"], preview_link(FIXTURE.product, CHANGE.number))
        self.host.submit_merge.side_effect = None
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        with patch.object(merges, "preview_build", return_value=BUILD):
            result = self._approve(client, review)
        self.assertEqual(result.outcome, "merged", result.reason)
        self.assertEqual(review["approval_requested_by_id"].id, client)

    def test_a_verified_landing_is_reconciled_even_without_a_pending_send(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self.host.change.return_value = replace(CHANGE, merged=True, candidate=LANDED)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        result = self._approve(client, review)
        self.assertEqual(result.outcome, "already_merged", result.reason)
        self.assertEqual(review.landed, LANDED)
        self.host.submit_merge.assert_not_called()
        self.host.delete_branch.assert_not_called()

    def test_preparing_the_next_review_recovers_a_lost_merge_reply_without_the_client(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        self.host.submit_merge.side_effect = GitHostError("The merge reply was lost.")
        with patch.object(merges, "preview_build", return_value=BUILD):
            self.assertEqual(self._approve(client, review).status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertTrue(review.merge_attempt)
        self.assertFalse(merges.held_review(self.env, FIXTURE))

        self.request.session.uid = self.admin.ids[0]
        admin = self.env(user=self.admin.ids[0], su=False)
        later = replace(CHANGE, number=CHANGE.number + 1)
        self.host.change.side_effect = [CHANGE, CHANGE, later]
        with patch.object(merges, "preview_build", return_value=BUILD):
            pending = merges.prepare_client_review(admin, FIXTURE.product, later.number)
            self.assertEqual(pending.status, HTTPStatus.SERVICE_UNAVAILABLE)
            review.unmerged_at = datetime.now(UTC).replace(tzinfo=None) - merges.MERGE_SETTLE_WAIT
            ready = merges.prepare_client_review(admin, FIXTURE.product, later.number)
        self.assertEqual(ready.outcome, "client_review", ready.reason)
        self.assertNotEqual(ready.review, review.id)
        self.assertFalse(review.merge_attempt)
        self.assertEqual(review["approval_requested_by_id"].id, client)
        self.host.submit_merge.assert_called_once()

    def test_an_observation_from_the_old_attempt_cannot_clear_a_new_send(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "preview_build", return_value=""):
            self.assertEqual(self._approve(client, review).next_actor, "Launchplane")
        self.assertTrue(merges.write_review_attempt(review, FIXTURE, "", {"merge_attempt": "first"}))
        self.assertTrue(merges.write_review_attempt(review, FIXTURE, "first", {"merge_attempt": False}))
        self.assertTrue(merges.write_review_attempt(review, FIXTURE, "", {"merge_attempt": "second"}))
        self.assertFalse(merges.write_review_attempt(review, FIXTURE, "first", {"merge_attempt": False}))
        self.assertEqual(review.merge_attempt, "second")

    def test_an_unanswered_review_releases_the_repository_on_time(self) -> None:
        self._assign_client()
        review = self._open_review()
        admin = self.env(user=self.admin.ids[0], su=False)
        early = merges.prepare_client_review(admin, FIXTURE.product, CHANGE.number + 1)
        self.assertEqual(early.review, review.id)
        self.host.change.assert_called_once()
        until = review.review_until
        if not isinstance(until, datetime):
            raise AssertionError("The Client review needs an expiration time.")
        later = until.replace(tzinfo=UTC)
        self.host.change.return_value = replace(CHANGE, number=CHANGE.number + 1)
        with patch.object(merges, "datetime") as clock, patch.object(merges, "preview_build", return_value=BUILD):
            clock.now.return_value = later
            self.assertFalse(merges.held_review(admin, FIXTURE))
            current = merges.prepare_client_review(admin, FIXTURE.product, CHANGE.number + 1)
        self.assertEqual(current.outcome, "client_review", current.reason)
        self.assertNotEqual(current.review, review.id)
        self.assertEqual(review.review_ended, review.review_until)

    def test_a_behind_change_remains_untouched_when_its_fixture_scope_is_refused(self) -> None:
        self._assign_client()
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        self.host.require_fixture_scope.side_effect = MergeRefused("The installation cannot write this fixture.")
        result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, CHANGE.number)
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.host.update_branch.assert_not_called()

    def test_internal_merge_requires_preview_only_and_director_standing_before_host_access(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.public_address = "https://example.com"
        self.assertEqual(merges.run(admin, FIXTURE.product, 42, HEAD, "Internal").status, HTTPStatus.CONFLICT)
        self.product.public_address = False
        production = records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        self.assertEqual(merges.run(admin, FIXTURE.product, 42, HEAD, "Internal").status, HTTPStatus.CONFLICT)
        production.unlink()
        self._assign_client()
        self.assertEqual(merges.run(admin, FIXTURE.product, 42, HEAD, "Internal").status, HTTPStatus.CONFLICT)
        self.host.change.assert_not_called()

    def test_bearer_sudo_and_non_admin_sessions_cannot_merge(self) -> None:
        ordinary = self.env.ref("base.public_user")
        self.assertFalse(merges.admin_session(self.env(user=self.admin.ids[0], su=True)))
        self.request.session.uid = ordinary.ids[0]
        self.assertFalse(merges.admin_session(self.env(user=ordinary.ids[0], su=False)))
        self.request.session.uid = self.admin.ids[0]
        self.request.httprequest.headers = {"Authorization": "Bearer machine"}
        self.assertFalse(merges.admin_session(self.env(user=self.admin.ids[0], su=False)))
        self.host.merge.assert_not_called()

    def test_build_of_a_different_test_merge_waits_even_if_host_is_green(self) -> None:
        self.host.candidate_publication.return_value = None
        result = merges.run(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, 42, HEAD, "Internal")
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.assertIn("build manifest for this test merge", result.reason)
        self.host.merge.assert_not_called()

    def test_already_merged_requires_the_head_that_actually_landed(self) -> None:
        self.host.change.return_value = replace(CHANGE, head=LANDED, merged=True)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        admin = self.env(user=self.admin.ids[0], su=False)
        self.assertEqual(merges.run(admin, FIXTURE.product, 42, LANDED, "Internal").status, HTTPStatus.CONFLICT)
        result = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal")
        self.assertEqual(result.outcome, "already_merged")
        self.assertEqual(result.head, HEAD)
        self.host.merge.assert_not_called()

    def test_unchanged_open_change_allows_retry_after_the_observation_window(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.merge.side_effect = OperationalError("Connection lost before the merge was sent.")
        first = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id))])
        self.assertEqual(receipt.reason, "Internal documentation")
        self.assertFalse(receipt.finished)

        observed = CHANGE

        def observe(number: int) -> Change:
            return observed if number == 42 else replace(CHANGE, number=number)

        self.host.change.side_effect = observe
        waiting = merges.run(admin, FIXTURE.product, 43)
        self.assertEqual(waiting.status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertFalse(receipt.finished)
        elapsed = datetime.now(UTC).replace(tzinfo=None) - merges.MERGE_SETTLE_WAIT
        receipt.unmerged_at = elapsed
        observed = replace(CHANGE, base=LANDED)
        self.assertEqual(merges.run(admin, FIXTURE.product, 43).status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertFalse(receipt.finished)
        receipt.unmerged_at = elapsed
        self.assertEqual(merges.run(admin, FIXTURE.product, 43).outcome, "ready")
        self.assertTrue(receipt.finished)
        self.assertFalse(receipt.landed)
        self.host.merge.assert_called_once_with(CHANGE)
        self.host.merge.side_effect = None
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation").outcome, "merged")
        self.assertEqual(self.host.merge.call_count, 2)

    def test_a_branch_cleanup_error_does_not_reopen_the_merge_or_hold_the_next_change(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.host.delete_branch.side_effect = GitHostError("Branch cleanup refused.")
        with self.assertLogs(merges.__name__, level="WARNING"):
            result = merges.run(admin, FIXTURE.product, CHANGE.number, HEAD, "Internal documentation")
        self.assertEqual(result.outcome, "merged")
        self.assertEqual(result.landed, LANDED)
        self.assertTrue(result.next_actor)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))

    def test_a_merge_that_lands_after_the_first_open_read_never_becomes_ready(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.merge.side_effect = OperationalError("Connection lost after the merge was sent.")
        first = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)
        early = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation")
        self.assertEqual(early.status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertIn("outcome unknown", early.reason)
        self.host.change.return_value = replace(CHANGE, head=LANDED, merged=True)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        result = merges.run(admin, FIXTURE.product, 42)
        self.assertEqual(result.outcome, "already_merged")
        self.assertEqual(result.head, HEAD)
        self.assertEqual(result.landed, LANDED)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id))])
        self.assertTrue(receipt.finished)
        self.assertEqual(receipt.landed, LANDED)
        self.assertEqual(merges.run(admin, FIXTURE.product, 42).head, HEAD)
        self.host.merge.assert_called_once_with(CHANGE)

    def test_open_readback_after_dispatch_starts_the_observation_window(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        result = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation")
        self.assertEqual(result.status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id)), ("change", "=", 42)])
        self.assertTrue(receipt.unmerged_at)
        self.assertFalse(receipt.finished)

    def test_a_landing_on_the_wrong_branch_never_shows_merge_success(self) -> None:
        other_branch = replace(CHANGE, merged=True, target="release", candidate=LANDED)
        self.host.change.side_effect = [CHANGE, other_branch]
        admin = self.env(user=self.admin.ids[0], su=False)
        result = merges.run(admin, FIXTURE.product, 42, HEAD, "Internal documentation")
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.assertEqual(result.reason, "Landed on release, not the default branch.")
        self.assertEqual(result.next_actor, "Owner")
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id)), ("change", "=", 42)])
        self.assertTrue(receipt.finished)
        self.assertEqual(receipt.landed, LANDED)
        self.host.target = "release"
        self.host.change.side_effect = None
        self.host.change.return_value = replace(other_branch, default_branch="release")
        retry = merges.run(admin, FIXTURE.product, 42)
        self.assertEqual(retry.status, HTTPStatus.CONFLICT)
        self.assertEqual(retry.reason, result.reason)
        self.host.delete_branch.assert_not_called()
        self.host.merge.assert_called_once_with(CHANGE)
