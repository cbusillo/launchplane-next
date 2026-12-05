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
