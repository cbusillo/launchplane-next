from pathlib import Path
from tempfile import TemporaryDirectory

from odoo.tests import TransactionCase

from launchplane.record import Refused

from ..production_secrets import Entry, store_bundle


class TestProductionSecrets(TransactionCase):
    def test_replacing_one_value_keeps_the_previous_bundle_and_copies_unchanged_values(self) -> None:
        names = frozenset({"payment-token", "payment-key"})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            first = Entry.model_validate(
                {"product": "fixture", "bundle": "first", "values": {"payment-token": "fixture-1", "payment-key": "fixture-key"}}
            )
            changed = Entry.model_validate(
                {"product": "fixture", "bundle": "changed", "previous": "first", "values": {"payment-token": "fixture-2"}}
            )
            store_bundle(root, first, names)
            store_bundle(root, changed, names)
            self.assertEqual((root / "first/payment-token").read_bytes(), b"fixture-1")
            self.assertEqual((root / "changed/payment-token").read_bytes(), b"fixture-2")
            self.assertEqual((root / "changed/payment-key").read_bytes(), b"fixture-key")
            self.assertEqual((root / "changed/payment-key").stat().st_mode & 0o777, 0o600)

            with self.assertRaises(Refused):
                store_bundle(root, changed.model_copy(update={"bundle": "first"}), names)
            self.assertEqual((root / "first/payment-token").read_bytes(), b"fixture-1")

    def test_an_incomplete_or_undeclared_bundle_never_appears_to_the_worker(self) -> None:
        names = frozenset({"payment-token", "payment-key"})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for supplied in ({"payment-token": "fixture"}, {"other": "fixture"}):
                row = Entry.model_validate({"product": "fixture", "bundle": "changed", "values": supplied})
                with self.assertRaises(Refused):
                    store_bundle(root, row, names)
                self.assertFalse((root / "changed").exists())
