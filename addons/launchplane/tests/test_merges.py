from collections.abc import Iterable
from contextlib import closing, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from runpy import run_path
from threading import Timer
from types import SimpleNamespace
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from lxml import html
from odoo import api, models
from odoo.sql_db import BaseCursor, db_connect
from odoo.tests import HttpCase, TransactionCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from psycopg2 import OperationalError

from launchplane.act import run_update
from launchplane.docker_answers import CommandResult
from launchplane.git_host import (
    Change,
    Commit,
    GitHostError,
    MergeHost,
    MergeReadiness,
    MergeRefused,
    NoMergeKey,
    Publication,
    RepositoryIdentity,
)
from launchplane.instance import DataSetUse, LaneBuild, web_address_of
from launchplane.judge import Condition, Standing, WebAddressJudged, Work
from launchplane.record import Stands
from launchplane.running import LaneAnswer, RunningAnswer
from launchplane.secret_boundary import JsonValue
from launchplane.steps import Update
from launchplane.telling import Witness, told
from launchplane.updating import MODULE_UPDATE_SUFFIX
from launchplane.workflow import Publisher

from .. import hosts, inventory, merges, operations, pressed_merges, preview_idle, store
from ..event_intake import pending_wakes
from ..operations import Reply
from ..preview_idle import PreviewReading, preview_link
from ..reports import FIRST_LIVE_RELEASE, PRELAUNCH, Product
from ..requests import AttemptRecord, EventRecord, LaneRegistration, MoveRequest, records, with_history

BASE = "a" * 40
HEAD = "b" * 40
CANDIDATE = "c" * 40
LANDED = "d" * 40
TREE = "e" * 40
SOURCE = Publisher("fixture/site", ".github/workflows/publish.yml", "example.com/site")
BUILD = f"{SOURCE.image}@sha256:{'a' * 64}"
PRODUCT = "merge-site"
FIXTURE = RepositoryIdentity(repository=SOURCE.repository, repository_id=42)
CHANGE = Change(42, "Internal fix", "main", BASE, HEAD, "open", MergeReadiness.READY, CANDIDATE, False, "main")
NOTHING = "## Client test notes\n\nNothing for the Client to test: this only corrects developer documentation."
UNSEEN = replace(CHANGE, body=NOTHING, author="shiny-code-app[bot]")


def review_client(env: api.Environment, login: str) -> models.BaseModel:
    return new_test_user(env, login=login, groups="launchplane.group_client")  # pyright: ignore[reportUnknownVariableType]


def read_numbers(names: Iterable[str]) -> dict[str, int]:
    numbers = {"fixture/shop": 43}
    return {name: numbers.get(name, FIXTURE.repository_id) for name in names}


class MergeFixture(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        self.env["ir.config_parameter"].create({"key": "launchplane.production_admin", "value": str(self.admin.ids[0])})
        self.product = records(self.env, Product).create(
            {
                "name": PRODUCT,
                "description": {"publisher": {"repository": SOURCE.repository, "workflow": SOURCE.workflow, "image": SOURCE.image}},
                "client_id": self.admin["partner_id"].id,
                "responsible_id": self.admin.ids[0],
            }
        )
        self.host = Mock(spec=MergeHost)
        self.host.target = "main"
        self.host.identity = FIXTURE
        self.host.change.return_value = CHANGE
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (BASE, HEAD))
        self.host.preview.return_value = Publication(1, 1, BUILD)
        self.host.merge_base.return_value = BASE
        self.host.review_body.return_value = ""
        self.host.same_change.return_value = True
        self.host.checks_passed.return_value = True
        self.host.waiting_for_review.return_value = False
        self.receipts = records(self.env, merges.MergeReceipt)
        self.request = SimpleNamespace(session=SimpleNamespace(uid=self.admin.ids[0]), httprequest=SimpleNamespace(headers={}))
        TestCase.enterContext(self, patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)))
        TestCase.enterContext(self, patch.object(self.env.cr, "commit", side_effect=self.env.flush_all))
        for target, value in (
            ("merge_host", Mock(return_value=nullcontext(self.host))),
            ("call_operation", self._in_worker),
            ("repository_numbers", read_numbers),
            ("review_host", Mock(return_value=nullcontext(self.host))),
            ("current", self.request),
            ("http", SimpleNamespace(request=self.request)),
        ):
            context = patch.object(merges, target, value)
            context.start()
            TestCase.addCleanup(self, context.stop)

    def _register_live(self, repository: str) -> Product:
        return self.product.copy({"name": "live-shop", "description": {"publisher": asdict(replace(SOURCE, repository=repository))}})

    def _run_before_launch(self, head: str = HEAD) -> merges.Result:
        self.product.production_use = PRELAUNCH

        def read_change(_number: int) -> Change:
            return replace(CHANGE, merged=bool(self.host.submit_merge.call_count), candidate=LANDED)

        self.host.change.side_effect = read_change
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        return merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number, head, "Before launch")

    @staticmethod
    def _in_worker(env: api.Environment, _operation: str, arguments: dict[str, JsonValue], **_options: float) -> Reply:
        return merges.change_operation(env, arguments)

    def _assign_client(self) -> int:
        client = review_client(self.env, "merge-review-fixture")
        self.product.write({"client_id": client["partner_id"].id})
        TestCase.enterContext(self, patch.object(self.env.cr, "rollback"))
        return client.ids[0]

    def _open_review(self) -> merges.MergeReceipt:
        self.request.session.uid = self.admin.ids[0]
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual(result.outcome, "client_review", result.reason)
        if result.review is None:
            raise AssertionError("The prepared preview needs a review record.")
        return self.receipts.browse(result.review)

    def _decide(self, actor: int, review: merges.MergeReceipt, *, approve: bool = True, build: str = BUILD) -> merges.Result:
        self.request.session.uid = actor
        return merges.decide_review(self.env(user=actor, su=False), review.ids[0], str(review.head), build, approve=approve)

    def _merge(self, head: str = HEAD) -> merges.Result:
        self.request.session.uid = self.admin.ids[0]
        return merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number, head)

    def _approved(self) -> merges.MergeReceipt:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(self._decide(client, review).outcome, "approved")
        return review


