import asyncio
import os
from datetime import UTC, datetime, timedelta
from functools import partial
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
from launchplane.product import Product, WebsiteDestinationCheck
from launchplane.record import Refused
from launchplane.telling import Witness

from .. import operations, production_secrets
from ..production_secrets import WAITING, Edit, Entry, Settings, Version, Waiting, read_version, reminder_end, write_version
from ..reports import Product as Registration
from ..requests import MoveRequest, records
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
            write_version(versions, "next", Version({"account": b"next", "legacy": b"same", "read-key": b"added"}))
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
                write_version(saved, name, Version(values))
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
            write_version(root, "prior", Version({"legacy": b"same", "read-key": b"read"}))
            write_version(root, "next", Version({"account": b"invented", "legacy": b"same", "read-key": b"read"}))
            host = ContainerHost(Mock(), "fixture")
            self.assertEqual(BedLanes.changed_destinations(host, target, staged, previous), {})
            self.assertEqual(
                BedLanes.changed_destinations(host, target, product, staged),
                {"account": odoo.production_destinations["account"]},
            )

    def settings(self, root: Path, live: Version, waiting: Waiting | None = None) -> Settings:
        product = records(self.env, Registration)
        request = records(self.env, MoveRequest)
        names = frozenset({"account", "shipping", "unset"})
        return Settings(product, root, names, request, live, waiting, request, None, names)

    def test_a_key_the_live_version_never_asked_for_does_not_read_as_set(self) -> None:
        product = records(self.env, Registration).create(
            [{"name": "new-key", "client_id": self.env.user["partner_id"].id, "responsible_id": self.env.uid}]
        )
        asked = self.production_product()
        odoo = cast(Odoo, asked.odoo).model_copy(update={"production_secrets": ("account",), "production_destinations": {}})
        running = asked.model_copy(update={"odoo": odoo, "odoo_bundle": "live"})
        released = {"accepted_description": running.model_dump(mode="json"), "release_verdict": "committed", "stands": "done"}
        lane = {"product": "new-key", "product_id": product.id, "lane": "production", "work": "moving"}
        row = records(self.env, MoveRequest).create([lane | released])
        with (
            TemporaryDirectory() as folder,
            patch.object(production_secrets, "read_production", return_value=Mock(active=Mock(generation=row.generation))),
            patch.object(RequestStore, "released_description", return_value=running),
        ):
            root = Path(folder).resolve()
            write_version(root, "live", Version({"account": b"fixture-one", "read-key": b"fixture-two"}))
            view = Settings.read(product, root, frozenset({"account", "legacy", "read-key"}), None).view()
        states = {row["name"]: row["state"] for row in cast(list[dict[str, str]], view["rows"])}
        self.assertEqual(states["account"], "Set")
        self.assertEqual(len(set(states.values())), 3, states)

    def test_the_keys_page_opens_before_the_first_release(self) -> None:
        product = records(self.env, Registration).create(
            [{"name": "unreleased-keys", "client_id": self.env.user["partner_id"].id, "responsible_id": self.env.uid}]
        )
        with TemporaryDirectory() as folder:
            settings = Settings.read(product, Path(folder), frozenset({"account"}), None)
        self.assertFalse(settings.source)

    def test_save_preserves_unchanged_values_and_reads_only_status_for_the_page(self) -> None:
        live = Version({"account": b"fixture-old", "shipping": b"fixture-existing", "historical": b"fixture-retained"})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            settings = self.settings(root, live)
            first = Entry.model_validate({"product": "fixture", "action": "save", "values": {"account": "fixture-first"}})
            settings.save(first, self.env.uid)
            waiting = Waiting.model_validate_json((root / WAITING).read_bytes())
            pending = self.settings(root, live, waiting)
            second = Entry.model_validate({"product": "fixture", "action": "save", "values": {"shipping": "fixture-second"}})
            pending.save(second, self.env.uid)
            selection = Waiting.model_validate_json((root / WAITING).read_bytes())
            selected = read_version(root, selection.version)
            self.assertEqual(selected.values, live.values | {"account": b"fixture-first", "shipping": b"fixture-second"})
            self.assertEqual(set(selected.edits), {"account", "shipping"})
            self.assertEqual((root / selection.version / "account").stat().st_mode & 0o777, 0o600)
            view = self.settings(root, live, selection).view()
            for value in set(live.values.values()) | set(selected.values.values()):
                self.assertNotIn(value.decode(), str(view))
            self.assertEqual(view["missing"], ["unset"])
            self.assertFalse(view["can_apply"])
            self.assertFalse(view["previous"])

            discard = Entry(product="fixture", action="discard", expected=selection.version)
            self.settings(root, live, selection).change(discard, self.env.uid)
            self.assertFalse((root / WAITING).exists())
            self.assertEqual(read_version(root, waiting.version).values["account"], b"fixture-first")

    def test_editing_an_end_date_preserves_the_saved_key_and_updates_copies(self) -> None:
        now = datetime.now(UTC)
        end_date = now.date() + timedelta(days=30)
        initial = Edit(saved=now, actor=self.env.uid, end_date=end_date)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            write_version(root, "first", Version({"account": b"fixture"}, {"account": initial}))
            legacy = Version({"account": b"fixture"}, {"account": initial})
            write_version(root, "second", legacy)
            live = read_version(root, "second")
            write_version(root, "third", read_version(root, "first"))
            setup = self.settings(root, live)
            setup.change_end_date({"account": end_date + timedelta(days=1)})
            saved = read_version(root, "second").edits["account"]
            inherited = read_version(root, "first").edits["account"]
            self.assertEqual(read_version(root, "third").edits["account"], saved)
            self.assertEqual(saved, inherited)
            self.assertEqual(saved.saved, now)
            self.assertEqual(saved.actor, self.env.uid)
            self.assertEqual(read_version(root, "first").values, live.values)
            self.assertFalse(reminder_end(inherited, now.date()))
            setup.change_end_date({"account": None})
            self.assertIsNone(read_version(root, "second").edits["account"].end_date)

    def test_replacement_uses_its_own_optional_date_and_old_reminders_do_not_follow_it(self) -> None:
        now = datetime.now(UTC)
        today = now.date()
        reminder = Edit(saved=now, actor=self.env.uid, end_date=today + timedelta(days=30))
        self.assertFalse(reminder_end(reminder, today - timedelta(days=1)))
        self.assertTrue(reminder_end(reminder, today))
        self.assertTrue(reminder_end(reminder, today + timedelta(days=31)))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            write_version(root, "active", Version({"account": b"fixture"}, {"account": reminder}))
            live = read_version(root, "active")
            setup = self.settings(root, live)
            replacement = Entry.model_validate(
                {
                    "product": "fixture",
                    "action": "save",
                    "values": {"account": "changed", "shipping": "next"},
                    "end_dates": {"shipping": today.isoformat()},
                }
            )
            setup.save(replacement, self.env.uid)
            waiting = Waiting.model_validate_json((root / WAITING).read_bytes())
            pending = read_version(root, waiting.version)
            self.assertFalse(reminder_end(pending.edits["account"], today))
            self.assertEqual(pending.edits["shipping"].end_date, today)
            self.assertTrue(reminder_end(pending.edits["shipping"], today))
            self.assertTrue(reminder_end(read_version(root, "active").edits["account"], today))

    def test_a_save_cannot_silently_ignore_the_date_for_an_unchanged_key(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            settings = self.settings(root, Version({"account": b"original"}))
            entry = Entry.model_validate(
                {
                    "product": "fixture",
                    "action": "save",
                    "values": {"account": "original", "shipping": "next"},
                    "end_dates": {"account": "2027-01-09"},
                }
            )
            with cast(TestCase, self).assertRaisesRegex(Refused, "Enter a new value"):
                settings.save(entry, self.env.uid)
            self.assertFalse((root / WAITING).exists())

    def test_undeclared_values_and_multiline_replacements_do_not_make_a_waiting_selection(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            settings = self.settings(root, Version())
            for supplied in ({"other": "fixture"}, {"account": "first\nsecond"}):
                entry = Entry.model_validate({"product": "fixture", "action": "save", "values": supplied})
                with cast(TestCase, self).assertRaises(Refused):
                    settings.save(entry, self.env.uid)
                self.assertEqual(list(root.iterdir()), [])

    def test_a_write_failure_leaves_no_partial_version(self) -> None:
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
                write_version(root, "new", Version({"account": b"fixture", "shipping": b"fixture"}))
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
            reminder = call.model_copy(update={"arguments": {"action": "reminders"}})
            self.assertEqual(operations.perform_for_actor(self.env, reminder).status, 403)
