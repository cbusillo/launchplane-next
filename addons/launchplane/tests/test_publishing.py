from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, create_autospec, patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase

import launchplane.git_host as git_host
from launchplane.git_host import GitHostError, NotABuild
from launchplane.instance import DataSet, InstanceState, LaneReading, LaneRoute, LoadedRoute, RouteStatus, RunningInstance, Verdict
from launchplane.judge import Work
from launchplane.product import Product as Description
from launchplane.product import ProductError
from launchplane.record import Asked, Gate, Refused, Stands
from launchplane.secret_boundary import Secrets
from launchplane.test_settings import TestingPolicy
from launchplane.workflow import Publisher

from .. import requests as request_model
from .. import self_move, store
from ..backup_work import ProductionStorage
from ..reports import Product as ProductRecord
from ..requests import LaneRegistration, applied_to_lane, records
from .test_release_reviews import COMMIT, ODOO_DESCRIPTION


class TestPublishing(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        secrets = create_autospec(Secrets, instance=True)
        secrets.secrets_seen.return_value = frozenset()
        self.store = store.RequestStore(self.env.registry, Gate(secrets))
        checks = cast(TestCase, self)
        self.raises = checks.assertRaises
        checks.enterContext(patch.object(self.store, "transaction", return_value=nullcontext(self.env)))
        self.products = records(self.env, ProductRecord)
        self.source = {"repository": "owner/site", "workflow": ".github/workflows/build.yml", "image": "ghcr.io/owner/site"}
        admin = self.env.ref("base.user_admin")
        self.site = self.products.create(
            {
                "name": "site",
                "description": {"publisher": self.source},
                "client_id": admin["partner_id"].id,
                "responsible_id": admin.id,
            }
        )
        self.asked = Asked(product="site", lane="testing", work=Work.MOVE, run=45_278_647_986)
        self.image = self.source["image"] + "@sha256:" + "a" * 64
        self.now = datetime.now(UTC).replace(tzinfo=None)

    def test_applied_testing_settings_follow_commit_order(self) -> None:
        refresh = self.store.admit(Asked(product="site", lane="testing", work=Work.REFRESH), self.env.uid, "older-refresh")
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            deploy = self.store.admit(self.asked, self.env.uid, "newer-deploy")
        model = records(self.env, store.MoveRequest)
        old, new = model.browse(refresh.id), model.browse(deploy.id)
        now = datetime.now(UTC).replace(tzinfo=None)
        new.record_end(
            Stands.DONE,
            {"testing_settings_move": True, "release_verdict": Verdict.COMMITTED, "applied_settings": {"choice": "first"}},
            at=now,
        )
        old.record_end(
            Stands.DONE,
            {"release_verdict": Verdict.COMMITTED, "applied_settings": {"choice": "last"}},
            at=now + timedelta(seconds=1),
        )
        self.assertEqual(applied_to_lane(new), {"choice": "last"})

    def test_a_preview_takes_the_sign_in_testing_runs_and_keeps_it_when_it_wakes(self) -> None:
        provider = {
            "client_id": "testing-app",
            "preview_client_id": "preview-app",
            "auth_endpoint": "https://id.example.test/authorize/",
            "validation_endpoint": "https://id.example.test/userinfo/",
        }
        testing = {
            "parameters": {"feed.mode": ["sandbox"]},
            "endpoints": [{"hostname": "id.example.test", "address": "192.0.2.40"}],
            "sign_in_providers": {"fixture.staff": provider},
        }
        odoo = ODOO_DESCRIPTION["odoo"] | {"testing": testing}
        self.site["description"] = ODOO_DESCRIPTION | {"odoo": odoo}
        sign_in = {"sign_in_provider": "fixture.staff"}
        early = self._preview_request("preview-6")
        self.assertEqual(self._preview_settings(early), {})

        refresh = self.store.admit(Asked(product="site", lane="testing", work=Work.REFRESH), self.env.uid, "refresh")
        records(self.env, store.MoveRequest).browse(refresh.id).record_end(
            Stands.DONE,
            {"release_verdict": Verdict.COMMITTED, "applied_settings": sign_in | {"feed.mode": "sandbox"}},
        )
        opened = self._preview_request("preview-7")
        self.assertEqual(self._preview_settings(opened), sign_in)
        opened.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED})
        opened.flush_recordset(["stands"])
        early.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED})
        early.flush_recordset(["stands"])
        waited, repaired, repeated = (self._preview_request(lane) for lane in ("preview-8", "preview-6", "preview-7"))
        waited["applied_settings"] = {}
        self.assertEqual([self.store.take_testing_sign_in(str(waited.generation)) for _ in range(2)], [True, False])
        self.assertEqual(self._preview_settings(waited), sign_in, "The preview opened without the sign-in of its copy.")
        before = [self.store.product_before_new_sign_in(str(row.generation)) for row in (waited, repaired, repeated)]
        self.assertEqual([product and product.testing_settings for product in before], [None, {}, None])
        for row in (waited, repaired, repeated):
            row.record_end(Stands.CANCELLED, {})
            row.flush_recordset(["stands"])
        waking = self._preview_request("preview-7", Work.END_MAINTENANCE)
        self.assertEqual(self._preview_settings(waking), sign_in)
        self.site["description"] = ODOO_DESCRIPTION
        self.assertEqual(self._preview_settings(waking), {}, "A changed description left the preview stuck.")

    def test_a_preview_opens_with_its_own_sign_in_application(self) -> None:
        provider = self.env["auth.oauth.provider"].create(
            {
                "name": "Fixture staff",
                "body": "Sign in",
                "auth_endpoint": "https://disabled.invalid/",
                "validation_endpoint": "https://disabled.invalid/",
            }
        )
        self.env["ir.model.data"].create(
            {"module": "launchplane", "name": "fixture_staff", "model": "auth.oauth.provider", "res_id": provider.id}
        )
        declared = {
            "client_id": "testing-app",
            "preview_client_id": "preview-app",
            "auth_endpoint": "https://id.example.test/authorize/",
            "validation_endpoint": "https://id.example.test/userinfo/",
        }
        policy = TestingPolicy.model_validate(
            {
                "endpoints": [{"hostname": "id.example.test", "address": "192.0.2.40"}],
                "sign_in_providers": {"launchplane.fixture_staff": declared},
            }
        )
        odoo = Description.model_validate(ODOO_DESCRIPTION).odoo
        if odoo is None:
            self.fail("The preview needs an Odoo product.")
        odoo = odoo.model_copy(update={"testing": policy})
        chosen: dict[str, object] = {"sign_in_provider": "launchplane.fixture_staff"}
        for lane, client in (("testing", "client_id"), ("preview-7", "preview_client_id")):
            script = odoo.apply_testing(chosen, lane)[-1].split("<<'ODOO'\n", 1)[1].rsplit("\nODOO", 1)[0]
            with self.env.cr.savepoint() as copy, patch.object(self.env.cr, "commit", side_effect=self.env.cr.flush):
                exec(script, {"env": self.env})  # noqa: S102 the worker runs this script on the private copy
                self.assertTrue(provider["enabled"])
                self.assertEqual(provider["client_id"], declared[client])
                copy.rollback()

    def _preview_request(self, lane: str, work: Work = Work.MOVE) -> request_model.MoveRequest:
        asked = Asked(product="site", lane=lane, work=work, run=17 if work == Work.MOVE else None)
        description = self.store.description(self.site)
        return self.store.new_request(
            self.env, asked, self.site, description, self.env.uid, self.image, event=True, agent_move=False
        )

    def _preview_settings(self, request: request_model.MoveRequest) -> dict[str, object]:
        return self.store.product_for_move(str(request.generation)).testing_settings

    def test_request_keeps_the_verified_digest_and_replays_before_reading_the_publisher(self) -> None:
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            first = self.store.admit(self.asked, self.env.user["id"], "first")
            another = self.store.admit(self.asked, self.env.user["id"], "another")
            self.assertEqual(first.id, another.id)
            later_run = self.asked.model_copy(update={"run": 45_291_692_474})
            second = self.store.admit(later_run, self.env.user["id"], "second")
        self.assertNotEqual(second.id, first.id)
        self.site.write({"description": {}})
        with patch.object(git_host, "published_build", side_effect=AssertionError("Replay contacted the publisher")):
            self.assertEqual(self.store.admit(self.asked, self.env.user["id"], "first").build, self.image)
            self.assertEqual(self.store.admit(self.asked, self.env.user["id"], "another").run, self.asked.run)
            with self.raises(Refused):
                self.store.admit(later_run, self.env.user["id"], "first")
            literal = self.store.admit(
                self.asked.model_copy(update={"run": None, "build": self.image}), self.env.user["id"], "literal"
            )
        self.assertNotEqual(literal.id, second.id)
        self.assertIsNone(literal.run)
        kept = self.store.read(first.id)
        self.assertIsNotNone(kept)
        if kept is not None:
            self.assertEqual((kept.run, kept.build, kept.replaced_by), (self.asked.run, self.image, second.id))

    def test_release_intent_is_part_of_the_testing_request_and_its_idempotency_key(self) -> None:
        intent = self.asked.model_copy(update={"release_changes": "New layout", "release_asked_by_id": self.env.uid})
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            ordinary = self.store.admit(self.asked, self.env.uid, "ordinary")
            self._testing_moves().record_end(Stands.DONE)
            requested = self.store.admit(intent, self.env.uid, "release")
            replay = self.store.admit(intent, self.env.uid, "release")
        self.assertNotEqual(requested.id, ordinary.id)
        self.assertEqual(replay.id, requested.id)
        self.assertEqual(replay.release_changes, intent.release_changes)
        self.assertEqual(replay.release_asked_by_id, intent.release_asked_by_id)
        with self.raises(Refused):
            self.store.admit(intent.model_copy(update={"release_changes": "Different summary"}), self.env.uid, "release")
        with self.raises(Refused):
            self.store.admit(self.asked, self.env.uid, "release")

    def test_verification_failure_or_changed_publisher_leaves_the_lane_queue_alone(self) -> None:
        with self.raises(NotABuild):
            self.store.admit(self.asked.model_copy(update={"build": self.image, "run": None}), self.env.user["id"], "literal")
        with patch.object(git_host, "published_build", side_effect=GitHostError("Publisher unavailable")), self.raises(GitHostError):
            self.store.admit(self.asked, self.env.user["id"], "unread")

        def replace_publisher(*_args: object) -> git_host.VerifiedBuild:
            self.site.write({"description": {"publisher": self.source | {"workflow": ".github/workflows/replacement.yml"}}})
            return git_host.VerifiedBuild(self.image, COMMIT)

        with patch.object(git_host, "published_build", replace_publisher), self.raises(Refused):
            self.store.admit(self.asked, self.env.user["id"], "changed")
        self.assertEqual(self.env["launchplane.request"].search_count([("product", "=", self.asked.product)]), 0)

    def test_a_product_default_only_sizes_new_lanes_and_a_request_keeps_its_chosen_size(self) -> None:
        size = {"cpu_millis": 500, "memory_mib": 256}
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            old = self.store.admit(self.asked, self.env.user["id"], "old")
            self.site.write({"description": {"publisher": self.source, "sizing": size}})
            preview = self.store.admit(self.asked.model_copy(update={"lane": "preview-7"}), self.env.user["id"], "preview")
        self.store.set_settings("site", "preview-7", {"sizing": None})
        self.assertIsNone(self.store.product_for_move(old.generation).sizing)
        picked = self.store.product_for_move(preview.generation).sizing
        self.assertEqual(picked.model_dump() if picked else None, size)

    def test_whatever_starts_a_build_later_finds_the_commit_it_was_verified_with(self) -> None:
        other, literal = "ghcr.io/owner/site@sha256:" + "b" * 64, "bed@sha256:" + "a" * 64
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            self.store.admit(self.asked, self.env.user["id"], "testing")
        self.event_move("preview-7", run=8, build=other, commit="d" * 40)
        self.event_move("preview-8", run=9, build=self.image, commit="e" * 40)
        bed, production = Mock(), Mock()
        self_move.BedLanes(bed, Mock(), self.store)
        attached = Mock(connect=Mock(return_value=production))
        with ProductionStorage(attached).open(bed) as host:
            self.assertEqual([host.commit_of(build) for build in (self.image, other, literal)], [COMMIT, "d" * 40, None])

    def test_a_verified_run_cannot_enqueue_against_a_replacement_registration(self) -> None:
        def replace_registration(*_args: object) -> git_host.VerifiedBuild:
            self.site.unlink()
            admin = self.env.ref("base.user_admin")
            self.products.create(
                {
                    "name": "site",
                    "client_id": admin["partner_id"].id,
                    "responsible_id": admin.id,
                    "description": {"publisher": self.source},
                }
            )
            return git_host.VerifiedBuild(self.image, COMMIT)

        with patch.object(git_host, "published_build", replace_registration), self.raises(Refused):
            self.store.admit(self.asked, self.env.user["id"], "replaced-during-verification")
        self.assertEqual(self.env["launchplane.request"].search_count([("product", "=", "site")]), 0)

    def test_the_registered_product_owns_its_kind_and_rejects_invalid_descriptions(self) -> None:
        with self.raises(ProductError):
            self.store.product("unregistered")
        with self.raises(ValidationError):
            self.site.write({"description": []})
        with self.raises(ValidationError):
            self.site.write({"description": {"publisher": self.source | {"repository": "missing-owner"}}})
        self.assertEqual(self.store.product("site").publisher, Publisher(**self.source))
        odoo = self.source | {
            "addons_path": ["/opt/project/addons"],
            "modules": ["base"],
            "attachment": "fixture",
            "sha256": "0" * 64,
        }
        with self.raises(ValidationError):
            self.site.write({"description": {"odoo": odoo}})
        self.site.write({"description": {"database": {"image": "postgres"}, "odoo": odoo}})
        self.assertIsNotNone(self.store.product("site").odoo)

    def event_move(
        self,
        lane: str,
        *,
        run: int | None = None,
        work: Work = Work.MOVE,
        observed: LaneReading | None = None,
        build: str | None = None,
        commit: str | None = None,
    ) -> store.Request:
        from launchplane.git_host import Publication

        source = Publisher(**self.source)
        publication = Publication(run or 7, 1, build or self.image, commit) if work is Work.MOVE else None
        asked = Asked(product="site", lane=lane, work=work, run=publication.run if publication else None)
        reading = observed or (self._serving("older") if lane == "testing" else LaneReading("site", lane, LaneRoute(None, None)))
        return self.store.keep(
            asked,
            self.env.uid,
            None,
            publication.build if publication else None,
            source,
            self.site.ids[0],
            event=store.EventAdmission(publication, lambda: reading),
            commit=commit,
        )

    @staticmethod
    def _serving(build: str, generation: str = "older") -> LaneReading:
        running = RunningInstance(
            product="site",
            lane="testing",
            build=build,
            container="tested",
            state=InstanceState.RUNNING,
            networks=(),
            generation=generation,
        )
        return LaneReading("site", "testing", LaneRoute(LoadedRoute("tested", RouteStatus.ENABLED), None), (running,))

    def test_source_events_cannot_act_on_a_production_or_arbitrary_lane(self) -> None:
        for lane in ("production", "preview", "preview-0", "anything"):
            with self.raises(Refused):
                self.event_move(lane)
        with self.raises(Refused):
            self.event_move("testing", work=Work.RETIRE)
        asked = Asked(product="site", lane="preview-1", work=Work.RETIRE, delete_data_set="kept")
        observed = LaneReading("site", asked.lane, LaneRoute(None, None))
        with self.raises(Refused):
            self.store.keep(
                asked,
                self.env.uid,
                None,
                None,
                Publisher(**self.source),
                self.site.ids[0],
                event=store.EventAdmission(None, lambda: observed),
            )
        self.assertEqual(self.env["launchplane.request"].search_count([("product", "=", "site")]), 0)

    def test_testing_source_event_reads_the_host_before_locking_review_or_lane(self) -> None:
        from launchplane.git_host import Publication

        def locks() -> object:
            cursor = self.env.cr
            cursor.execute(  # pyright: ignore[reportUnknownMemberType]
                """
                SELECT locktype, mode, classid, objid FROM pg_locks
                WHERE pid = pg_backend_pid() AND locktype = 'advisory'
                ORDER BY locktype, mode, classid, objid
                """
            )
            return cursor.fetchall()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

        before = locks()

        def read_lane() -> LaneReading:
            self.assertEqual(locks(), before)
            return self._serving("older")

        publication = Publication(7, 1, self.image)
        asked = self.asked.model_copy(update={"run": publication.run})
        admitted = self.store.keep(
            asked,
            self.env.uid,
            None,
            self.image,
            Publisher(**self.source),
            self.site.ids[0],
            event=store.EventAdmission(publication, read_lane),
        )
        self.assertEqual(admitted.build, self.image)

    def test_source_move_waits_for_the_tester_and_does_not_replace_an_agents_move(self) -> None:
        store.set_testing_hold(self.env, self.site, True)
        with self.raises(Refused):
            self.event_move("testing")
        store.set_testing_hold(self.env, self.site, False)
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            agent = self.store.admit(self.asked, self.env.uid, "agent", agent=True)
        with self.raises(Refused):
            self.event_move("testing")
        self.assertEqual(records(self.env, store.MoveRequest).browse(agent.id).stands, "waiting")

    def test_source_event_retries_after_an_attempt_completes_during_the_host_read(self) -> None:
        from launchplane.git_host import Publication

        earlier = self.event_move("testing", run=6)
        taken = self.store.take_up(earlier.id)
        if taken is None:
            raise AssertionError("The earlier testing move did not start.")
        attempt = taken.attempt

        def read_lane() -> LaneReading:
            self.assertTrue(self.store.end(attempt, store.Stands.DONE, {"build": self.image}, None))
            return self._serving("older")

        publication = Publication(7, 1, self.image)
        asked = self.asked.model_copy(update={"run": publication.run})
        with self.raises(Refused):
            self.store.keep(
                asked,
                self.env.uid,
                None,
                self.image,
                Publisher(**self.source),
                self.site.ids[0],
                event=store.EventAdmission(publication, read_lane),
            )
        self.assertEqual(self.event_move("testing", run=7).run, 7)

    def test_a_source_testing_move_waits_if_staff_hold_testing_after_admission(self) -> None:
        request = self.event_move("testing")
        store.set_testing_hold(self.env, self.site, True)
        self.assertIsNone(self.store.take_up(request.id))
        waiting = records(self.env, store.MoveRequest).browse(request.id)
        self.assertEqual(waiting.waiting_for, "Tester")
        self.assertFalse(waiting["attempt_ids"])
        store.set_testing_hold(self.env, self.site, False)
        waiting.retry_at = False
        self.assertIsNotNone(self.store.take_up(request.id))

    def test_source_event_does_not_read_an_unreachable_host_while_testing_is_held(self) -> None:
        from launchplane.git_host import Publication

        store.set_testing_hold(self.env, self.site, True)
        publication = Publication(7, 1, self.image)
        asked = self.asked.model_copy(update={"run": publication.run})

        def unread() -> LaneReading:
            raise AssertionError("The host was read while staff held testing.")

        with self.raises(Refused):
            self.store.keep(
                asked,
                self.env.uid,
                None,
                self.image,
                Publisher(**self.source),
                self.site.ids[0],
                event=store.EventAdmission(publication, unread),
            )

    def test_a_bot_gets_no_preview_from_a_source_event_and_testing_still_moves(self) -> None:
        self.site["description"] = {"publisher": self.source, "single_instance": True, "port": 8787, "health_path": "/health"}
        with cast(TestCase, self).assertRaisesRegex(Refused, "testing lane and a production lane only"):
            self.event_move("preview-7")
        self.assertIsNotNone(self.store.take_up(self.event_move("testing").id))

    def test_source_replay_and_retirement_allow_the_same_build_after_reopening(self) -> None:
        from ..requests import MoveRequest

        first = self.event_move("preview-7")
        self.assertEqual(self.event_move("preview-7").id, first.id)
        self.assertEqual(first.asked_by, store.EVENT_ACTOR)
        self.assertIsNone(first.asked_by_id)
        retired = self.event_move("preview-7", work=Work.RETIRE)
        self.assertEqual(self.event_move("preview-7", work=Work.RETIRE).id, retired.id)
        records(self.env, MoveRequest).browse(retired.id).write({"stands": "done"})
        reopened = self.event_move("preview-7")
        self.assertNotEqual(reopened.id, first.id)
        self.assertEqual(self.event_move("preview-7").id, reopened.id)

    def test_source_wake_repairs_a_lost_preview_even_after_the_same_move_finished(self) -> None:
        from ..requests import MoveRequest

        first = self.event_move("preview-7")
        records(self.env, MoveRequest).browse(first.id).write({"stands": "done"})
        missing = LaneReading(first.product, first.lane, LaneRoute(LoadedRoute("gone", RouteStatus.ENABLED), None))
        repaired = self.event_move(first.lane, observed=missing)
        self.assertNotEqual(repaired.id, first.id)
        self.assertEqual(self.event_move(first.lane, observed=missing).id, repaired.id)

    def test_source_wake_moves_back_to_the_newest_verified_build_even_if_it_served_before(self) -> None:
        from ..requests import MoveRequest

        first = self.event_move("preview-7")
        records(self.env, MoveRequest).browse(first.id).write({"stands": "done"})
        later = self.event_move(first.lane, run=8, build=self.image[:-64] + "b" * 64)
        records(self.env, MoveRequest).browse(later.id).write({"stands": "done"})
        container = RunningInstance(
            product=first.product,
            lane=first.lane,
            build=later.build,
            container="web",
            state=InstanceState.RUNNING,
            networks=(),
            generation=later.generation,
        )
        observed = LaneReading(first.product, first.lane, LaneRoute(LoadedRoute("web", RouteStatus.ENABLED), None), (container,))
        moved = self.event_move(first.lane, observed=observed)
        self.assertNotEqual(moved.id, first.id)
        self.assertEqual(moved.build, first.build)
        records(self.env, MoveRequest).browse(moved.id).write({"stands": "done"})
        serving = container.model_copy(update={"build": self.image, "generation": moved.generation})
        with self.raises(store.EventUnchanged):
            self.event_move(first.lane, observed=LaneReading(first.product, first.lane, observed.route, (serving,)))

    def test_source_wake_does_not_leave_an_obsolete_move_queued_behind_the_current_build(self) -> None:
        from ..requests import MoveRequest

        first = self.event_move("preview-7")
        records(self.env, MoveRequest).browse(first.id).write({"stands": "working"})
        obsolete = self.event_move(first.lane, run=8, build=self.image[:-64] + "b" * 64)
        current = self.event_move(first.lane)
        self.assertEqual(current.build, first.build)
        self.assertEqual(records(self.env, MoveRequest).browse(obsolete.id).stands, "replaced")
        self.assertIsNone(self.store.take_up(obsolete.id))
        self.assertEqual(self.event_move(first.lane).id, current.id)

    def test_reopening_an_unpublished_change_cancels_queued_retirement_before_admission(self) -> None:
        from threading import Event
        from unittest.mock import MagicMock

        from launchplane.git_host import PreviewChange, PreviewChanges, Publication

        from .. import event_intake
        from ..requests import MoveRequest

        first = self.event_move("preview-7")
        records(self.env, MoveRequest).browse(first.id).write({"stands": "working"})
        retired = self.event_move(first.lane, work=Work.RETIRE)
        git = MagicMock()
        git.source = Publisher(**self.source)
        git.previews.return_value = PreviewChanges([PreviewChange(7, "head", True)], set(), set())
        git.publication.return_value = None
        wake = event_intake.Wake(self.source["repository"], 1, "wake")
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "reader", return_value=nullcontext(MagicMock())),
            patch.object(event_intake, "EventSource", return_value=git),
            patch.object(event_intake, "admit_event") as admit,
        ):
            self.assertFalse(event_intake.reconcile(self.env.registry, wake, Event()))
            admit.assert_not_called()
            self.assertEqual(records(self.env, MoveRequest).browse(retired.id).stands, "cancelled")
            self.assertIsNone(self.store.take_up(retired.id))
            git.publication.return_value = Publication(9, 1, self.image)
            self.assertFalse(event_intake.reconcile(self.env.registry, wake, Event()))
            admit.assert_called_once()
        moved = self.event_move(first.lane, run=9)
        self.assertNotEqual(moved.id, retired.id)
        self.assertEqual(moved.stands, "waiting")

    def test_only_a_closed_pull_request_deletes_its_previews_data(self) -> None:
        self.event_move("preview-7")
        closed = self.event_move("preview-7", work=Work.RETIRE)
        asked = self.store.admit(Asked(product="site", lane="preview-8", work=Work.RETIRE), self.env.uid, "asked-retire")
        self.assertTrue(self.store.is_closed_preview(closed.generation))
        self.assertFalse(self.store.is_closed_preview(asked.generation))

    def test_reopening_leaves_a_human_retirement_alone(self) -> None:
        asked = Asked(product="site", lane="preview-7", work=Work.RETIRE)
        retired = self.store.admit(asked, self.env.uid, "human-retire")
        store.reopen_preview(self.env, asked.product, self.site.ids[0], Publisher(**self.source), asked.lane)
        self.assertEqual(records(self.env, store.MoveRequest).browse(retired.id).stands, "waiting")
        with self.raises(Refused):
            self.event_move(asked.lane)

    def test_a_build_that_failed_on_a_preview_is_sent_again_only_when_it_is_new_or_the_change_reopened(self) -> None:
        requests = records(self.env, store.MoveRequest)
        failed = requests.browse(self.event_move("preview-7").id)
        failed.record_end(Stands.FAILED, {"release_verdict": "none"})
        slept = {"product_id": self.site.id, "product": "site", "lane": "preview-7", "stands": Stands.DONE}
        requests.create(slept | {"work": Work.BEGIN_MAINTENANCE})
        with self.raises(store.EventUnchanged):
            self.event_move("preview-7")
        published_again = requests.browse(self.event_move("preview-7", run=8).id)
        self.assertEqual(published_again.build, failed.build)
        published_again.record_end(Stands.FAILED, {"release_verdict": "none"})
        retired = requests.create(slept | {"work": Work.RETIRE, "stands": Stands.FAILED})
        with self.raises(store.EventUnchanged):
            self.event_move("preview-7", run=8)
        retired.stands = Stands.DONE
        self.assertEqual(self.event_move("preview-7", run=8).stands, "waiting")

    def test_someone_who_asks_after_a_failure_gets_one_more_try_even_if_the_preview_slept_since(self) -> None:
        from ..client_asks import ClientAsk, ended_start

        requests = records(self.env, store.MoveRequest)
        requests.browse(self.event_move("preview-7").id).record_end(Stands.FAILED, {"release_verdict": "none"})
        place = {"product_id": self.site.id, "product": "site", "lane": "preview-7", "stands": Stands.DONE}
        requests.create(place | {"work": Work.BEGIN_MAINTENANCE})
        ask = records(self.env, ClientAsk).create(
            [
                {
                    "product_id": self.site.id,
                    "change": 7,
                    "head": "head",
                    "client_id": self.env.user["partner_id"].id,
                    "actor_id": self.env.uid,
                    "ended_request": ended_start(self.env, self.site, 7),
                    "reason": "Starting",
                }
            ]
        )
        again = requests.browse(self.event_move("preview-7").id)
        self.assertEqual(again.stands, "waiting")
        again.record_end(Stands.FAILED, {"release_verdict": "none"})
        with self.raises(store.EventUnchanged):
            self.event_move("preview-7")
        ask.write({"ended_request": again.id, "stopped": True})
        with self.raises(store.EventUnchanged):
            self.event_move("preview-7")

    def test_an_open_cancelled_preview_is_still_checked_for_closure_without_restarting_the_same_publication(self) -> None:
        first = self.event_move("preview-1")
        self.store.cancel(first.id, self.env.uid)
        self.assertIn(first.lane, store.reserved_previews(self.env, self.site.ids[0]))
        with self.raises(store.EventUnchanged):
            self.event_move(first.lane)
        self.assertEqual(self.event_move(first.lane, run=8).run, 8)

    def test_every_open_change_gets_a_preview_whatever_failed_on_the_others(self) -> None:
        from threading import Event
        from unittest.mock import MagicMock

        from .. import event_intake

        numbers = range(1, 8)
        for number in numbers:
            move = self.event_move(f"preview-{number}")
            records(self.env, store.MoveRequest).browse(move.id).record_end(Stands.FAILED, {"release_verdict": "none"})
        git = MagicMock()
        git.source = Publisher(**self.source)
        opened = [git_host.PreviewChange(number, "head", True) for number in (*numbers, 100)]
        git.previews.return_value = git_host.PreviewChanges(opened, set(), set())
        git.publication.return_value = git_host.Publication(7, 1, self.image)
        admitted: list[str] = []

        def deliver(_registry: object, _product: str, _owner: int, _source: Publisher, lane: str, _build: object) -> None:
            admitted.append(self.event_move(lane).lane)

        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "reader", return_value=nullcontext(MagicMock())),
            patch.object(event_intake, "EventSource", return_value=git),
            patch.object(event_intake, "admit_event", side_effect=deliver),
        ):
            reason = event_intake.reconcile(self.env.registry, event_intake.Wake(self.source["repository"], 1, "wake"), Event())
        self.assertFalse(reason)
        self.assertEqual(admitted, ["preview-100"])

    def test_a_preview_nobody_remembers_is_found_on_its_server_and_removed_once_its_change_closed(self) -> None:
        from threading import Event
        from unittest.mock import MagicMock

        from launchplane.docker_answers import ContainerHostError

        from .. import event_intake
        from ..hosts import default_host_record

        self.event_move("preview-5")
        server = default_host_record(self.env).id
        holds, silent = MagicMock(id=server), MagicMock(id=0)
        holds.connect.return_value.previews_of.return_value = {5, 41, 42}
        silent.connect.side_effect = ContainerHostError("Fixture")
        git = MagicMock()
        git.source = Publisher(**self.source)
        wake = event_intake.Wake(self.source["repository"], 1, "wake")
        lanes = fields.Domain([("product_id", "=", self.site.id), ("name", "=like", "preview-4_")])
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "reader", return_value=nullcontext(MagicMock())),
            patch.object(event_intake, "EventSource", return_value=git),
            patch.object(event_intake, "waiting_hosts", return_value=[silent, holds]),
            patch.object(event_intake, "admit_event") as admit,
        ):
            git.previews.side_effect = GitHostError("GitHub does not answer.")
            self.assertTrue(event_intake.reconcile(self.env.registry, wake, Event()))
            self.assertFalse(records(self.env, LaneRegistration).search(lanes))
            admit.assert_not_called()
            git.previews.side_effect = None
            git.previews.return_value = git_host.PreviewChanges([], {41}, {42})
            event_intake.reconcile(self.env.registry, wake, Event())
        git.previews.assert_called_with({5, 41, 42})
        self.assertEqual([call.args[-2:] for call in admit.call_args_list], [("preview-41", None)])
        found = records(self.env, LaneRegistration).search(lanes)
        self.assertEqual((found.name, found["host_id"].id), ("preview-41", server))

    def test_data_left_without_its_preview_is_asked_to_go_once(self) -> None:
        asked = Asked(product="site", lane="preview-41", work=Work.RETIRE)
        nothing = LaneReading("site", asked.lane, LaneRoute(None, None))
        requests = records(self.env, store.MoveRequest)
        with self.raises(store.EventUnchanged):
            store.check_event(self.env, self.site, asked, None, nothing, requests.browse())
        left = DataSet(product="site", lane=asked.lane, data_set="d1", networks=(), volumes=("d1",), databases=())
        holding = replace(nothing, data_sets=(left,))
        store.check_event(self.env, self.site, asked, None, holding, requests.browse())
        place = {"product_id": self.site.id, "product": "site", "lane": asked.lane, "work": Work.RETIRE, "stands": Stands.DONE}
        requests.create(place | {"host_id": self.site["host_id"].id, "asked_by": store.EVENT_ACTOR})
        with self.raises(store.EventUnchanged):
            store.check_event(self.env, self.site, asked, None, holding, requests.browse())

    def test_repository_wake_reconciles_all_open_or_registered_previews(self) -> None:
        from threading import Event
        from unittest.mock import MagicMock

        from launchplane.git_host import PreviewChange, PreviewChanges, Publication

        from .. import event_intake

        self.event_move("preview-5")
        client = MagicMock()
        git = MagicMock()
        git.source = Publisher(**self.source)
        publication = Publication(9, 1, self.image)
        git.previews.return_value = PreviewChanges(
            [PreviewChange(6, "expired", True), PreviewChange(7, "head", True), PreviewChange(8, "fork", False)],
            {5},
            set(),
        )
        git.publication.side_effect = [GitHostError("Expired artifact"), publication]
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "reader", return_value=nullcontext(client)),
            patch.object(event_intake, "EventSource", return_value=git),
            patch.object(event_intake, "admit_event") as admit,
        ):
            reason = event_intake.reconcile(self.env.registry, event_intake.Wake(self.source["repository"], 1, "wake"), Event())
        self.assertIn("preview-6", reason)
        git.previews.assert_called_once_with({5})
        self.assertEqual(
            [(call.args[-2], call.args[-1]) for call in admit.call_args_list],
            [("preview-5", None), ("preview-7", publication)],
        )
        git.previews.side_effect = GitHostError("Preview list unavailable")
        with patch.object(event_intake, "admit_event") as admit:
            retry = event_intake.reconcile_publications(self.env.registry, git, "site", self.site.ids[0], {5}, Event())
        self.assertTrue(retry)
        self.assertNotEqual(retry, event_intake.SLEEPING_PREVIEW)
        admit.assert_not_called()
        git.previews.side_effect = None
        git.previews.return_value = PreviewChanges([], {5, 6}, set())
        with patch.object(event_intake, "admit_event", side_effect=[OSError(), None]) as admit:
            retry = event_intake.reconcile_publications(self.env.registry, git, "site", self.site.ids[0], {5}, Event())
        self.assertTrue(retry)
        self.assertEqual([call.args[-2] for call in admit.call_args_list], ["preview-5", "preview-6"])

    def _follow(self, newest: git_host.Update | None, observed: LaneReading | None = None) -> None:
        from .. import event_intake

        def deliver(_registry: object, _name: str, _number: int, _source: Publisher, lane: str, build: git_host.Update) -> None:
            self.event_move(lane, run=build.run, build=build.build, observed=observed)

        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "has_reader", return_value=True),
            patch.object(git_host, "newest_update", return_value=newest),
            patch.object(event_intake, "admit_event", side_effect=deliver),
        ):
            event_intake.follow_main(self.env.registry, self.site.ids[0])

    def _testing_moves(self) -> store.MoveRequest:
        return records(self.env, store.MoveRequest).search([("product_id", "=", self.site.id), ("lane", "=", "testing")], order="id")

    def test_testing_gets_the_newest_build_whenever_it_runs_another(self) -> None:
        newest = git_host.Update(7, self.image)
        self._follow(None)
        self._follow(newest, LaneReading("site", "testing", LaneRoute(None, None)))
        self.assertFalse(self._testing_moves())
        self._follow(newest)
        self._follow(newest)
        moved = self._testing_moves().ensure_one()
        self.assertEqual((moved.build, moved["asked_by_id"].id), (self.image, False))
        moved.record_end(Stands.DONE)
        self._follow(newest, self._serving(self.image, str(moved.generation)))
        self.assertEqual(self._testing_moves(), moved)
        self._follow(newest)
        self.assertEqual(self._testing_moves()[-1:].build, self.image)
        self.assertEqual(len(self._testing_moves()), 2)

    def test_a_refreshed_testing_copy_is_not_moved_to_the_build_it_already_runs(self) -> None:
        refresh = self.store.admit(Asked(product="site", lane="testing", work=Work.REFRESH), self.env.uid, "refresh")
        row = self._testing_moves().ensure_one()
        row.record_end(Stands.DONE)
        self._follow(git_host.Update(7, self.image), self._serving(self.image, refresh.generation))
        self.assertEqual(self._testing_moves(), row)

    def test_a_build_that_failed_or_was_stopped_is_not_sent_again_but_the_next_one_is(self) -> None:
        for run, ended in enumerate((Stands.FAILED, Stands.CANCELLED), 7):
            build = git_host.Update(run, self.image[:-64] + str(run) * 64)
            self._follow(build)
            moved = self._testing_moves()[-1:]
            self.assertEqual(moved.build, build.build)
            if ended == Stands.CANCELLED:
                moved.write({"stands": "working", "cancel_asked_at": datetime.now(UTC).replace(tzinfo=None)})
                self._follow(build)
                self.assertEqual(self._testing_moves()[-1:], moved)
            moved.record_end(ended)
            self._follow(build)
            self.assertEqual(self._testing_moves()[-1:], moved)

    def test_a_release_asked_for_too_early_keeps_the_move_it_needs_and_a_refused_one_is_no_failed_move(self) -> None:
        run = self.asked.run
        if run is None:
            self.fail("The fixture request names no run.")
        build = git_host.Update(run, self.image)
        early = self.asked.model_copy(update={"release_changes": "Larger text"})
        self._follow(build)
        moving = self._testing_moves().ensure_one()
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            with self.raises(Refused):
                self.store.admit(early, self.env.uid, "early")
            self.assertEqual(moving.stands, "waiting")
            moving.record_end(Stands.REPLACED)
            refused = self.store.admit(early, self.env.uid, "refused")
        self._testing_moves()[-1:].record_end(Stands.FAILED)
        self._follow(build)
        latest = self._testing_moves()[-1:]
        self.assertNotEqual(latest.id, refused.id)
        self.assertEqual((latest.build, latest.stands), (self.image, "waiting"))

    def test_a_persons_request_for_a_build_already_on_its_way_is_never_replaced_by_the_next_build(self) -> None:
        run = self.asked.run
        if run is None:
            self.fail("The fixture request names no run.")
        self._follow(git_host.Update(run, self.image))
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(self.image, COMMIT)):
            asked = self.store.admit(self.asked, self.env.uid, "same-build")
        newer = git_host.Update(run + 1, self.image[:-64] + "b" * 64)
        with self.raises(Refused):
            self._follow(newer)
        row = records(self.env, store.MoveRequest).browse(asked.id)
        self.assertEqual((row.stands, row["asked_by_id"].id), ("waiting", self.env.uid))
        row.record_end(Stands.DONE)
        self._follow(newer)
        self.assertEqual(self._testing_moves()[-1:].build, newer.build)

    def test_a_new_build_leaves_a_waiting_refresh_and_held_testing_alone(self) -> None:
        refresh = self.store.admit(Asked(product="site", lane="testing", work=Work.REFRESH), self.env.uid, "refresh")
        with self.raises(Refused):
            self._follow(git_host.Update(7, self.image))
        waiting = self._testing_moves().ensure_one()
        self.assertEqual((waiting.id, waiting.stands), (refresh.id, "waiting"))
        waiting.record_end(Stands.DONE)
        store.set_testing_hold(self.env, self.site, True)
        with self.raises(Refused):
            self._follow(git_host.Update(7, self.image))
        self.assertEqual(self._testing_moves(), waiting)

    def _switch(self, lane: str, build: str, **values: object) -> store.MoveRequest:
        row = records(self.env, store.MoveRequest).create(
            {"product": "site", "product_id": self.site.id, "lane": lane, "work": Work.MOVE, "build": build} | values
        )
        self.now += timedelta(minutes=1)
        row.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED}, at=self.now)
        return row

    def _checks(self) -> store.MoveRequest:
        self.store.check_newest("site", self.site.ids[0])
        return self._testing_moves().filtered(lambda row: row.work == Work.CHECK)

    def _start_checking(self) -> tuple[str, str]:
        self.now = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        self.site.sudo().description = ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"image": self.source["image"]}}
        live, newer = (self.image[:-64] + letter * 64 for letter in "bc")
        self._switch("testing", live)
        self.assertFalse(self._checks(), "There is no live data before the first release.")
        self._switch("production", live)
        self.assertFalse(self._checks(), "The live version needs no check.")
        return live, newer

    def test_each_version_is_checked_once_and_again_only_when_production_changes(self) -> None:
        live, newer = self._start_checking()
        self._switch("testing", newer)
        check = self._checks().ensure_one()
        self.assertEqual((check.build, check["asked_by_id"].id, check.agent_move), (newer, False, True))
        self.assertEqual(self._checks(), check, "A check under way is enough.")
        for ended in (Stands.DONE, Stands.FAILED, Stands.CANCELLED):
            check.record_end(ended, {"cancel_asked_by_id": self.env.uid})
            self.assertEqual(self._checks(), check, f"A {ended} check was repeated.")
        self.now = datetime.now(UTC).replace(tzinfo=None)
        self._switch("production", live)
        self.assertEqual(self._checks().mapped("build"), [newer, newer])

    def test_only_the_newest_of_several_versions_is_checked(self) -> None:
        _live, first = self._start_checking()
        self._switch("testing", first)
        older = self._checks().ensure_one()
        older.stands = "working"
        newest = self.image[:-64] + "d" * 64
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(newest, COMMIT)):
            moving = self.store.admit(self.asked, self.env.uid, "newest")
        self.assertTrue(older.cancel_asked_at, "A newer version waits for a check nobody needs.")
        older.write({"stands": "waiting", "cancel_asked_at": False})
        self.assertEqual(self.store.next_up()[0].id, moving.id)
        moved = records(self.env, store.MoveRequest).browse(moving.id)
        self.now += timedelta(minutes=1)
        moved.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED}, at=self.now)
        self.assertIsNone(self.store.take_up(older.ids[0]))
        self.assertEqual((older.stands, older["replaced_by_id"]), (Stands.REPLACED, moved))
        self.assertEqual(self._checks()[-1:].build, newest)

    def test_a_check_under_way_never_deploys_the_same_version_again(self) -> None:
        _live, version = self._start_checking()
        moved = self._switch("testing", version)
        check = self._checks().ensure_one()
        for state in ("waiting", "working"):
            check.stands = state
            self._follow(git_host.Update(9, version), self._serving(version, str(moved.generation)))
            self.assertEqual(self._testing_moves()[-1:], check)

    def test_a_persons_refresh_goes_before_a_check_unless_it_waits(self) -> None:
        _live, version = self._start_checking()
        self._switch("testing", version)
        refresh = self.store.admit(Asked(product="site", lane="testing", work=Work.REFRESH), self.env.uid, "refresh")
        check = self._checks().ensure_one()
        self.assertEqual(self.store.next_up()[0].id, refresh.id)
        records(self.env, store.MoveRequest).browse(refresh.id).retry_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(
            minutes=1
        )
        self.assertEqual(self.store.next_up()[0].id, check.id, "A refresh that waits holds up the check.")

    def _cut_off(self, lane: str, *, times: int, ago: timedelta) -> store.MoveRequest:
        request = records(self.env, store.MoveRequest).create(
            {
                "product": "site",
                "product_id": self.site.id,
                "lane": lane,
                "work": Work.MOVE,
                "build": self.image,
                "stands": Stands.WORKING,
            }
        )
        for number in range(times, 0, -1):
            attempt = records(self.env, store.AttemptRecord).create(
                {"request_id": request.id, "ended": "interrupted" if number > 1 else False}
            )
            self._began(attempt, ago)
        return request

    def _began(self, attempt: store.AttemptRecord, ago: timedelta) -> None:
        attempt.flush_recordset()
        self.env.cr.execute("UPDATE launchplane_attempt SET create_date = %s WHERE id = %s", [self.now - ago, attempt.id])  # pyright: ignore[reportUnknownMemberType]
        attempt.invalidate_recordset(["create_date"])

    def _taken_next(self) -> list[int]:
        return [request.id for request in self.store.next_up()]

    def test_a_request_that_keeps_crashing_the_worker_leaves_time_for_the_others(self) -> None:
        crashing = self._cut_off("preview-1", times=2, ago=timedelta(seconds=5))
        ordinary = self._cut_off("preview-2", times=1, ago=timedelta(seconds=5))
        self.assertEqual(self._taken_next(), [crashing.id, ordinary.id], "A crash or two is retried at once.")
        self.assertIsNotNone(self.store.take_up(crashing.ids[0]))
        self.assertEqual(self._taken_next(), [ordinary.id])
        self.assertIsNone(self.store.take_up(crashing.ids[0]))
        self._began(crashing["attempt_ids"][-1:], store.CRASH_PAUSE)
        self.assertIsNotNone(self.store.take_up(crashing.ids[0]))
        self._began(crashing["attempt_ids"][-1:], store.CRASH_PAUSE)
        self.assertIsNone(self.store.take_up(crashing.ids[0]), "Each crash in a row makes the pause longer.")
        self._began(crashing["attempt_ids"][-1:], 2 * store.CRASH_PAUSE)
        self.assertIsNotNone(self.store.take_up(crashing.ids[0]))

    def test_a_request_caught_in_anothers_crashes_gets_a_turn_without_it(self) -> None:
        first = self._cut_off("preview-1", times=3, ago=timedelta(minutes=3))
        second = self._cut_off("preview-2", times=3, ago=timedelta(seconds=90))
        self.assertEqual(self._taken_next(), [first.id])
        self.assertIsNotNone(self.store.take_up(first.ids[0]))
        self.assertFalse(self._taken_next())
        self._began(first["attempt_ids"][-1:], store.CRASH_PAUSE)
        self.assertEqual(self._taken_next(), [second.id])

    def test_a_crashing_request_that_nobody_can_take_does_not_hold_back_the_next(self) -> None:
        stuck = self._cut_off("preview-1", times=3, ago=timedelta(minutes=3))
        waiting = self._cut_off("preview-2", times=3, ago=store.CRASH_PAUSE)
        self.assertEqual(self._taken_next(), [stuck.id])
        self._began(waiting["attempt_ids"][-1:], 2 * store.CRASH_PAUSE)
        self.assertEqual(self._taken_next(), [stuck.id, waiting.id])

    def test_a_request_that_keeps_crashing_the_worker_says_so(self) -> None:
        crashing = self._cut_off("preview-1", times=3, ago=timedelta(minutes=3))
        with patch.object(request_model, "executor_running", return_value=True):
            self.assertEqual((crashing.wait_reason, crashing.next_actor), (request_model.KEEPS_CRASHING, "Control administrator"))

    def test_a_request_that_cannot_be_read_is_passed_over(self) -> None:
        unreadable = self._cut_off("preview-1", times=1, ago=store.CRASH_PAUSE)
        readable = self._cut_off("preview-2", times=1, ago=store.CRASH_PAUSE)
        unreadable.flush_recordset()
        self.env.cr.execute("UPDATE launchplane_request SET work = 'work of a later version' WHERE id = %s", [unreadable.id])  # pyright: ignore[reportUnknownMemberType]
        unreadable.invalidate_recordset()
        self.assertEqual(self._taken_next(), [readable.id])

    def test_a_check_whose_product_cannot_be_read_waits_and_says_why(self) -> None:
        _live, version = self._start_checking()
        self._switch("testing", version)
        check = self._checks().ensure_one()
        self.env.cr.execute("UPDATE launchplane_product SET description = '{\"publisher\": 1}' WHERE id = %s", [self.site.id])  # pyright: ignore[reportUnknownMemberType]
        self.site.invalidate_recordset()
        self.assertIsNone(self.store.take_up(check.ids[0]))
        self.assertEqual((check.stands, check.waiting_for), (Stands.WAITING, "Control administrator"))
        self.assertIn("description", str(check.error))

    def test_a_hotfix_that_ships_the_version_ends_its_waiting_check(self) -> None:
        _live, fix = self._start_checking()
        self._switch("testing", fix)
        check = self._checks().ensure_one()
        self._switch("production", fix)
        self.assertIsNone(self.store.take_up(check.ids[0]))
        self.assertEqual(check.stands, Stands.REPLACED)
        self.assertEqual(self._checks(), check)

    def test_a_release_asked_for_during_the_check_keeps_newer_versions_waiting(self) -> None:
        _live, version = self._start_checking()
        self._switch("testing", version)
        check = self._checks().ensure_one()
        check.stands = "working"
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(version, COMMIT)):
            self.store.admit(self.asked.model_copy(update={"release_changes": "Larger text"}), self.env.uid, "release")
        self.assertEqual(check.stands, "working")
        with self.raises(Refused):
            self._follow(git_host.Update(9, self.image))
        release = records(self.env, store.MoveRequest).search([("saved_release_changes", "!=", False)]).ensure_one()
        self.store.cancel(release.ids[0], self.env.uid)
        self._follow(git_host.Update(9, self.image))
        self.assertEqual(self._testing_moves()[-1:].build, self.image, "A cancelled release still holds up newer versions.")

    def test_a_releases_check_gives_way_once_a_hotfix_ships_the_version(self) -> None:
        _live, version = self._start_checking()
        self._switch("testing", version)
        check = self._checks().ensure_one()
        with (
            patch.object(store, "has_standing_acceptance", return_value=True),
            patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(version, COMMIT)),
        ):
            asked = self.store.admit(self.asked.model_copy(update={"release_changes": "Larger text"}), self.env.uid, "release")
        self.assertEqual(asked.lane, "production")
        with self.raises(Refused):
            self._follow(git_host.Update(9, self.image))
        self._switch("production", version)
        self.assertIsNone(self.store.take_up(check.ids[0]), "A check nobody needs still holds Testing.")
        self.assertEqual(check.stands, Stands.REPLACED)

    def test_one_unreadable_repository_does_not_keep_the_next_product_off_testing(self) -> None:
        from threading import Event

        from .. import event_intake

        other = self.site.copy({"name": "other"})
        looked: list[int] = []

        def look(_registry: object, number: int) -> None:
            looked.append(number)
            if len(looked) == 1:
                raise GitHostError("GitHub did not answer.")

        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(event_intake, "follow_main", side_effect=look),
        ):
            event_intake.keep_testing_newest(self.env.registry, Event(), {})
            self.assertLessEqual({self.site.id, other.id}, set(looked))
            refused = self.products.browse(looked[0])
            self.assertEqual(refused.testing_refused, "GitHub did not answer.")
            event_intake.keep_testing_newest(self.env.registry, Event(), {})
        self.assertFalse(refused.testing_refused)

    def _edited_long_ago(self) -> None:
        self.env.flush_all()
        self.env.cr.execute("UPDATE launchplane_product SET write_date = write_date - interval '1 hour'")  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()

    def test_a_site_that_comes_back_from_the_archive_is_looked_at_without_waiting_for_an_event(self) -> None:
        from threading import Event

        from .. import event_intake

        wakes = records(self.env, event_intake.SourceWake)
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "has_reader", return_value=True),
            patch.object(git_host, "newest_update", return_value=None),
            patch.object(git_host, "reader"),
            patch.object(git_host, "repository_id", return_value=12),
            patch.object(git_host, "preview_signs", return_value=frozenset()),
        ):
            seen = {number: frozenset[tuple[int, str | int | None]]() for number in self.products.search([]).ids}
            for active, woken in ((True, False), (False, False), (True, True)):
                self.site["active"] = active
                if not woken:
                    self._edited_long_ago()
                event_intake.keep_testing_newest(self.env.registry, Event(), seen)
                self.assertEqual(bool(wakes.search_count([("repository", "=", self.source["repository"])])), woken)

    def test_previews_are_looked_at_when_github_shows_something_new_and_hourly_without_any_event(self) -> None:
        from threading import Event

        from .. import event_intake

        wakes = records(self.env, event_intake.SourceWake)
        stopped, woken = Event(), list[bool]()
        self._edited_long_ago()
        shown = {0: "opened", 4: "built", 7: GitHostError("GitHub did not answer."), 8: "closed"}

        def look(_source: Publisher) -> git_host.PreviewSigns:
            now = shown[max(number for number in shown if number <= len(woken))]
            if isinstance(now, GitHostError):
                raise now
            return frozenset({(7, now)})

        def next_look(_seconds: float) -> None:
            woken.append(bool(wakes.search([("repository", "=", self.source["repository"])])))
            wakes.search([]).unlink()
            if len(woken) == event_intake.LOOKS_PER_PREVIEW_WAKE + 3:
                stopped.set()

        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(git_host, "has_reader", return_value=True),
            patch.object(git_host, "newest_update", return_value=None),
            patch.object(git_host, "reader"),
            patch.object(git_host, "repository_id", return_value=12),
            patch.object(git_host, "preview_signs", side_effect=look),
            patch.object(stopped, "wait", side_effect=next_look),
        ):
            event_intake.run_testing_updates(self.env.registry, stopped)
        self.assertEqual([look for look, found in enumerate(woken) if found], [0, 4, 8, event_intake.LOOKS_PER_PREVIEW_WAKE])

    def test_a_product_deleted_during_the_look_does_not_stop_the_worker(self) -> None:
        from .. import event_intake

        with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
            gone = self.site.copy({"name": "gone"})
            number = gone.ids[0]
            gone.unlink()
            event_intake.follow_main(self.env.registry, number)
            event_intake.keep_refusal(self.env.registry, number, "GitHub did not answer.")
            self.assertFalse(event_intake.was_just_edited(self.products.browse(number)))
