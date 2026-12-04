import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.orm.registry import Registry
from odoo.tests import TransactionCase

from launchplane.control_release import PRODUCT
from launchplane.instance import InstanceState, web_address_of
from launchplane.judge import Condition, Standing, WebAddressJudged, Work
from launchplane.proxy import public_lane_url
from launchplane.public_check import Outcome, Result
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer

from .. import home, inventory
from ..inventory import InventoryAnswer, InventoryUnavailable, Snapshot
from ..reports import Product
from ..requests import MoveRequest, records


class TestHome(TransactionCase):
    def _product(self, name: str) -> Product:
        admin = self.env.ref("base.user_admin")
        return records(self.env, Product).create({"name": name, "client_id": admin["partner_id"].id, "responsible_id": admin.id})

    def _move(self, product: Product, **values: str) -> MoveRequest:
        return records(self.env, MoveRequest).create(
            {
                "product_id": product.id,
                "product": product.name,
                "lane": "production",
                "work": Work.MOVE,
                "build": "private-image-hash",
                "stands": "done",
                "attempt_ids": [fields.Command.create({})],
                **values,
            }
        )

    def _dashboard(self) -> dict[str, Any]:
        admin = self.env.ref("base.user_admin")
        return records(self.env, home.HomeProduct).with_user(admin).home_dashboard()

    def test_initial_registration_survives_missing_inventory_without_claiming_health(self) -> None:
        product = self._product(PRODUCT)
        product.label = "Control room"
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("No configured host")):
            rows = self._dashboard()["rows"]
        row = next(row for row in rows if row["id"] == product.id)
        self.assertEqual(row["name"], product.label)
        self.assertEqual(product.name, PRODUCT)
        self.assertEqual(row["kind"], "Odoo")
        self.assertEqual(row["production"]["label"], "")
        self.assertIsNone(row["production"]["checked"])
        self.assertFalse(row["previews"])
        self.assertIsNone(row["last"])

    def test_client_cannot_read_the_dashboard_rpc(self) -> None:
        client = self.env["res.users"].create(
            {
                "name": "Client",
                "login": "home-client",
                "group_ids": [fields.Command.set(self.env.ref("launchplane.group_client").ids)],
            }
        )
        with cast(TestCase, self).assertRaises(AccessError):
            records(self.env, home.HomeProduct).with_user(client).home_dashboard()

    def test_record_only_production_check_survives_missing_inventory_and_yields_to_a_host(self) -> None:
        product = self._product("external")
        product.public_address = "https://example.com"
        at = datetime.now(UTC).replace(microsecond=0)
        home.save_public_checks(self.env, home.public_targets(self.env), {product.ids[0]: Result(Outcome.HEALTHY, at=at)})
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("No configured host")):
            cell = next(row["production"] for row in self._dashboard()["rows"] if row["id"] == product.id)
            self.assertEqual(cell["label"], "Healthy")
            self.assertEqual(cell["observed"], at.isoformat())
            self.assertEqual(cell["checked"], cell["observed"])
            self.assertEqual(cell["url"], product.public_address)
            product.public_address = "https://example.org"
            cell = next(row["production"] for row in self._dashboard()["rows"] if row["id"] == product.id)
            self.assertEqual(cell["label"], "")
            product.public_address = "https://example.com"
            with TemporaryDirectory() as root, patch.dict(os.environ, {"LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS": root}):
                prepared = Path(root) / "hosts" / "external-host"
                prepared.mkdir(parents=True)
                (prepared / "address").write_text("tcp://external.test:2376")
                (prepared / "current").symlink_to("fixture")
                host = self.env["launchplane.host"].create({"name": "external-host"})
            product.host_id = host
            self.assertNotIn(product.id, home.public_targets(self.env))
            cell = next(row["production"] for row in self._dashboard()["rows"] if row["id"] == product.id)
            self.assertEqual(cell["label"], "")

    def test_latest_attempt_ages_separately_from_its_last_conclusive_check(self) -> None:
        product = self._product("external")
        product.public_address = "https://example.com"
        targets = home.public_targets(self.env)
        start = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
        for offset, outcome in [(0, Outcome.HEALTHY), (10, Outcome.HEALTHY), (20, Outcome.STUCK), (30, Outcome.STUCK)]:
            home.save_public_checks(self.env, targets, {product.ids[0]: Result(outcome, at=start + timedelta(seconds=offset))})
        model = records(self.env, home.PublicCheck)
        rows = model.search([("product_id", "=", product.id)], order="observed")
        self.assertEqual(
            [(row.latest, row.outcome, row.observed) for row in rows],
            [
                (False, Outcome.HEALTHY, start.replace(tzinfo=None)),
                (False, Outcome.STUCK, (start + timedelta(seconds=20)).replace(tzinfo=None)),
                (True, Outcome.STUCK, (start + timedelta(seconds=30)).replace(tzinfo=None)),
            ],
        )
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("No configured host")):
            cell = next(row["production"] for row in self._dashboard()["rows"] if row["id"] == product.id)
        self.assertEqual(cell["label"], "Stuck")
        self.assertEqual(cell["observed"], (start + timedelta(seconds=30)).isoformat())
        self.assertEqual(cell["checked"], (start + timedelta(seconds=10)).isoformat())

    def test_public_checks_have_no_direct_admin_model_access(self) -> None:
        with cast(TestCase, self).assertRaises(AccessError):
            records(self.env, home.PublicCheck).with_user(self.env.ref("base.user_admin")).search([])

    def test_the_sweep_records_stuck_and_returns_when_the_checker_raises(self) -> None:
        product = self._product("external")
        product.public_address = "https://example.com"
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        with patch.object(home, "check_products", side_effect=RuntimeError("fixture failure")), self.assertLogs(home.__name__):
            home.sweep_public_checks(registry, Event())
        check = home.latest_public_checks(self.env, product.ids)[product.ids[0]]
        self.assertEqual(check.outcome, Outcome.STUCK)
        self.assertTrue(check.observed)
        self.assertFalse(check.checked)

    def test_a_recovered_check_preserves_the_observation_gap(self) -> None:
        product = self._product("external")
        product.public_address = "https://example.com"
        number = product.ids[0]
        targets = home.public_targets(self.env)
        start = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        for offset in [0, 30, 180, 210]:
            home.save_public_checks(self.env, targets, {number: Result(Outcome.HEALTHY, at=start + timedelta(seconds=offset))})
        model = records(self.env, home.PublicCheck)
        first, recovered = model.search([("product_id", "=", number), ("latest", "=", False)], order="observed")
        self.assertFalse(first.previous_observed)
        self.assertEqual(recovered.previous_observed, (start + timedelta(seconds=30)).replace(tzinfo=None))
        self.assertEqual(recovered.observed, (start + timedelta(seconds=180)).replace(tzinfo=None))

    def test_public_address_cannot_include_login_details(self) -> None:
        product = self._product("external")
        with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
            product.public_address = "https://user:password@example.com"

    def test_bad_day_keeps_failed_move_down_site_and_check_age_distinct(self) -> None:
        now = datetime.now(UTC)
        answer = RunningAnswer(
            read_at=now,
            instances=[],
            background_services=[],
            data_sets=[],
            networks=[],
            web_addresses=[],
            lanes=[],
            requests=[],
            cancels=[],
        )
        snapshot = Snapshot(b"", {}, {}, {}, {}, {})
        products = {name: self._product(name) for name in ("outage", "failed-update", "stale-check", "rolling-out")}
        working = self._move(products["rolling-out"], stands="working")
        original = self._move(products["failed-update"])
        failed = self._move(products["failed-update"], stands="failed", release_original="failed-update-web")
        self._move(products["failed-update"], stands="cancelled")
        for name, product in products.items():
            key = name, "production"
            addresses = answer.web_addresses
            answering = name != "outage"
            host = web_address_of(*key)
            generation = original.generation if name == "failed-update" else working.generation if name == "rolling-out" else name
            part = InstanceAnswer(
                container=f"{name}-web",
                product=name,
                lane="production",
                state=InstanceState.RUNNING,
                generation=str(generation),
                build="private-image-hash",
                receives_visitors_for=host,
                networks=(),
            )
            answer.instances.append(part)
            addresses.append(
                WebAddressJudged(
                    web_address=host,
                    product=name,
                    lane="production",
                    sends_to_container=part.container,
                    answers=answering,
                    shows_back_soon_page=False,
                    error=None,
                    says="",
                    standing=Standing.GOOD if answering else Standing.WRONG,
                )
            )
            answer.lanes.append(
                LaneAnswer(
                    product=name,
                    lane="production",
                    condition=Condition.GOOD,
                    work=None,
                    a_move_is_at_work=False,
                    in_maintenance=False,
                    in_maintenance_since=None,
                    findings=[],
                    problems=[],
                    release_under_way=[],
                    left_unfinished=[],
                    parts={},
                )
            )
            snapshot.lanes[key] = product.ids[0]
            snapshot.owners[(*key, str(generation))] = product.ids[0]
            if answering:
                snapshot.serving_builds[key] = "private-image-hash"
            snapshot.lane_read_at[key] = now - timedelta(minutes=4) if name == "stale-check" else now
        encoded = InventoryAnswer.from_snapshot(snapshot)
        encoded.body = answer.model_dump_json()
        with patch.object(inventory, "read_snapshot", return_value=encoded.snapshot()) as read:
            rows = {row["name"]: row for row in self._dashboard()["rows"]}
        read.assert_called_once()
        self.assertEqual(rows["outage"]["production"]["label"], "Down")
        self.assertEqual(rows["failed-update"]["production"]["label"], "Release failed")
        self.assertEqual(rows["failed-update"]["production"]["serving"], original.display_name)
        self.assertEqual(rows["failed-update"]["production"]["url"], public_lane_url(web_address_of("failed-update", "production")))
        self.assertEqual(rows["failed-update"]["last"]["id"], failed.id)
        self.assertEqual(rows["stale-check"]["production"]["checked"], (now - timedelta(minutes=4)).isoformat())
        self.assertEqual(rows["rolling-out"]["production"]["label"], "Deploying")
        self.assertNotIn("private-image-hash", str(rows))
