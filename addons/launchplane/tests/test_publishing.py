from contextlib import nullcontext
from typing import cast
from unittest import TestCase
from unittest.mock import create_autospec, patch

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase

import launchplane.git_host as git_host
from launchplane.git_host import GitHostError, NotABuild
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import Asked, Gate, Refused
from launchplane.secret_boundary import Secrets
from launchplane.workflow import Publisher

from .. import store
from ..reports import Product as ProductRecord
from ..requests import records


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

    def test_request_keeps_the_verified_digest_and_replays_before_reading_the_publisher(self) -> None:
        with patch.object(git_host, "published_build", return_value=self.image):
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
        with patch.object(git_host, "published_build", return_value=self.image):
            ordinary = self.store.admit(self.asked, self.env.uid, "ordinary")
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

        def replace_publisher(*_args: object) -> str:
            self.site.write({"description": {"publisher": self.source | {"workflow": ".github/workflows/replacement.yml"}}})
            return self.image

        with patch.object(git_host, "published_build", replace_publisher), self.raises(Refused):
            self.store.admit(self.asked, self.env.user["id"], "changed")
        self.assertEqual(self.env["launchplane.request"].search_count([("product", "=", self.asked.product)]), 0)

    def test_a_product_default_only_sizes_new_lanes_and_a_request_keeps_its_chosen_size(self) -> None:
        size = {"cpu_millis": 500, "memory_mib": 256}
        with patch.object(git_host, "published_build", return_value=self.image):
            old = self.store.admit(self.asked, self.env.user["id"], "old")
            self.site.write({"description": {"publisher": self.source, "sizing": size}})
            preview = self.store.admit(self.asked.model_copy(update={"lane": "preview-7"}), self.env.user["id"], "preview")
        self.store.set_settings("site", "preview-7", {"sizing": None})
        self.assertIsNone(self.store.product_for_move(old.generation).sizing)
        picked = self.store.product_for_move(preview.generation).sizing
        self.assertEqual(picked.model_dump() if picked else None, size)

    def test_a_verified_run_cannot_enqueue_against_a_replacement_registration(self) -> None:
        def replace_registration(*_args: object) -> str:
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
            return self.image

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

    def event_move(self, lane: str, *, run: int | None = None, work: Work = Work.MOVE) -> store.Request:
        from launchplane.git_host import Publication
        from launchplane.instance import LaneReading, LaneRoute

        source = Publisher(**self.source)
        publication = Publication(run or 7, 1, self.image) if work is Work.MOVE else None
        asked = Asked(product="site", lane=lane, work=work, run=publication.run if publication else None)
        observed = LaneReading("site", lane, LaneRoute(None, None))
        return self.store.keep(
            asked,
            self.env.uid,
            None,
            publication.build if publication else None,
            source,
            self.site.ids[0],
            event=store.EventAdmission(publication, lambda: observed),
        )

    def test_source_events_cannot_act_on_a_production_or_arbitrary_lane(self) -> None:
        for lane in ("production", "preview", "preview-0", "anything"):
            with self.raises(Refused):
                self.event_move(lane)
        with self.raises(Refused):
            self.event_move("testing", work=Work.RETIRE)
        from launchplane.instance import LaneReading, LaneRoute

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

    def test_source_move_waits_for_the_tester_and_does_not_replace_human_work(self) -> None:
        store.set_testing_hold(self.env, self.site, True)
        with self.raises(Refused):
            self.event_move("testing")
        store.set_testing_hold(self.env, self.site, False)
        with patch.object(git_host, "published_build", return_value=self.image):
            human = self.store.admit(self.asked, self.env.uid, "human")
        with self.raises(Refused):
            self.event_move("testing")
        self.assertEqual(self.store.read(human.id).stands, "waiting")  # pyright: ignore[reportOptionalMemberAccess]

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

    def test_source_preview_limit_counts_waiting_previews_and_releases_retired_slots(self) -> None:
        from ..requests import MoveRequest

        for number in range(1, store.PREVIEW_LIMIT + 1):
            self.event_move(f"preview-{number}")
        with self.raises(Refused):
            self.event_move("preview-100")
        retired = self.event_move("preview-1", work=Work.RETIRE)
        records(self.env, MoveRequest).browse(retired.id).write({"stands": "done"})
        self.assertEqual(self.event_move("preview-100").lane, "preview-100")

    def test_repository_wake_reconciles_testing_and_all_open_or_registered_previews(self) -> None:
        from threading import Event
        from unittest.mock import MagicMock

        from launchplane.git_host import PreviewChange, Publication

        from .. import event_intake

        self.event_move("preview-5")
        client = MagicMock()
        git = MagicMock()
        publication = Publication(9, 1, self.image)
        git.previews.return_value = ([PreviewChange(7, "head", True), PreviewChange(8, "fork", False)], {5})
        git.publication.return_value = publication
        git.testing.return_value = publication
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.object(event_intake, "reader", return_value=nullcontext(client)),
            patch.object(event_intake, "EventSource", return_value=git),
            patch.object(event_intake, "admit_event") as admit,
        ):
            reason = event_intake.reconcile(self.env.registry, event_intake.Wake(self.source["repository"], 1, "wake"), Event())
        self.assertFalse(reason)
        git.previews.assert_called_once_with({5})
        self.assertEqual(
            [(call.args[-2], call.args[-1]) for call in admit.call_args_list],
            [("preview-5", None), ("preview-7", publication), ("testing", publication)],
        )
