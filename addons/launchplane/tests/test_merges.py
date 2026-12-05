from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import fields
from odoo.tests import TransactionCase
from psycopg2 import OperationalError

from launchplane.git_host import Change, Commit, MergeFixture, MergeHost, MergeReadiness, MergeRefused, TestMerge
from launchplane.workflow import Publisher

from .. import merges
from ..reports import Product
from ..requests import LaneRegistration, records

BASE = "a" * 40
HEAD = "b" * 40
CANDIDATE = "c" * 40
LANDED = "d" * 40
TREE = "e" * 40
SOURCE = Publisher("fixture/site", ".github/workflows/publish.yml", "example.com/site")
FIXTURE = MergeFixture.model_validate(
    {
        "product": "merge-site",
        "repository": SOURCE.repository,
        "repository_id": 42,
        "train_policy": "https://old.example/v1/work-graph/merge-train/policy",
    }
)
CHANGE = Change(42, "Internal fix", "main", BASE, HEAD, "open", MergeReadiness.READY, CANDIDATE, False, "main")


class TestMerges(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        self.env.ref("launchplane.group_director").write({"user_ids": [fields.Command.link(self.admin.ids[0])]})
        self.product = records(self.env, Product).create(
            {
                "name": FIXTURE.product,
                "description": {"publisher": {"repository": SOURCE.repository, "workflow": SOURCE.workflow, "image": SOURCE.image}},
                "client_id": self.admin["partner_id"].id,
                "responsible_id": self.admin.ids[0],
            }
        )
        self.product.director_standing = True
        self.host = Mock(spec=MergeHost)
        self.host.target = "main"
        self.host.fixture = FIXTURE
        self.host.change.return_value = CHANGE
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (BASE, HEAD))
        self.host.includes_base.return_value = True
        self.host.manifest.return_value = TestMerge(commit=CANDIDATE, tree=TREE)
        self.receipts = records(self.env, merges.MergeReceipt)
        self.request = SimpleNamespace(session=SimpleNamespace(uid=self.admin.ids[0]), httprequest=SimpleNamespace(headers={}))
        TestCase.enterContext(self, patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)))
        TestCase.enterContext(self, patch.object(self.env.cr, "commit", side_effect=self.env.flush_all))
        for target, value in (
            ("merge_fixture", Mock(return_value=FIXTURE)),
            ("fixture_host", Mock(return_value=nullcontext(self.host))),
            ("require_outside_train", Mock()),
            ("current", self.request),
            ("http", SimpleNamespace(request=self.request)),
        ):
            context = patch.object(merges, target, value)
            context.start()
            TestCase.addCleanup(self, context.stop)

    def test_live_and_production_registered_products_stop_before_host_access(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.public_address = "https://example.com"
        self.assertIn("production", merges.run(admin, FIXTURE.product, 42, HEAD, "Internal").reason)
        self.product.public_address = False
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        self.assertIn("production", merges.run(admin, FIXTURE.product, 42, HEAD, "Internal").reason)
        self.host.merge.assert_not_called()

    def test_enrolled_fixture_cannot_use_the_second_writer(self) -> None:
        with patch.object(
            merges, "require_outside_train", side_effect=MergeRefused("The old merge train already handles this repository.")
        ):
            result = merges.run(self.env(user=self.admin.ids[0], su=False), FIXTURE.product, 42, HEAD, "Internal")
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.assertIn("old merge train", result.reason)
        self.host.merge.assert_not_called()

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
        self.host.manifest.return_value = None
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
        self.host.merge.assert_called_once_with(CHANGE)
