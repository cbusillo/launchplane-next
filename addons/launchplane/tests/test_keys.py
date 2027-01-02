import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged  # pyright: ignore[reportUnknownVariableType]

from launchplane.judge import Work

from .. import key_files, keys
from ..keys import PUBLIC_HALF, sets_of
from ..reports import Product
from ..requests import MoveRequest, records

WEBSITE: dict[str, Any] = {"health_path": "/health", "production_settings": {"MAIL": "mail-key", "STORE": "store-key"}}


@tagged("post_install", "-at_install")  # pyright: ignore[reportUntypedClassDecorator]
class TestKeys(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        folder = TemporaryDirectory()
        cast(TestCase, self).addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for module in (keys, key_files):
            cast(TestCase, self).enterContext(patch.object(module, "odoo_bundle_root", return_value=self.root))
        keys.parameters_of(self.env).set_str(PUBLIC_HALF, "")
        keys.ready_root_key(self.env)
        director = patch.object(keys, "is_director", return_value=True)
        cast(TestCase, self).enterContext(director)
        people = {"client_id": self.env.user["partner_id"].id, "responsible_id": self.env.uid}
        self.product = records(self.env, Product).create({"name": "keyed-site", "description": WEBSITE, **people})

    def key(self, name: str) -> keys.Key:
        return records(self.env, keys.Key).search([("product_id", "=", self.product.id), ("field_name", "=", name)])

    def release(self, name: str | None) -> MoveRequest:
        bundle = {"odoo_bundle": name} if name else {}
        return records(self.env, MoveRequest).create(
            {
                "product": "keyed-site",
                "product_id": self.product.id,
                "lane": "production",
                "work": Work.MOVE,
                "build": "site:1",
                "stands": "done",
                "release_verdict": "committed",
                "accepted_description": WEBSITE | bundle,
            }
        )

    def folder(self, version: str, values: dict[str, str], edits: dict[str, Any] | None = None) -> None:
        folder = self.root / "keyed-site" / version
        folder.mkdir(parents=True)
        for name, value in values.items():
            (folder / name).write_text(value)
        (folder / ".edits.json").write_text(json.dumps(edits or {}))

    def opened(self, name: str) -> dict[str, bytes]:
        return keys.open_values(sets_of(self.product).named(name)["value_ids"])

    def test_a_site_lists_the_keys_it_asks_for_before_anyone_has_entered_them(self) -> None:
        self.assertEqual(self.product["key_ids"].mapped("state"), ["missing", "missing"])

    def test_a_pasted_key_reaches_the_database_only_locked(self) -> None:
        key = self.key("mail-key")
        key.new_value = "example-pasted-value"
        self.env.flush_all()
        tables = ("SELECT k::text FROM launchplane_key k", "SELECT v::text FROM launchplane_key_value v")
        self.env.cr.execute(" UNION ALL ".join(tables))  # pyright: ignore[reportUnknownMemberType]
        self.assertNotIn("example-pasted-value", "".join(row[0] for row in self.env.cr.fetchall()))
        answer = cast(Any, key).web_save({"new_value": "example-second-value"}, {"new_value": {}, "state": {}})
        self.assertNotIn("example", str(answer))
        self.assertEqual(keys.open_values(key["value_ids"]), {"mail-key": b"example-second-value"})
        with cast(TestCase, self).assertRaises(AccessError):
            key["value_ids"].with_user(self.env.ref("base.user_admin")).read(["sealed"])

    def test_going_back_to_an_earlier_release_finds_the_keys_it_ran_with(self) -> None:
        self.folder("first", {"mail-key": "invented-first-mail", "store-key": "invented store"})
        self.release("first")
        key_files.TakeOver(self.env).product(self.product)
        self.key("mail-key").new_value = "invented-second-mail"
        waiting = sets_of(self.product).waiting()
        self.release(str(waiting.name))
        self.assertEqual(self.opened(str(waiting.name)), {"mail-key": b"invented-second-mail", "store-key": b"invented store"})
        self.assertEqual(self.opened("first"), {"mail-key": b"invented-first-mail", "store-key": b"invented store"})
        self.release("first")
        self.env.invalidate_all()
        self.assertEqual(sets_of(self.product).live().name, "first")
        self.assertEqual(keys.open_values(self.key("mail-key")["value_ids"].filtered("used")), {"mail-key": b"invented-first-mail"})

    def test_files_are_taken_over_with_their_dates_once_and_a_discarded_change_stays_gone(self) -> None:
        saved = datetime(2026, 12, 22, 15, tzinfo=UTC)
        edit = {"saved": saved.isoformat(), "actor": self.env.uid, "end_date": "2027-03-01"}
        self.folder("live", {"mail-key": "invented mail", "store-key": "invented store"}, {"mail-key": edit})
        self.folder("discarded", {"mail-key": "invented-unused-mail", "store-key": "invented store"})
        self.release("live")
        for _ in range(2):
            key_files.TakeOver(self.env).product(self.product)
        key = self.key("mail-key")
        self.assertEqual((len(key["value_ids"]), key.state, str(key["end_date"])), (1, "used", "2027-03-01"))
        self.assertEqual(key["replaced"], saved.replace(tzinfo=None))
        self.assertEqual(self.opened("live"), {"mail-key": b"invented mail", "store-key": b"invented store"})

    def test_a_discarded_key_is_deleted_and_the_used_one_stays(self) -> None:
        self.folder("live", {"mail-key": "invented mail", "store-key": "invented store"})
        self.release("live")
        key_files.TakeOver(self.env).product(self.product)
        key = self.key("mail-key")
        key.new_value = "invented-mistyped-mail"
        self.assertEqual(key.state, "waiting")
        key.action_discard()
        self.assertEqual((key.state, len(key["value_ids"])), ("used", 1))

    def test_a_change_saved_for_other_keys_is_refused_after_the_site_went_back(self) -> None:
        for name, mail in (("first", "invented-first-mail"), ("second", "invented-second-mail")):
            self.folder(name, {"mail-key": mail, "store-key": "invented store"})
            self.release(name)
        key_files.TakeOver(self.env).product(self.product)
        self.key("store-key").new_value = "invented-second-store"
        self.release("first")
        with cast(TestCase, self).assertRaisesRegex(UserError, "went back to other keys"):
            self.key("store-key").action_apply()

    def test_a_missing_root_key_is_never_replaced(self) -> None:
        (self.root / keys.ROOT_KEY_NAME).unlink()
        with cast(TestCase, self).assertRaises(keys.CannotOpen):
            keys.ready_root_key(self.env)
        self.assertFalse((self.root / keys.ROOT_KEY_NAME).exists())

    def test_launchplanes_own_keys_come_from_their_files_once_and_then_from_the_list(self) -> None:
        file = self.root / "mail"
        file.write_text("invented-first-sender\n")
        with patch.dict(keys.OWN_KEYS, {"release-mail": (file, "Mail", "Sends"), "alerts": (self.root / "none", "Alerts", "Tells")}):
            key_files.TakeOver(self.env).own()
            file.write_text("invented-other-sender")
            key_files.TakeOver(self.env).own()
        own = records(self.env, keys.Key).search([("product_id", "=", False), ("field_name", "in", ("release-mail", "alerts"))])
        self.assertEqual({key.field_name: key.state for key in own}, {"release-mail": "used", "alerts": "missing"})
        sender = own.filtered_domain([("field_name", "=", "release-mail")])
        self.assertEqual(keys.open_values(sender["value_ids"]), {"release-mail": b"invented-first-sender"})
        sender.new_value = "invented-pasted-sender"
        self.assertEqual(keys.open_values(sender.newest()), {"release-mail": b"invented-pasted-sender"})
        self.assertEqual([value.used for value in sender.newest() | sender["value_ids"]], [True, False])