class TestMerges(MergeFixture):
    def test_behind_change_needs_green_head_checks_but_no_test_merge_for_review(self) -> None:
        self._assign_client()
        self.host.change.return_value = replace(CHANGE, base=LANDED, readiness=MergeReadiness.BEHIND, candidate="")
        review = self._open_review()
        self.assertEqual((review.head, review.base, review.preview_build), (HEAD, BASE, BUILD))
        self.host.checks_passed.return_value = False
        result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertIsNone(result.review)
        self.assertEqual(result.status, HTTPStatus.CONFLICT)

    def _read_without_checks(self, change: Change) -> None:
        reader = Mock(spec=MergeHost, identity=FIXTURE)
        for answer in ("preview", "merge_base", "same_change", "review_body"):
            setattr(reader, answer, getattr(self.host, answer))
        reader.change.return_value = change
        reader.waiting_for_review.return_value = False
        reader.checks_passed.side_effect = GitHostError("The reader cannot read checks.")
        TestCase.enterContext(self, patch.object(merges, "review_host", return_value=nullcontext(reader)))

    def test_a_blocked_change_is_asked_about_and_merged_only_when_its_checks_and_review_pass(self) -> None:
        blocked = replace(CHANGE, readiness=MergeReadiness.REQUIREMENTS)
        self.host.change.return_value = blocked
        self._read_without_checks(blocked)
        self._approved()
        admin = self.env(user=self.admin.ids[0], su=False)
        for passed, review_needed in ((False, False), (True, True)):
            self.host.checks_passed.return_value = passed
            self.host.waiting_for_review.return_value = review_needed
            self.request.session.uid = self.admin.ids[0]
            for result in (merges.prepare_client_review(admin, PRODUCT, CHANGE.number), self._merge(""), self._merge()):
                self.assertEqual((result.status, result.review), (HTTPStatus.CONFLICT, None), result.reason)
        self.host.submit_merge.assert_not_called()
        self.host.checks_passed.return_value = True
        self.host.waiting_for_review.return_value = False
        self.host.submit_merge.side_effect = refusal = MergeRefused("The git host refused the merge.")
        self.assertEqual(self._merge().reason, str(refusal))
        self.host.submit_merge.side_effect = None
        self.host.change.side_effect = [blocked, replace(blocked, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(self._merge().landed, LANDED)

    def test_a_blocked_change_that_moves_before_its_checks_are_read_is_not_asked_about(self) -> None:
        self._assign_client()
        blocked = replace(CHANGE, readiness=MergeReadiness.REQUIREMENTS)
        self._read_without_checks(blocked)
        admin = self.env(user=self.admin.ids[0], su=False)
        for moved in (
            replace(blocked, target="release"),
            replace(blocked, state="draft"),
            replace(blocked, readiness=MergeReadiness.CONFLICT),
            replace(blocked, head=LANDED),
        ):
            self.host.change.return_value = moved
            result = merges.prepare_client_review(admin, PRODUCT, CHANGE.number)
            self.assertEqual((result.status, result.review), (HTTPStatus.CONFLICT, None), result.reason)
        self.host.change.return_value = blocked
        self.assertTrue(self._open_review())

    def test_a_blocked_change_behind_the_default_branch_is_not_merged(self) -> None:
        self._approved()
        self.host.change.return_value = replace(CHANGE, base=LANDED, readiness=MergeReadiness.REQUIREMENTS)
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (LANDED, HEAD))
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_without_a_merge_key_each_registered_product_still_asks_and_records_answers(self) -> None:
        client = self._assign_client()
        other = replace(SOURCE, repository="fixture/shop")
        shop = self.product.copy({"name": "shop", "description": {"publisher": asdict(other)}})
        shop_host = Mock(spec=MergeHost, identity=RepositoryIdentity(repository=other.repository, repository_id=43))
        for answer in ("change", "preview", "merge_base", "same_change", "review_body"):
            getattr(shop_host, answer).return_value = getattr(self.host, answer).return_value
        hosts_by_name = {SOURCE.repository: self.host, other.repository: shop_host}

        def open_host(repository: str, _known_id: int | None = None) -> nullcontext[Mock]:
            return nullcontext(hosts_by_name[repository])

        with (
            patch.object(merges, "merge_host", side_effect=NoMergeKey),
            patch.object(merges, "review_host", side_effect=open_host),
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
        ):
            for product, approve in ((self.product, True), (shop, False)):
                self.request.session.uid = self.admin.ids[0]
                admin = self.env(user=self.admin.ids[0], su=False)
                asked = merges.prepare_client_review(admin, str(product.name), CHANGE.number)
                if asked.review is None:
                    raise AssertionError(asked.reason)
                review = self.receipts.browse(asked.review)
                self.assertEqual(review["product_id"], product)
                self.assertEqual(merges.run(admin, str(product.name), CHANGE.number).review, review.id)
                self._decide(client, review, approve=approve)
                self.assertEqual(bool(review["approved_by_id"]), approve)
                self.assertEqual(bool(review["declined_by_id"]), not approve)
                self.request.session.uid = self.admin.ids[0]
                after = merges.run(admin, str(product.name), CHANGE.number, HEAD)
                self.assertEqual(after.status, HTTPStatus.CONFLICT)
                self.assertEqual(HEAD[:12] in after.reason, approve)
        self.host.submit_merge.assert_not_called()
        shop_host.submit_merge.assert_not_called()

    def test_a_live_product_registered_while_a_prelaunch_merge_is_checked_stops_it(self) -> None:
        def register_meanwhile(_base: str) -> None:
            self._register_live(SOURCE.repository.upper())

        self.host.rules.side_effect = register_meanwhile
        self.assertEqual(self._run_before_launch().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_a_live_product_registered_while_the_repositories_are_read_stops_the_merge(self) -> None:
        def register_meanwhile(names: Iterable[str]) -> dict[str, int]:
            numbers = read_numbers(names)
            self._register_live(SOURCE.repository)
            return numbers

        with patch.object(merges, "repository_numbers", register_meanwhile):
            self.assertEqual(self._run_before_launch().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_a_live_product_still_naming_the_old_path_stops_a_prelaunch_merge(self) -> None:
        self._register_live("fixture/old-site")
        for head in ("", HEAD):
            self.assertEqual(self._run_before_launch(head).status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_a_product_registered_during_the_ask_leaves_no_review(self) -> None:
        self._assign_client()

        def register_meanwhile(*_reading: object) -> PreviewReading:
            self._register_live("fixture/old-site")
            return PreviewReading(BUILD)

        with patch.object(merges, "read_preview", register_meanwhile):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertIsNone(result.review)
        self.assertFalse(self.receipts.search([("product_id", "=", self.product.id)]))

    def test_the_last_reads_come_before_the_reservation_so_the_merge_follows_it_at_once(self) -> None:
        steps = Mock()
        steps.owners.side_effect = read_numbers
        steps.reserve.side_effect = merges.reserve_merge
        steps.attach_mock(self.host.confirm_change, "confirm")
        steps.attach_mock(self.host.submit_merge, "submit")
        with (
            patch.object(merges, "repository_numbers", steps.owners),
            patch.object(merges, "reserve_merge", steps.reserve),
        ):
            self._run_before_launch()
        self.assertEqual([step[0] for step in steps.mock_calls], ["owners", "confirm", "reserve", "submit"])

    def test_an_unsaved_product_change_elsewhere_holds_the_merge(self) -> None:
        with closing(db_connect(self.env.cr.dbname).cursor()) as other:
            other.execute("LOCK TABLE launchplane_product IN ROW EXCLUSIVE MODE")  # pyright: ignore[reportUnknownMemberType]
            held = self._run_before_launch()
        self.assertEqual((held.status, held.next_actor), (HTTPStatus.CONFLICT, "Launchplane"))
        self.host.submit_merge.assert_not_called()

    def test_the_databases_own_cleanup_does_not_hold_the_merge(self) -> None:
        lock_owner = merges.lock_owner
        with closing(db_connect(self.env.cr.dbname).cursor()) as cleanup:
            cleanup.execute("LOCK TABLE launchplane_product IN SHARE UPDATE EXCLUSIVE MODE")  # pyright: ignore[reportUnknownMemberType]
            # PostgreSQL cancels a cleanup that something has waited for this long.
            cancel = Timer(1, cleanup.rollback)

            def lock_during_cleanup(
                env: api.Environment, owners: merges.RepositoryOwners, row: Product, repository: int
            ) -> merges.Result | None:
                cancel.start()
                return lock_owner(env, owners, row, repository)

            with patch.object(merges, "lock_owner", lock_during_cleanup):
                merged = self._run_before_launch()
            cancel.join()
        self.assertEqual(merged.landed, LANDED)

    def test_a_behind_change_is_asked_about_only_when_its_own_repositorys_checks_can_be_read(self) -> None:
        self._assign_client()
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        with patch.object(merges, "merge_host", side_effect=NoMergeKey) as host:
            result = merges.prepare_client_review(admin, PRODUCT, CHANGE.number)
        host.assert_called_once_with(SOURCE.repository, "inspect")
        self.assertIsNone(result.review)
        self.assertEqual(result.next_actor, "Administrator")
        self.assertTrue(self._open_review())

    def test_an_approval_from_another_repository_never_merges(self) -> None:
        review = self._approved()
        review.repository = "43"
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_the_worker_takes_a_merge_only_from_a_signed_in_administrator(self) -> None:
        arguments: dict[str, JsonValue] = {"product": PRODUCT, "change": CHANGE.number, "head": HEAD, "reason": "Internal"}
        admin = self.env(user=self.admin.ids[0], su=False)
        client = self.env(user=review_client(self.env, "worker-merge-client").ids[0], su=False)
        machine = operations.Call(operation="change", user=admin.uid, context={}, arguments=arguments, bearer="machine")
        self.assertEqual(operations.gate_operation(admin, machine).status, HTTPStatus.FORBIDDEN)
        session = machine.model_copy(update={"bearer": "", "session_id": "session"})
        refused = operations.gate_operation(client, session).body
        self.assertEqual(refused["outcome"] if isinstance(refused, dict) else "", "refused")
        self.assertIn("change", operations.WORKER_OPERATIONS)
        self.host.submit_merge.assert_not_called()

    def test_a_bots_change_asks_the_director_instead_of_waiting_for_a_preview(self) -> None:
        self._assign_client()
        bot = {"single_instance": True, "health_path": "/health", "port": 8787}
        self.product.write({"description": dict(self.product["description"]) | bot})
        result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertIsNone(result.review)
        self.assertIn("no preview for a Client to review", result.reason)
        self.assertFalse(pending_wakes(self.env.registry))

    def test_an_unreadable_preview_does_not_request_another_deployment(self) -> None:
        self._assign_client()
        admin = self.env(user=self.admin.ids[0], su=False)
        target = Mock()
        with (
            patch.object(hosts, "lane_host", return_value=target),
            patch.object(inventory, "read_from_host", side_effect=inventory.InventoryUnavailable("Preview unavailable")),
        ):
            result = merges.prepare_client_review(admin, PRODUCT, CHANGE.number)
        self.assertFalse(pending_wakes(self.env.registry))
        self.assertEqual(result.next_actor, "Launchplane")
        self.assertIsNone(result.review)

    def test_the_client_reviews_only_after_the_tested_build_reaches_the_preview(self) -> None:
        self._assign_client()
        with patch.object(merges, "read_preview", return_value=PreviewReading("other-build")):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual(result.next_actor, "Preview worker")
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))
        [wake] = pending_wakes(self.env.registry)
        self.assertEqual((wake.repository, wake.repository_id), (SOURCE.repository, FIXTURE.repository_id))

    def _sleeping_preview(self, lane: str) -> LaneRegistration:
        registration = records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": lane})
        records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": lane,
                "lane_id": registration.id,
                "work": Work.BEGIN_MAINTENANCE,
                "stands": Stands.DONE,
                "preview_idle_before": datetime.now(UTC).replace(tzinfo=None),
            }
        )
        return registration

    def test_preparing_review_wakes_an_idle_preview_before_asking_the_client(self) -> None:
        self._assign_client()
        registration = self._sleeping_preview(f"preview-{CHANGE.number}")
        host = hosts.Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"))
        with (
            patch.object(merges, "read_preview", return_value=PreviewReading("", paused=True)),
            patch.object(preview_idle, "lane_host", return_value=host),
        ):
            result = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertEqual(result.next_actor, "Preview worker")
        wakes = records(self.env, MoveRequest).search([("lane_id", "=", registration.ids[0]), ("work", "=", Work.END_MAINTENANCE)])
        self.assertEqual(len(wakes), 1)
        self.assertEqual(len(pending_wakes(self.env.registry)), 1)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))

    def test_a_pending_ask_wakes_a_preview_that_fell_asleep_and_says_when_it_waits_for_room(self) -> None:
        self._assign_client()
        registration = self._sleeping_preview(f"preview-{CHANGE.number}")
        host = hosts.Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"))
        pending = merges.Pending(CHANGE.head, 0, started=True)
        admin = self.env(user=self.admin.ids[0], su=False)
        with (
            patch.object(merges, "read_preview", return_value=PreviewReading("", paused=True)),
            patch.object(preview_idle, "lane_host", return_value=host),
        ):
            merges.prepare_review(admin, PRODUCT, CHANGE.number, pending)
            wake = records(self.env, MoveRequest).search(
                [("lane_id", "=", registration.ids[0]), ("work", "=", Work.END_MAINTENANCE)]
            )
            self.assertEqual(len(wake), 1)
            wake.error = store.ROOM_WAIT
            self.assertEqual(merges.prepare_review(admin, PRODUCT, CHANGE.number, pending).reason, store.ROOM_WAIT)

    def test_only_approval_needs_to_wake_a_sleeping_preview(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        lane = f"preview-{review.change}"
        registration = self._sleeping_preview(lane)
        moves = records(self.env, MoveRequest)
        host = hosts.Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"))
        paused = LaneAnswer(
            product=PRODUCT,
            lane=lane,
            condition=Condition.IN_MAINTENANCE,
            work=None,
            a_move_is_at_work=False,
            in_maintenance=True,
            in_maintenance_since=None,
            findings=[],
            problems=[],
            release_under_way=[],
            left_unfinished=[],
            parts={},
        )
        observation = RunningAnswer(
            read_at=datetime.now(UTC),
            instances=[],
            background_services=[],
            data_sets=[],
            networks=[],
            web_addresses=[],
            lanes=[paused],
            requests=[],
            cancels=[],
        )
        snapshot = inventory.Snapshot(observation.model_dump_json().encode(), {}, {(PRODUCT, lane): self.product.ids[0]}, {}, {}, {})
        wakes = [("lane_id", "=", registration.id), ("work", "=", Work.END_MAINTENANCE)]
        with (
            patch.object(hosts, "lane_host", return_value=host),
            patch.object(preview_idle, "lane_host", return_value=host),
            patch.object(inventory, "read_from_host", return_value=replace(snapshot, lanes={})) as read,
        ):
            self._decide(client, review)
            read.side_effect = inventory.InventoryUnavailable("Fixture unavailable")
            self._decide(client, review)
            self.assertFalse(moves.search_count(wakes))
            read.side_effect = None
            read.return_value = snapshot
            approval = self._decide(client, review)
            self.assertEqual(approval.status, HTTPStatus.CONFLICT)
            self.assertFalse(review["approved_by_id"] or review["declined_by_id"] or review.finished)
            wake = preview_idle.pending_preview_move(self.env, self.product.ids[0], lane).ensure_one()
            records(self.env, AttemptRecord).create([{"request_id": wake.id}])
            observation.requests.append(with_history(wake))
            waking = replace(snapshot, body=observation.model_dump_json().encode())
            self.assertTrue(preview_idle.describe_preview(self.env, self.product, lane, waking).paused)
            self.assertEqual(self._decide(client, review, approve=False).outcome, "declined")
        self.assertEqual(moves.search_count(wakes), 1)
        self.assertFalse(review["approved_by_id"])
        self.assertEqual(review["declined_by_id"].id, client)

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
        self.host.preview.assert_called_once_with(SOURCE, self.host.change.return_value)

    def test_prelaunch_merges_without_a_client_hold_only_until_first_live_release(self) -> None:
        self._assign_client()
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.public_address = "https://merge-site.example"
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        self.product.production_use = PRELAUNCH
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            result = merges.prepare_client_review(admin, PRODUCT, CHANGE.number)
        self.assertIsNone(result.review)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Before launch").landed, LANDED)
        self.host.change.side_effect = None
        self.product.production_use = FIRST_LIVE_RELEASE
        self.assertEqual(merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Before launch").status, HTTPStatus.CONFLICT)
        later = replace(CHANGE, number=CHANGE.number + 1)
        self.host.change.return_value = later
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertTrue(merges.prepare_client_review(admin, PRODUCT, later.number).review)
        self.product.production_use = PRELAUNCH
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))
        self.assertEqual(merges.run(admin, PRODUCT, later.number).outcome, "ready")

    def test_other_changes_can_merge_while_a_review_waits(self) -> None:
        client = self._assign_client()
        first = self._open_review()
        self.assertEqual(self._open_review(), first)
        later = replace(CHANGE, number=CHANGE.number + 1)
        self.host.change.return_value = later
        admin = self.env(user=self.admin.ids[0], su=False)
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            other = merges.prepare_client_review(admin, PRODUCT, later.number)
            if other.review is None:
                raise AssertionError(other.reason)
            waiting = merges.current_review(self.env, self.product, later.number, FIXTURE.repository_id)
            self.assertEqual(self._decide(client, waiting).outcome, "approved")
        self.request.session.uid = self.admin.ids[0]
        self.host.change.side_effect = [later, replace(later, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, PRODUCT, later.number, HEAD).landed, LANDED)
        self.assertFalse(first.finished)

    def test_stale_tabs_and_unreadable_or_replaced_builds_cannot_approve(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        for serving, submitted in ((BUILD, "wrong"), ("new", BUILD), ("", BUILD), (None, BUILD)):
            with patch.object(merges, "read_preview", return_value=PreviewReading(serving)):
                self.assertEqual(self._decide(client, review, build=submitted).status, HTTPStatus.CONFLICT)
        self.assertFalse(review["approved_by_id"])
        self.assertFalse(self._merge().landed)
        self.host.submit_merge.assert_not_called()

    def test_decline_and_reassignment_never_supply_approval(self) -> None:
        client = self._assign_client()
        review = self._open_review()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(self._decide(client, review, approve=False).outcome, "declined")
            self.assertEqual(self._decide(client, review).status, HTTPStatus.CONFLICT)
            self.request.session.uid = self.admin.ids[0]
            again = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
            self.assertEqual((again.review, again.reason), (None, merges.CLIENT_DECLINED))
        self.assertEqual(self._merge().reason, merges.CLIENT_DECLINED)
        self.host.change.return_value = replace(CHANGE, head=LANDED)
        self.host.same_change.return_value = False
        fresh = self._open_review()
        self.assertNotEqual(fresh, review)
        self.assertFalse(fresh["approved_by_id"])
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(self._decide(client, fresh).outcome, "approved")
        self.product["client_id"] = self.env.ref("base.public_user")["partner_id"].id
        self.assertEqual(self._decide(client, fresh).status, HTTPStatus.NOT_FOUND)
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_approval_never_merges_and_a_retry_lands_only_the_checked_rebased_tree(self) -> None:
        review = self._approved()
        self.host.submit_merge.assert_not_called()
        self.assertFalse(review.landed)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))
        new = replace(CHANGE, base="1" * 40, head="2" * 40)
        self.host.change.return_value = new
        self.host.merge_base.return_value = new.base
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.assertEqual(self._merge(new.head).status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (new.base, new.head))
        self.host.preview.return_value = Publication(2, 1, "new")
        self.host.submit_merge.side_effect = MergeRefused("Git host refused.")
        self.assertEqual(self._merge(new.head).status, HTTPStatus.CONFLICT)
        self.host.submit_merge.side_effect = None
        self.host.change.side_effect = [new, replace(new, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (new.base, new.head))
        self.assertEqual(self._merge(new.head).landed, LANDED)
        self.assertEqual((review.head, review.base, review.preview_build), (HEAD, BASE, BUILD))
        self.assertEqual(review.landed, LANDED)
        self.host.rules.assert_called_with(new.base)
        self.host.submit_merge.assert_called_with(new)

    def test_changed_or_unprovable_diff_requires_a_fresh_decision(self) -> None:
        prior = self._approved()
        new = replace(CHANGE, head="2" * 40)
        self.host.change.return_value = new
        self.host.merge_base.return_value = new.base
        self.host.commit.return_value = Commit(CANDIDATE, TREE, (BASE, new.head))
        self.host.same_change.return_value = False
        self.assertEqual(self._merge(new.head).status, HTTPStatus.CONFLICT)
        fresh = self._open_review()
        self.assertTrue(prior.finished)
        self.assertFalse(fresh["approved_by_id"])
        self.assertEqual(self._merge(new.head).next_actor, "Client")
        self.host.submit_merge.assert_not_called()

    def test_a_lost_merge_reply_is_recovered_without_another_client_click(self) -> None:
        review = self._approved()
        self.host.submit_merge.side_effect = GitHostError("Lost reply.")
        self.assertEqual(self._merge().status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt = merges.in_flight(self.receipts, FIXTURE)
        self.assertTrue(receipt)
        self.assertEqual(self._merge().status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt.unmerged_at = datetime.now(UTC).replace(tzinfo=None) - merges.MERGE_SETTLE_WAIT
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.CHECKS)
        self.assertFalse(self._merge().landed)
        self.host.change.return_value = replace(CHANGE, merged=True, candidate=LANDED)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(self._merge().landed, LANDED)
        self.assertEqual(self._merge().landed, LANDED)
        self.assertEqual(review.landed, LANDED)
        self.host.submit_merge.assert_called_once()

    def test_the_wrong_landed_tree_never_confirms_an_approved_merge(self) -> None:
        review = self._approved()
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, "other-tree", (BASE, HEAD))
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.assertFalse(review.landed)
        self.host.change.side_effect = None
        self.host.change.return_value = replace(CHANGE, merged=True, candidate=LANDED)
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)

    def test_upgrade_retires_old_invitations_but_keeps_unknown_merge_outcomes(self) -> None:
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "ALTER TABLE launchplane_merge_receipt ADD COLUMN IF NOT EXISTS merge_attempt varchar"
        )
        values = {
            "change": CHANGE.number,
            "target": CHANGE.target,
            "head": HEAD,
            "base": BASE,
            "tree": TREE,
            "preview_build": BUILD,
            "reason": "Preview",
            "actor_id": self.admin.id,
            "finished": False,
        }
        invitation = self.receipts.create(dict(values, repository="other"))
        attempt = self.receipts.create(dict(values, repository=str(FIXTURE.repository_id)))
        self.env.flush_all()
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "UPDATE launchplane_merge_receipt SET merge_attempt = %s WHERE id = %s", ["uncertain", attempt.id]
        )
        [migration] = Path(__file__).resolve().parents[1].glob("upgrades/*/pre-preview.py")
        run_path(str(migration))["migrate"](self.env.cr, "")
        self.env.invalidate_all()
        self.assertTrue(invitation.finished)
        self.assertEqual(merges.in_flight(self.receipts, FIXTURE), attempt)

    def test_a_live_product_merges_on_a_reason_only_while_the_director_is_its_client(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.product.public_address = "https://example.com"
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": "production"})
        odoo = {
            "database": {"image": "postgres:16"},
            "odoo": asdict(SOURCE)
            | {"addons_path": ["/odoo/addons"], "modules": ["base"], "attachment": "Fixture", "sha256": "a" * 64},
        }
        bot = {"publisher": asdict(SOURCE), "single_instance": True, "health_path": "/health", "port": 8787}
        for description in (bot, odoo):
            self.product["description"] = description
            self.assertEqual(merges.run(admin, PRODUCT, 42).outcome, "ready")
            self.assertEqual(merges.run(admin, PRODUCT, 42, HEAD).status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, PRODUCT, 42, HEAD, "Internal").landed, LANDED)
        self.host.change.reset_mock(side_effect=True)
        self.host.submit_merge.reset_mock()
        self._assign_client()
        self.assertEqual(merges.run(admin, PRODUCT, 42, HEAD, "Internal").reason, merges.ASK_FIRST)
        self.host.submit_merge.assert_not_called()

    def test_a_change_whose_notes_say_nothing_to_test_merges_without_asking_and_says_so(self) -> None:
        self._assign_client()
        self.host.confirm_change.return_value = UNSEEN
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        links = replace(UNSEEN, body=f"Why.\r\n\r\n{NOTHING}\r\n\r\nhttps://example.com/session\r\n\r\n## Checked\r\n\r\nTests.")
        self.host.change.side_effect = [links, UNSEEN, replace(UNSEEN, merged=True, candidate=LANDED)]
        self.assertEqual(self._merge("").outcome, "ready")
        self.assertEqual(self._merge().landed, LANDED)
        receipt = self.receipts.search([("landed", "=", LANDED)])
        self.assertEqual((receipt.reason, receipt["review_id"].ids), (merges.NOT_ASKED, []))

    def test_missing_unclear_or_generated_notes_still_ask_the_client(self) -> None:
        self._assign_client()
        section = "## Client test notes\n\n"
        statement = NOTHING.removeprefix(section)
        for body in (
            "",
            statement,
            section,
            f"## Notes\n\n{statement}",
            f"{section}Nothing to test.",
            f"{section}Nothing for the Client to test.",
            f"{section}Nothing for the Client to test:\n\n- except the prices",
            f"{section}Nothing for the Client to test in the shop: prices change.",
            f"{section}Order totals include shipping. {statement}",
            f"{section}Client change: {statement}",
            f"{NOTHING}\n\nClient change: order totals include shipping.",
            f"{NOTHING}\n\nOrder totals now include shipping.",
            f"{NOTHING}\nExcept the new prices.",
            f"{NOTHING}\n\n### Prices\n\nPrices went up.",
            f"{NOTHING}\n\n## Client test notes\n\nPrices went up.",
            f"{NOTHING}\n\n<div>Check the new invoice total.</div>",
            f"{NOTHING}\n\n![Check the new invoice total](https://example.com/invoice.png)",
            f"{NOTHING}\n\n## Client test notes <!-- revised -->\n\nPrices went up.",
            f"{NOTHING}\n\n## Why\n\n**Client change:** prices went up.",
            f"```\n{NOTHING}\n```",
            f"{NOTHING}\n\n## **Client  test notes**\n\nCheck the new invoice totals.",
            f"{NOTHING}\n\n## Why\n\n1. Client change: prices went up.",
            f"{section}Nothing for the Client to test: ?",
            f"Totals include shipping.\n\n<!--\n{NOTHING} -->",
        ):
            self.host.change.return_value = self.host.confirm_change.return_value = replace(UNSEEN, body=body)
            self.assertEqual(self._merge().reason, merges.ASK_FIRST, body)
        self.host.change.return_value = self.host.confirm_change.return_value = replace(UNSEEN, author=merges.RENOVATE)
        self.assertEqual(self._merge().reason, merges.ASK_FIRST)
        self.host.submit_merge.assert_not_called()

    def test_notes_never_stand_in_for_the_answer_of_a_client_who_was_asked(self) -> None:
        client = self._assign_client()
        self.host.change.return_value = self.host.confirm_change.return_value = UNSEEN
        review = self._open_review()
        newer = replace(UNSEEN, head=LANDED)
        for change in (UNSEEN, newer):
            self.host.change.return_value = self.host.confirm_change.return_value = change
            self.assertEqual(self._merge(change.head).next_actor, "Client")
        self.assertEqual(self._decide(client, review, approve=False).outcome, "declined")
        for change in (UNSEEN, newer):
            self.host.change.return_value = self.host.confirm_change.return_value = change
            self.assertEqual(self._merge(change.head).reason, merges.CLIENT_DECLINED)
        self.host.change.return_value = UNSEEN
        self.request.session.uid = client
        self.assertEqual(merges.undo_answer(self.env(user=client, su=False), review.ids[0]).outcome, "review_reopened")
        self.assertEqual(self._merge().next_actor, "Client")
        other = review_client(self.env, "later-client")
        self.product.write({"client_id": other["partner_id"].id})
        self.assertEqual(self._merge().reason, merges.ASK_FIRST)
        # The repository moved to another product, and its changes with it.
        self.receipts.search([("change", "=", CHANGE.number)]).write({"product_id": self._register_live("fixture/shop").id})
        self.assertEqual(self._merge().reason, merges.ASK_FIRST)
        self.host.submit_merge.assert_not_called()

    def test_notes_corrected_or_a_client_asked_during_the_checks_stop_an_unasked_merge(self) -> None:
        client = self._assign_client()
        self.host.change.return_value = UNSEEN
        self.host.confirm_change.return_value = replace(UNSEEN, body="## Client test notes\n\nOrder totals include shipping.")
        self.assertEqual(self._merge().reason, merges.ASK_FIRST)

        def decline_meanwhile(_change: Change) -> Change:
            self._decide(client, self._open_review(), approve=False)
            return UNSEEN

        self.host.confirm_change.side_effect = decline_meanwhile
        self.assertEqual(self._merge().status, HTTPStatus.CONFLICT)
        self.host.submit_merge.assert_not_called()

    def test_a_client_is_not_asked_about_a_change_already_on_its_way_to_merge(self) -> None:
        self._assign_client()
        self.host.change.return_value = self.host.confirm_change.return_value = UNSEEN
        asked: list[merges.Result] = []

        def ask_meanwhile(_change: Change) -> None:
            admin = self.env(user=self.admin.ids[0], su=False)
            with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
                asked.append(merges.prepare_client_review(admin, PRODUCT, CHANGE.number))
            raise OperationalError("Connection lost after the merge was sent.")

        self.host.submit_merge.side_effect = ask_meanwhile
        self.assertEqual(self._merge().status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual([(each.review, each.next_actor) for each in asked], [(None, "Launchplane")])
        self.assertTrue(merges.in_flight(self.receipts, FIXTURE))
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "UPDATE launchplane_merge_receipt SET create_date = create_date - %s", [merges.MERGE_SETTLE_WAIT]
        )
        self.host.change.return_value = CHANGE
        self.assertTrue(self._open_review())

    def test_an_ask_prepared_before_the_change_landed_reaches_no_client(self) -> None:
        self._assign_client()

        def land_meanwhile(*_reading: object) -> PreviewReading:
            self.host.change.side_effect = [UNSEEN, replace(UNSEEN, merged=True, candidate=LANDED)]
            self.assertEqual(self._merge().landed, LANDED)
            return PreviewReading(BUILD)

        self.host.change.return_value = self.host.confirm_change.return_value = UNSEEN
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        with patch.object(merges, "read_preview", side_effect=land_meanwhile):
            asked = merges.prepare_client_review(self.env(user=self.admin.ids[0], su=False), PRODUCT, CHANGE.number)
        self.assertIsNone(asked.review)

    def test_bearer_sudo_and_non_admin_sessions_cannot_merge(self) -> None:
        ordinary = self.env.ref("base.public_user")
        self.assertFalse(merges.admin_session(self.env(user=self.admin.ids[0], su=True)))
        self.request.session.uid = ordinary.ids[0]
        self.assertFalse(merges.admin_session(self.env(user=ordinary.ids[0], su=False)))
        self.request.session.uid = self.admin.ids[0]
        self.request.httprequest.headers = {"Authorization": "Bearer machine"}
        self.assertFalse(merges.admin_session(self.env(user=self.admin.ids[0], su=False)))
        self.host.submit_merge.assert_not_called()

    def test_a_change_without_its_own_verified_build_waits_even_if_host_is_green(self) -> None:
        self.host.preview.return_value = None
        result = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, 42, HEAD, "Internal")
        self.assertEqual((result.status, result.next_actor), (HTTPStatus.CONFLICT, "CI"))
        self.host.submit_merge.assert_not_called()

    def test_a_merge_that_would_land_other_files_than_the_change_waits(self) -> None:
        commits = {CANDIDATE: Commit(CANDIDATE, "f" * 40, (BASE, HEAD)), HEAD: Commit(HEAD, TREE, (BASE,))}
        self.host.commit.side_effect = commits.__getitem__
        result = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, 42, HEAD, "Internal")
        self.assertEqual((result.status, result.next_actor), (HTTPStatus.CONFLICT, "Change author"))
        self.host.submit_merge.assert_not_called()

    def test_merge_uses_the_checked_candidate_after_mergeability_settles(self) -> None:
        first = replace(CHANGE, base="1" * 40, readiness=MergeReadiness.UNKNOWN, candidate="")
        self.host.change.side_effect = [first, CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        result = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, 42, HEAD, "Internal")
        self.assertEqual(result.landed, LANDED, result.reason)
        self.host.rules.assert_called_once_with(BASE)
        self.host.preview.assert_called_once_with(SOURCE, CHANGE)
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_merge_waits_when_the_reread_is_still_unknown(self) -> None:
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.UNKNOWN, candidate="")
        with patch.object(pressed_merges, "review_host", return_value=nullcontext(self.host)):
            result = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, 42, HEAD, "Internal")
        self.assertEqual((result.outcome, result.next_actor), ("updating", "Launchplane"))
        self.host.submit_merge.assert_not_called()

    def test_merge_refuses_if_the_head_changes_during_the_reread(self) -> None:
        first = replace(CHANGE, readiness=MergeReadiness.UNKNOWN, candidate="")
        self.host.change.side_effect = [first, replace(CHANGE, head=LANDED)]
        result = merges.run(self.env(user=self.admin.ids[0], su=False), PRODUCT, 42, HEAD, "Internal")
        self.assertEqual((result.outcome, result.head), ("waiting", LANDED))
        self.host.commit.assert_not_called()
        self.host.submit_merge.assert_not_called()

    def test_merge_rechecks_unknown_only_after_the_previous_outcome_settles(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.submit_merge.side_effect = OperationalError("Connection lost before the merge was sent.")
        self.assertEqual(merges.run(admin, PRODUCT, 42, HEAD, "Internal").status, HTTPStatus.SERVICE_UNAVAILABLE)

        unknown = replace(CHANGE, readiness=MergeReadiness.UNKNOWN, candidate="")
        self.host.change.return_value = unknown
        self.host.change.reset_mock()
        self.assertEqual(merges.run(admin, PRODUCT, 42).status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.host.change.assert_called_once_with(42)
        receipt = merges.in_flight(self.receipts, FIXTURE)
        receipt.unmerged_at = datetime.now(UTC).replace(tzinfo=None) - merges.MERGE_SETTLE_WAIT

        self.host.change.side_effect = [unknown, CHANGE]
        self.assertEqual(merges.run(admin, PRODUCT, 42).outcome, "ready")
        self.assertTrue(receipt.finished)
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_already_merged_requires_the_head_that_actually_landed(self) -> None:
        self.host.change.return_value = replace(CHANGE, head=LANDED, merged=True)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        admin = self.env(user=self.admin.ids[0], su=False)
        self.assertEqual(merges.run(admin, PRODUCT, 42, LANDED, "Internal").status, HTTPStatus.CONFLICT)
        result = merges.run(admin, PRODUCT, 42, HEAD, "Internal")
        self.assertEqual(result.outcome, "already_merged")
        self.assertEqual(result.head, HEAD)
        self.host.submit_merge.assert_not_called()

    def _record_preview_update(self, build: str, code: int, *, suffix: str = MODULE_UPDATE_SUFFIX) -> None:
        lane = f"preview-{CHANGE.number}"
        target = LaneBuild(product=PRODUCT, lane=lane, build=build)
        update = Update(target, f"fixture{suffix}", DataSetUse("copy", "network", "db"), ("odoo", "-u", "fixture"))
        request = records(self.env, MoveRequest).create(
            {
                "product": target.product,
                "product_id": self.product.id,
                "lane": target.lane,
                "build": build,
                "work": Work.MOVE,
                "stands": Stands.FAILED if code else Stands.DONE,
            }
        )
        attempt = records(self.env, AttemptRecord).create({"request_id": request.id})
        command_host = Mock()
        command_host.run_once.return_value = CommandResult(code, "")
        did, error = told(update, run_update(command_host, update, Witness()) or update)
        records(self.env, EventRecord).create({"attempt_id": attempt.id, "did": did, "error": error})

    def test_a_failed_preview_module_update_blocks_merge_until_the_update_passes(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self._record_preview_update(f"{SOURCE.image}@sha256:{'b' * 64}", 1)
        self._record_preview_update(BUILD, 1, suffix="-scrub-check")
        self.assertEqual(merges.run(admin, PRODUCT, CHANGE.number).outcome, "ready")

        self._record_preview_update(BUILD, 1)
        readiness = merges.run(admin, PRODUCT, CHANGE.number)
        self.assertEqual(readiness.outcome, "waiting")
        self.assertTrue(readiness.reason)
        self.assertTrue(readiness.next_actor)
        self.assertEqual(merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Internal").outcome, "waiting")
        self.host.submit_merge.assert_not_called()
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))

        self._record_preview_update(BUILD, 0)
        self.assertEqual(merges.run(admin, PRODUCT, CHANGE.number).outcome, "ready")

    def test_unchanged_open_change_allows_retry_after_the_observation_window(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.submit_merge.side_effect = OperationalError("Connection lost before the merge was sent.")
        first = merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id))])
        self.assertEqual(receipt.reason, "Internal documentation")
        self.assertFalse(receipt.finished)

        observed = CHANGE

        def observe(number: int) -> Change:
            return observed if number == 42 else replace(CHANGE, number=number)

        self.host.change.side_effect = observe
        waiting = merges.run(admin, PRODUCT, 43)
        self.assertEqual(waiting.status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertFalse(receipt.finished)
        elapsed = datetime.now(UTC).replace(tzinfo=None) - merges.MERGE_SETTLE_WAIT
        receipt.unmerged_at = elapsed
        observed = replace(CHANGE, base=LANDED)
        self.assertEqual(merges.run(admin, PRODUCT, 43).status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertFalse(receipt.finished)
        receipt.unmerged_at = elapsed
        self.assertEqual(merges.run(admin, PRODUCT, 43).outcome, "ready")
        self.assertTrue(receipt.finished)
        self.assertFalse(receipt.landed)
        self.host.submit_merge.assert_called_once_with(CHANGE)
        self.host.submit_merge.side_effect = None
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation").outcome, "merged")
        self.assertEqual(self.host.submit_merge.call_count, 2)

    def test_a_branch_cleanup_error_does_not_reopen_the_merge_or_hold_the_next_change(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.host.delete_branch.side_effect = GitHostError("Branch cleanup refused.")
        with self.assertLogs(merges.__name__, level="WARNING"):
            result = merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Internal documentation")
        self.assertEqual(result.outcome, "merged")
        self.assertEqual(result.landed, LANDED)
        self.assertTrue(result.next_actor)
        self.assertFalse(merges.in_flight(self.receipts, FIXTURE))

    def test_a_merge_that_lands_after_the_first_open_read_never_becomes_ready(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.submit_merge.side_effect = OperationalError("Connection lost after the merge was sent.")
        first = merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)
        early = merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation")
        self.assertEqual(early.status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertIn("outcome unknown", early.reason)
        self.host.change.return_value = replace(CHANGE, head=LANDED, merged=True)
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        result = merges.run(admin, PRODUCT, 42)
        self.assertEqual(result.outcome, "already_merged")
        self.assertEqual(result.head, HEAD)
        self.assertEqual(result.landed, LANDED)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id))])
        self.assertTrue(receipt.finished)
        self.assertEqual(receipt.landed, LANDED)
        self.assertEqual(merges.run(admin, PRODUCT, 42).head, HEAD)
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_open_readback_after_dispatch_starts_the_observation_window(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        result = merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation")
        self.assertEqual(result.status, HTTPStatus.SERVICE_UNAVAILABLE)
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id)), ("change", "=", 42)])
        self.assertTrue(receipt.unmerged_at)
        self.assertFalse(receipt.finished)

    def test_an_unverifiable_landing_leaves_the_next_change_free_to_merge(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.submit_merge.side_effect = OperationalError("Connection lost after the merge was sent.")
        first = merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)

        next_change = replace(CHANGE, number=CHANGE.number + 1)
        observed = replace(CHANGE, merged=True, candidate=LANDED)

        def read_change(number: int) -> Change:
            return observed if number == CHANGE.number else next_change

        self.host.change.side_effect = read_change
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE,))
        unverified = merges.run(admin, PRODUCT, CHANGE.number)
        self.assertEqual(unverified.status, HTTPStatus.SERVICE_UNAVAILABLE)
        next_result = merges.run(admin, PRODUCT, next_change.number)
        self.assertEqual(next_result.outcome, "ready", next_result.reason)
        self.host.delete_branch.assert_not_called()
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_a_landing_read_error_allows_another_change_and_the_original_can_recover(self) -> None:
        admin = self.env(user=self.admin.ids[0], su=False)
        self.host.submit_merge.side_effect = OperationalError("Connection lost after the merge was sent.")
        first = merges.run(admin, PRODUCT, CHANGE.number, HEAD, "Internal documentation")
        self.assertEqual(first.status, HTTPStatus.SERVICE_UNAVAILABLE)

        observed = replace(CHANGE, merged=True, candidate=LANDED)
        next_change = replace(CHANGE, number=CHANGE.number + 1)

        def read_change(number: int) -> Change:
            return observed if number == CHANGE.number else next_change

        self.host.change.side_effect = read_change
        git_host = MergeHost(Mock(), FIXTURE)
        self.host.landed.side_effect = git_host.landed
        with (
            patch.object(git_host, "commit", return_value=Commit(LANDED, TREE, (BASE, HEAD))),
            patch.object(git_host, "read", return_value={}),
            self.assertLogs(merges.__name__, level="WARNING"),
        ):
            next_result = merges.run(admin, PRODUCT, next_change.number)
        self.assertEqual(next_result.outcome, "ready", next_result.reason)
        self.host.delete_branch.assert_not_called()

        self.host.landed.side_effect = None
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        recovered = merges.run(admin, PRODUCT, CHANGE.number)
        self.assertEqual(recovered.landed, LANDED)
        self.host.delete_branch.assert_called_once_with(observed, HEAD)
        self.host.submit_merge.assert_called_once_with(CHANGE)

    def test_a_landing_on_the_wrong_branch_never_shows_merge_success(self) -> None:
        other_branch = replace(CHANGE, merged=True, target="release", candidate=LANDED)
        self.host.change.side_effect = [CHANGE, other_branch]
        admin = self.env(user=self.admin.ids[0], su=False)
        result = merges.run(admin, PRODUCT, 42, HEAD, "Internal documentation")
        self.assertEqual(result.status, HTTPStatus.CONFLICT)
        self.assertEqual(result.reason, "Landed on release, not the default branch.")
        self.assertEqual(result.next_actor, "Owner")
        receipt = self.receipts.search([("repository", "=", str(FIXTURE.repository_id)), ("change", "=", 42)])
        self.assertTrue(receipt.finished)
        self.assertEqual(receipt.landed, LANDED)
        self.host.target = "release"
        self.host.change.side_effect = None
        self.host.change.return_value = replace(other_branch, default_branch="release")
        retry = merges.run(admin, PRODUCT, 42)
        self.assertEqual(retry.status, HTTPStatus.CONFLICT)
        self.assertEqual(retry.reason, result.reason)
        self.host.delete_branch.assert_not_called()
        self.host.submit_merge.assert_called_once_with(CHANGE)


