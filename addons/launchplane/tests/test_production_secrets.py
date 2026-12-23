import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from odoo.tests import TransactionCase

from launchplane.act import Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import BACK_SOON, LaneBuild, LaneRoute, Verdict, WrittenRoute
from launchplane.odoo import DestinationCheck, Odoo
from launchplane.product import Product
from launchplane.record import Refused
from launchplane.telling import Witness

from .. import operations
from ..production_secrets import Entry, store_bundle
from ..self_move import BedLanes
from ..store import RequestStore


class TestProductionSecrets(TransactionCase):
    @staticmethod
    def production_product() -> Product:
        declared = DestinationCheck(model="fixture.account", method="action_verify_account")
        return Product.model_validate(
            {
                "database": {"image": "postgres:18"},
                "odoo": {
                    "repository": "fixture/product",
                    "workflow": "build.yml",
                    "image": "ghcr.io/fixture/product",
                    "addons_path": ["/odoo/addons"],
                    "modules": ["base"],
                    "attachment": "fixture",
                    "sha256": "a" * 64,
                    "production_secrets": ["account", "legacy", "read-key"],
                    "production_destinations": {"account": declared, "legacy": None},
                },
                "odoo_bundle": "next",
            }
        )

    def test_only_changed_destinations_require_a_product_check(self) -> None:
        product = self.production_product()
        odoo = cast(Odoo, product.odoo)
        declared = odoo.production_destinations["account"]
        previous = product.model_copy(update={"odoo_bundle": "prior"})
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        host = Mock(spec=ContainerHost)
        old = {"account": b"start", "legacy": b"same", "read-key": b"old"}
        new = {"account": b"next", "legacy": b"same", "read-key": b"changed"}
        host.odoo_private_values.side_effect = [old, new, old, new | {"legacy": b"other"}]
        self.assertEqual(BedLanes.odoo_destination_checks(host, target, product, previous), {"account": declared})
        with cast(TestCase, self).assertRaises(Stopped):
            BedLanes.odoo_destination_checks(host, target, product, previous)

    def test_an_unreadable_destination_enters_recovery_only_in_the_requests_maintenance(self) -> None:
        product = self.production_product()
        host = Mock(spec=ContainerHost)
        refusal = ContainerHostRefused("The selected bundle could not be read.")
        host.odoo_private_values.side_effect = refusal
        lanes = BedLanes(host, Mock(), Mock())
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        witness = Witness(generation="working")
        other = LaneRoute(None, WrittenRoute(BACK_SOON, datetime.now(UTC), by="other 1"))
        with cast(TestCase, self).assertRaises(ContainerHostRefused):
            lanes.private_destination_proof(host, target, product, None, other, Verdict.NONE, witness, settings_only=False)
        owned = LaneRoute(None, WrittenRoute(BACK_SOON, datetime.now(UTC), by="working 1"))
        self.assertEqual(
            lanes.private_destination_proof(host, target, product, None, owned, Verdict.NONE, witness, settings_only=False),
            ({}, str(refusal)),
        )

    def test_the_current_destination_declaration_covers_files_already_mounted_by_the_serving_build(self) -> None:
        product = self.production_product()
        odoo = cast(Odoo, product.odoo)
        serving_odoo = odoo.model_copy(update={"production_destinations": {}})
        selected = product.model_copy(update={"odoo": serving_odoo})
        previous = selected.model_copy(update={"odoo_bundle": "prior"})
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        host = Mock(spec=ContainerHost)
        host.odoo_private_values.side_effect = [{"account": b"prior"}, {"account": b"next"}]
        self.assertEqual(
            BedLanes.odoo_destination_checks(host, target, selected, previous, declared=odoo),
            {"account": odoo.production_destinations["account"]},
        )

    def test_adding_a_destination_can_stage_a_bundle_before_releasing_the_new_field(self) -> None:
        product = self.production_product()
        odoo = cast(Odoo, product.odoo)
        previous_odoo = odoo.model_copy(
            update={"production_secrets": ("legacy", "read-key"), "production_destinations": {"legacy": None}}
        )
        previous = product.model_copy(update={"odoo": previous_odoo, "odoo_bundle": "prior"})
        self.assertEqual(RequestStore.previous_private_settings(previous, product, "odoo_bundle"), "prior")
        staged = previous.model_copy(update={"odoo_bundle": "next"})
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"LAUNCHPLANE_ODOO_SETTINGS_DIR": folder}):
            root = Path(folder).resolve() / "fixture"
            old = Entry.model_validate({"product": "fixture", "bundle": "prior", "values": {"legacy": "same", "read-key": "read"}})
            new = Entry.model_validate(
                {"product": "fixture", "bundle": "next", "previous": "prior", "values": {"account": "invented"}}
            )
            store_bundle(root, old, frozenset(previous_odoo.production_secrets))
            store_bundle(root, new, frozenset(odoo.production_secrets))
            host = ContainerHost(Mock(), "fixture")
            self.assertEqual(BedLanes.odoo_destination_checks(host, target, staged, previous), {})
            self.assertEqual(
                BedLanes.odoo_destination_checks(host, target, product, staged),
                {"account": odoo.production_destinations["account"]},
            )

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

            with cast(TestCase, self).assertRaises(Refused):
                store_bundle(root, changed.model_copy(update={"bundle": "first"}), names)
            self.assertEqual((root / "first/payment-token").read_bytes(), b"fixture-1")

    def test_an_incomplete_or_undeclared_bundle_never_appears_to_the_worker(self) -> None:
        names = frozenset({"payment-token", "payment-key"})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for supplied in ({"payment-token": "fixture"}, {"other": "fixture"}):
                row = Entry.model_validate({"product": "fixture", "bundle": "changed", "values": supplied})
                with cast(TestCase, self).assertRaises(Refused):
                    store_bundle(root, row, names)
                self.assertFalse((root / "changed").exists())

    def test_a_fresh_bundle_keeps_files_for_rollback_when_the_current_build_no_longer_declares_them(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "fixture"
            first = Entry.model_validate({"product": "fixture", "bundle": "first", "values": {"account": "A", "legacy": "L"}})
            fresh = Entry.model_validate({"product": "fixture", "bundle": "next", "values": {"account": "B"}})
            store_bundle(root, first, frozenset({"account", "legacy"}))
            store_bundle(root, fresh, frozenset({"account"}), serving="first")
            self.assertEqual((root / "next/legacy").read_bytes(), (root / "first/legacy").read_bytes())
            host = ContainerHost(Mock(), "fixture")
            product = self.production_product().model_copy(update={"odoo_bundle": "next"})
            odoo = cast(Odoo, product.odoo).model_copy(update={"production_secrets": ("account",)})
            target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
            with patch.dict(os.environ, {"LAUNCHPLANE_ODOO_SETTINGS_DIR": folder}):
                current = product.model_copy(update={"odoo": odoo})
                self.assertEqual(host.odoo_private_values(target.model_copy(update={"run": current.run})), {"account": b"B"})

    def test_a_write_failure_leaves_no_partial_bundle(self) -> None:
        names = frozenset({"payment-token", "payment-key"})
        entry = Entry.model_validate(
            {"product": "fixture", "bundle": "new", "values": {"payment-token": "fixture", "payment-key": "fixture"}}
        )
        with TemporaryDirectory() as folder:
            root = Path(folder)
            real_open = os.open

            files = 0

            def open_value(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
                nonlocal files
                if flags & os.O_CREAT:
                    files += 1
                    if files == 2:
                        raise OSError("Fixture write failed.")
                return real_open(path, flags, mode, dir_fd=dir_fd)

            with (
                patch("odoo.addons.launchplane.production_secrets.os.open", side_effect=open_value),
                cast(TestCase, self).assertRaises(OSError),
            ):
                store_bundle(root, entry, names)
            self.assertEqual(list(root.iterdir()), [])

    def test_reader_socket_and_a_non_director_session_refuse_secret_entry(self) -> None:
        call = operations.Call(operation="store_odoo_secrets", user=self.env.uid, context={}, arguments={}, session_id="fixture")

        async def reader_refuses() -> int:
            async with TestClient(TestServer(operations.operation_app(self.env.registry))) as reader:
                reply = await reader.post("/", data=call.model_dump_json())
                return reply.status

        self.assertEqual(asyncio.run(reader_refuses()), 403)
        with patch.object(operations, "authenticated", return_value=True):
            self.assertEqual(operations.perform_for_actor(self.env, call).status, 403)
