import os
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import BACK_SOON, LaneBuild, LaneRoute, Verdict, WrittenRoute
from launchplane.odoo import DestinationCheck, Odoo
from launchplane.product import Product, WebsiteDestinationCheck
from launchplane.telling import Witness

from ..self_move import BedLanes
from ..store import RequestStore


def write_files(folder: Path, values: Mapping[str, bytes]) -> None:
    folder.mkdir()
    for name, value in values.items():
        (folder / name).write_bytes(value)


class TestDestinationChecks(TransactionCase):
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
        self.assertEqual(BedLanes.changed_destinations(host, target, product, previous), {"account": declared})
        with cast(TestCase, self).assertRaises(Stopped):
            BedLanes.changed_destinations(host, target, product, previous)

    def test_first_managed_change_checks_only_changed_legacy_jobs_destinations(self) -> None:
        product = self.production_product()
        odoo = cast(Odoo, product.odoo)
        active = Odoo.model_validate(
            odoo.model_dump(mode="json") | {"production_jobs": {"settings": {"ACCOUNT": "account", "LEGACY": "legacy"}}}
        )
        selected = product.model_copy(update={"odoo": active})
        prior = selected.model_copy(update={"odoo_bundle": None})
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        with (
            TemporaryDirectory() as folder,
            patch.dict(
                os.environ,
                {
                    "LAUNCHPLANE_ODOO_SETTINGS_DIR": f"{folder}/versions",
                    "LAUNCHPLANE_PRODUCTION_SETTINGS_DIR": f"{folder}/older",
                },
            ),
        ):
            legacy = Path(folder) / "older/fixture/production"
            legacy.mkdir(parents=True)
            (legacy / "account").write_bytes(b"start\n")
            (legacy / "legacy").write_bytes(b"same\n")
            versions = Path(folder) / "versions/fixture"
            versions.mkdir(parents=True)
            write_files(versions / "next", {"account": b"next", "legacy": b"same", "read-key": b"added"})
            host = ContainerHost(Mock(), "fixture")
            self.assertEqual(
                BedLanes.changed_destinations(host, target, selected, prior),
                {"account": odoo.production_destinations["account"]},
            )

    def _checked(
        self, selected: Product, previous: Product | None, declared: Product | None = None, *, settings_only: bool = False
    ) -> dict[str, list[str]]:
        target = LaneBuild(product="fixture", lane="production", build="fixture:unchanged")
        store = Mock(product=Mock(return_value=declared or selected))
        lanes, route, witness = BedLanes(Mock(), Mock(), store), LaneRoute(None, None), Witness(generation="working")
        proof, refusal = lanes.private_destination_proof(
            ContainerHost(Mock(), "fixture"), target, selected, previous, route, Verdict.NONE, witness, settings_only=settings_only
        )
        self.assertIsNone(refusal)
        return {name: check.command for name, check in proof.items() if isinstance(check, WebsiteDestinationCheck)}

    def test_a_website_checks_each_changed_destination_and_every_one_the_host_operator_can_still_edit(self) -> None:
        check = {"command": ["check-key"]}
        described = {
            "production_settings": {"MAIL": "mail", "SIGNING": "signing"},
            "background_service": {"command": ["work"], "production_settings": {"BILLING": "billing"}},
            "production_destinations": {"mail": check, "billing": check},
        }
        first = {"mail": b"mail-1", "signing": b"signing-1", "billing": b"billing-1"}
        versions = {"same": first, "moved": first | {"billing": b"billing-2"}, "signed": first | {"signing": b"signing-2"}}
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            saved, files = root / "versions/fixture", root / "operator/fixture/production"
            for path in (saved, files):
                path.mkdir(parents=True)
            for name, value in first.items():
                (files / name).write_bytes(value)
            for name, values in versions.items():
                write_files(saved / name, values)
            folders = {
                "LAUNCHPLANE_ODOO_SETTINGS_DIR": f"{root}/versions",
                "LAUNCHPLANE_PRODUCTION_SETTINGS_DIR": f"{root}/operator",
            }
            with patch.dict(os.environ, folders):
                for database in ({}, {"database": {"image": "postgres:18"}}):
                    website = Product.model_validate(database | described)
                    same, moved, signed = (website.model_copy(update={"odoo_bundle": name}) for name in versions)
                    for previous in (None, website):
                        self.assertEqual(self._checked(website, previous).keys(), {"mail", "billing"})
                    self.assertEqual(self._checked(moved, same).keys(), {"billing"})
                    self.assertEqual(self._checked(signed, same), {})
                    swapped = same.model_copy(update={"production_settings": {"MAIL": "signing", "SIGNING": "mail"}})
                    self.assertEqual(self._checked(swapped, same).keys(), {"mail"})
                    earlier = moved.model_copy(update={"production_destinations": {}})
                    self.assertEqual(self._checked(earlier, same, declared=website), {"billing": ["check-key"]})
                    own = WebsiteDestinationCheck(command=["check-key-as-before"])
                    earlier = moved.model_copy(update={"production_destinations": {"billing": own}})
                    self.assertEqual(self._checked(earlier, same, declared=website), {"billing": ["check-key-as-before"]})

                    on_keys = partial(self._checked, earlier, same, settings_only=True)
                    self.assertEqual(on_keys(website), {"billing": ["check-key"]})
                    service = {"command": ["work"], "production_settings": {"BILLING_NEXT": "billing"}}
                    renamed = Product.model_validate(database | described | {"background_service": service})
                    self.assertEqual(on_keys(renamed), {"billing": ["check-key-as-before"]})
                    with cast(TestCase, self).assertRaisesRegex(Stopped, "check for the production destination billing"):
                        on_keys(website.model_copy(update={"production_destinations": {"billing": None}}))
                    unchecked = moved.model_copy(update={"production_destinations": {"billing": None}})
                    with cast(TestCase, self).assertRaisesRegex(Stopped, "check for the production destination billing"):
                        self._checked(unchecked, same)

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
            BedLanes.changed_destinations(host, target, selected, previous, declared=product, settings_only=True),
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
            root.mkdir()
            write_files(root / "prior", {"legacy": b"same", "read-key": b"read"})
            write_files(root / "next", {"account": b"invented", "legacy": b"same", "read-key": b"read"})
            host = ContainerHost(Mock(), "fixture")
            self.assertEqual(BedLanes.changed_destinations(host, target, staged, previous), {})
            self.assertEqual(
                BedLanes.changed_destinations(host, target, product, staged),
                {"account": odoo.production_destinations["account"]},
            )