class TestOwnerRace(TransactionCase):
    def _connect(self) -> BaseCursor:
        return db_connect(self.env.cr.dbname).cursor()

    def _register(self, name: str) -> Product:
        cursor = self._connect()
        TestCase.addCleanup(self, cursor.close)
        admin = api.Environment(cursor, self.env.ref("base.user_admin").ids[0], {}, su=True)
        product = records(admin, Product).create(
            {
                "name": name,
                "client_id": admin.user["partner_id"].id,
                "responsible_id": admin.uid,
                "description": {"publisher": asdict(SOURCE)},
                "production_use": PRELAUNCH,
            }
        )
        TestCase.addCleanup(self, self._forget, product)
        cursor.commit()
        return product

    @staticmethod
    def _forget(product: Product) -> None:
        records(product.env, merges.MergeReceipt).search([("repository", "=", str(FIXTURE.repository_id))]).unlink()
        product.unlink()
        product.env.cr.commit()  # pyright: ignore[reportUnknownMemberType]

    def test_a_product_saved_just_before_the_lock_stops_the_reservation(self) -> None:
        product = self._register("race-prelaunch")
        lock_owner = merges.lock_owner

        def save_another_first(
            env: api.Environment, owners: merges.RepositoryOwners, row: Product, repository: int
        ) -> merges.Result | None:
            self._register("race-live")
            return lock_owner(env, owners, row, repository)

        no_review = merges.merge_receipts(product.env).browse()
        with (
            patch.object(self.env.registry, "cursor", self._connect),
            patch.object(merges, "repository_numbers", read_numbers),
            patch.object(merges, "lock_owner", save_another_first),
        ):
            owners = merges.read_owners(product.env)
            reserved = merges.reserve_merge(product.env, FIXTURE, owners, product, CHANGE, TREE, "Before launch", no_review, SOURCE)
        self.assertIsInstance(reserved, merges.Result)


class TestPreviewReview(HttpCase):
    def _review_fixture(self, login: str) -> merges.MergeReceipt:
        client = review_client(self.env, login)
        partner = client["partner_id"].id
        product = records(self.env, Product).create(
            {
                "name": PRODUCT,
                "client_id": partner,
                "responsible_id": self.env.uid,
                "description": {"publisher": asdict(SOURCE)},
            }
        )
        return records(self.env, merges.MergeReceipt).create(
            {
                "repository": str(FIXTURE.repository_id),
                "product_id": product.id,
                "client_id": partner,
                "change": CHANGE.number,
                "target": CHANGE.target,
                "head": HEAD,
                "base": BASE,
                "preview_build": BUILD,
                "reason": "Review",
                "actor_id": self.env.uid,
                "finished": False,
            }
        )

    def _record(self, review: merges.MergeReceipt) -> dict[str, Any]:
        shown = ["headline", "told", "details", "look", "can_agree", "can_refuse"]
        call: dict[str, Any] = {
            "model": "launchplane.client.question",
            "method": "read",
            "args": [[2 * review.ids[0]], shown],
            "kwargs": {},
        }
        sent: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "params": call}
        return self.url_open("/web/dataset/call_kw", json=sent).json()["result"][0]  # pyright: ignore[reportUnknownMemberType]

    def test_review_shows_only_the_current_client_note_and_works_without_it(self) -> None:
        login = "preview-client"
        review = self._review_fixture(login)
        review.title = "The name it was asked under"
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        host = MergeHost(Mock(), FIXTURE)
        pull: dict[str, object] = {"number": CHANGE.number, "base": {"repo": {"id": FIXTURE.repository_id}}, "head": {"sha": HEAD}}
        with (
            patch.object(merges, "review_host", return_value=nullcontext(host)),
            patch.object(host, "read", return_value=pull) as read,
        ):
            note = "Open the order <details>."
            pull["body"] = (
                f"Internal summary\n## Client test notes\n`{note}`\n[Orders][link]\n"
                "## Engineering\nInternal checks\n\n[link]: /internal-only"
            )
            record = self._record(review)
            self.assertEqual(record["told"].splitlines()[0], note)
            for private in ("Internal summary", "Internal checks", "/internal-only", str(CHANGE.number)):
                self.assertNotIn(private, record["told"])
            self.assertIn(str(CHANGE.number), record["details"])
            self.assertEqual(record["look"], preview_link(PRODUCT, CHANGE.number))
            pull["body"] = "## Client test notes\nOpen an order.\n\nhttps://claude.ai/code/session_example"
            self.assertEqual(self._record(review)["told"], "Open an order.")
            updated = "Check the new total."
            pull["body"] = (
                f"## Client test notes\n{updated}\n\n1. Open [Orders](/orders).\n2. Add shipping.\n\n```\n## Shipping\n```"
            )
            told = self._record(review)["told"]
            for line in (updated, "/orders", "2. Add shipping.", "## Shipping"):
                self.assertIn(line, told)
            pull["head"] = {"sha": LANDED}
            self.assertFalse(self._record(review)["told"])
            pull["head"] = {"sha": HEAD}
            pull["body"] = f"## Client test notes\n{review.title}\n\nOpen an order."
            named = self._record(review)
            self.assertEqual((named["headline"], named["told"]), (review.title, "Open an order."), "The title was said twice.")
            pull["body"] = None
            missing = self._record(review)
            read.side_effect = GitHostError("Host unavailable")
            for fallback in (missing, self._record(review)):
                self.assertEqual((fallback["headline"], fallback["told"] or ""), (review.title, ""))
                self.assertTrue(fallback["can_agree"] and fallback["can_refuse"])

    def test_open_preview_lands_on_the_page_the_change_names(self) -> None:
        login = "preview-look"
        review = self._review_fixture(login)
        records(self.env, LaneRegistration).create([{"product_id": review["product_id"].id, "name": f"preview-{CHANGE.number}"}])
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        address = "pr-42.shop-preview.example.com"
        host = Mock(spec=MergeHost, identity=FIXTURE)
        named = "## Client test notes\nOrder totals include shipping.\n\nClient change: [Open an order.](/odoo/orders?view=list)"
        elsewhere = "## Client test notes\nClient change: [Totals](https://elsewhere.example/orders) and [more](//elsewhere.example)"
        with (
            patch.object(merges, "review_host", return_value=nullcontext(host)),
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD, address=address)),
        ):
            for body, page in ((named, "/odoo/orders?view=list"), (elsewhere, "/"), ("", "/")):
                host.change.return_value = replace(CHANGE, body=body)
                self.assertEqual(self._opens(), f"https://{address}{page}")
            host.change.side_effect = GitHostError("Host unavailable")
            self.assertEqual(self._opens(), f"https://{address}/")

    def test_a_starting_or_sleeping_preview_page_shows_the_age_of_its_own_copy(self) -> None:
        login = "preview-age"
        product = self._review_fixture(login)["product_id"]
        lane = f"preview-{CHANGE.number}"
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": lane}])
        opening = records(self.env, MoveRequest).create(
            [
                {
                    "product": PRODUCT,
                    "product_id": product.id,
                    "lane": lane,
                    "work": Work.MOVE,
                    "stands": Stands.WORKING,
                }
            ]
        )
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        path = preview_link(PRODUCT, CHANGE.number)
        key = PRODUCT, lane
        now = datetime.now(UTC)
        observed = LaneAnswer(
            product=PRODUCT,
            lane=lane,
            condition=Condition.GOOD,
            work=None,
            a_move_is_at_work=False,
            in_maintenance=True,
            in_maintenance_since=now,
            findings=[],
            problems=[],
            release_under_way=[],
            left_unfinished=[],
            parts={},
        )
        raw = inventory.LaneInventory(read_at=now, lanes=[observed], instances=[], web_addresses=[]).model_dump_json().encode()
        snapshot = inventory.Snapshot(raw, {}, {key: product.id}, {}, {}, {})
        copying: inventory.CopyAges = {(PRODUCT, "testing"): now, key: now - timedelta(days=6)}
        with (
            patch.object(inventory, "read_from_host") as read,
            patch.object(hosts, "lane_host"),
            patch.object(preview_idle, "is_paused_preview", return_value=True),
        ):
            for ages, words in (
                (copying, "Data 6 days old"),
                ({key: None}, "Data age unknown"),
                ({(PRODUCT, "testing"): now}, ""),
            ):
                with self.subTest(words=words):
                    read.return_value = replace(snapshot, copy_ages=ages)
                    page = self.url_open(path)  # pyright: ignore[reportUnknownMemberType]
                    self.assertEqual(page.status_code, HTTPStatus.OK)
                    self.assertIn("Starting. About a minute.", page.text)
                    content = html.fromstring(page.text)
                    self.assertEqual(
                        content.xpath("normalize-space(//div[contains(@class, 'lp_preview_entry')]/p[@class='small text-muted'])"),
                        words,
                    )
            opening.record_end(Stands.DONE)
            read.return_value = replace(snapshot, copy_ages=copying)
            sleeping = self.url_open(path)  # pyright: ignore[reportUnknownMemberType]
            self.assertIn("This preview is asleep.", sleeping.text)
            self.assertIn("Data 6 days old", sleeping.text)
            removed = self.url_open(f"{path}/details")  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(removed.status_code, HTTPStatus.NOT_FOUND)

    def test_a_preview_that_failed_says_it_waits_for_someone(self) -> None:
        login = "preview-failed"
        product = self._review_fixture(login)["product_id"]
        lane = f"preview-{CHANGE.number}"
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": lane}])
        start = {"product": PRODUCT, "product_id": product.id, "lane": lane, "work": Work.MOVE, "run": "1", "build": BUILD}
        records(self.env, MoveRequest).create(start | {"stands": Stands.FAILED})
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        with patch.object(merges, "read_preview", return_value=PreviewReading("")):
            page = self.url_open(preview_link(PRODUCT, CHANGE.number))  # pyright: ignore[reportUnknownMemberType]
        self.assertIn("won't be tried again by itself", page.text)

    def _opens(self) -> str:
        link = preview_link(PRODUCT, CHANGE.number)
        return self.url_open(link, allow_redirects=False).headers["Location"]  # pyright: ignore[reportUnknownMemberType]

    def test_the_client_can_withdraw_a_decline_without_approving_the_change(self) -> None:
        login = "preview-undo"
        review = self._review_fixture(login)
        path = f"/change-reviews/{review.id}"
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        host = Mock(spec=MergeHost, identity=FIXTURE)
        with (
            patch.object(merges, "review_host", return_value=nullcontext(host)),
            patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)),
        ):
            form = {"csrf_token": self.csrf_token(), "head": HEAD, "build": BUILD}
            declined = self.url_open(f"{path}/decline", data=form)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(declined.status_code, HTTPStatus.OK)
            undo = {"csrf_token": self.csrf_token()}
            host.merge_base.return_value = BASE
            host.same_change.side_effect = lambda _base, head, _now, current, strict: head == current  # pyright: ignore[reportUnknownLambdaType]
            for unavailable in (replace(CHANGE, state="closed"), replace(CHANGE, head=LANDED)):
                host.change.return_value = unavailable
                refused = self.url_open(f"{path}/undo-decline", data=undo)  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(refused.status_code, HTTPStatus.CONFLICT)
            host.change.return_value = CHANGE
            reopened = self.url_open(f"{path}/undo-decline", data=undo)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(reopened.status_code, HTTPStatus.OK)
            current = records(self.env, merges.MergeReceipt).browse(reopened.json()["review"])
            self.assertTrue(review["declined_by_id"])
            self.assertFalse(current.finished or current["declined_by_id"] or current["approved_by_id"])
            self.assertEqual((current.head, current.preview_build), (review.head, review.preview_build))
            self.assertEqual(current["actor_id"], review["declined_by_id"])
            self.assertEqual(self.url_open(f"{path}/undo-decline", data=undo).status_code, HTTPStatus.CONFLICT)  # pyright: ignore[reportUnknownMemberType]

    def test_missing_client_review_keeps_browser_navigation_and_json_error_contract(self) -> None:
        login = "preview-missing"
        review_client(self.env, login)
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        path = "/change-reviews/999999"
        browser = self.url_open(path, headers={"Accept": "text/html"}, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
        script = self.url_open(path, headers={"Accept": "application/json"})  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(browser.headers["Location"], "/odoo/launchplane-products")
        self.assertEqual(script.status_code, 404)
        self.assertIn("error", script.json())

    def test_opening_a_preview_follows_the_address_its_route_answers(self) -> None:
        login = "preview-open"
        client = review_client(self.env, login)
        product = records(self.env, Product).create(
            {"name": PRODUCT, "client_id": client["partner_id"].id, "responsible_id": self.env.uid}
        )
        lane = f"preview-{CHANGE.number}"
        records(self.env, LaneRegistration).create({"product_id": product.id, "name": lane})
        key, internal = (PRODUCT, lane), web_address_of(PRODUCT, lane)
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        for public_host in (f"pr-{CHANGE.number}.site-preview.example", None):
            address = WebAddressJudged(
                web_address=internal,
                product=PRODUCT,
                lane=lane,
                sends_to_container="preview",
                answers=True,
                shows_back_soon_page=False,
                error=None,
                says="answering",
                standing=Standing.GOOD,
                public_host=public_host,
            )
            body = inventory.LaneInventory(read_at=datetime.now(UTC), lanes=[], instances=[], web_addresses=[address])
            snapshot = inventory.Snapshot(body.model_dump_json().encode(), {}, {key: product.ids[0]}, {key: BUILD}, {}, {})
            with (
                patch.object(hosts, "lane_host", return_value=Mock()),
                patch.object(inventory, "read_from_host", return_value=snapshot),
            ):
                opened = self.url_open(preview_link(PRODUCT, CHANGE.number), allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(opened.headers["Location"], f"https://{public_host or internal}/")

    def test_preview_wake_failure_gives_browsers_a_retry_link_and_keeps_json_for_scripts(self) -> None:
        login = "preview-wake"
        client = review_client(self.env, login)
        product = records(self.env, Product).create(
            {"name": PRODUCT, "client_id": client["partner_id"].id, "responsible_id": self.env.uid}
        )
        records(self.env, LaneRegistration).create({"product_id": product.id, "name": f"preview-{CHANGE.number}"})
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]
        path = preview_link(PRODUCT, CHANGE.number)
        form = {"csrf_token": self.csrf_token()}
        with (
            patch.object(hosts, "lane_host", return_value=Mock()),
            patch.object(inventory, "read_from_host", side_effect=inventory.InventoryUnavailable("Fixture read failed")),
        ):
            browser = self.url_open(f"{path}/wake", data=form, headers={"Accept": "text/html"})  # pyright: ignore[reportUnknownMemberType]
            script = self.url_open(f"{path}/wake", data=form)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(browser.status_code, 503)
        self.assertTrue(browser.headers["Content-Type"].startswith("text/html"))
        self.assertIn(path, [link.get("href") for link in html.fromstring(browser.content).iter("a")])
        self.assertEqual(script.status_code, 503)
        self.assertEqual(script.json()["next_actor"], "Control administrator")

    def _page(self, path: str) -> html.HtmlElement:
        return html.fromstring(self.url_open(path).content)  # pyright: ignore[reportUnknownMemberType]
