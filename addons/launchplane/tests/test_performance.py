from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.down_alert import eastern_time
from launchplane.instance import InstanceState
from launchplane.performance import INTERVAL, STEP, Load, Performance, Traffic

from .. import site_performance as metrics
from ..reports import PRELAUNCH, Product
from ..requests import LaneRegistration, records


class TestPerformance(TransactionCase):
    def _product(self, name: str) -> Product:
        admin = self.env.ref("base.user_admin")
        return records(self.env, Product).create([{"name": name, "client_id": admin["partner_id"].id, "responsible_id": admin.id}])

    def test_the_worst_five_minutes_are_selected_per_eastern_day_without_copying_the_reading(self) -> None:
        product = self._product("slow-orders")
        history = records(self.env, metrics.SiteWindow)
        now = datetime(2026, 12, 20, 5, 15, tzinfo=UTC)
        for minutes, seconds, slow in ((20, 5, True), (15, 12, True), (10, 4, True), (5, 1, False)):
            reading = Traffic(requests=1, elapsed=seconds * 1000, slow=int(slow), slow_elapsed=seconds * 1000 if slow else 0)
            history.create(
                [
                    {
                        "product_id": product.id,
                        "started": (now - timedelta(minutes=minutes)).replace(tzinfo=None),
                        "measurements": Performance(traffic=reading, parts={}).model_dump(),
                    }
                ]
            )
        text = metrics.summary(history.search([("product_id", "=", product.id)]), now)
        self.assertIn("5000 ms", text)
        self.assertIn("12000 ms", text)
        self.assertIn("1000 ms", text)
        self.assertNotIn("4000 ms", text)
        self.assertEqual(len(product["performance_ids"]), 4)

    def test_a_failed_read_names_when_it_started_and_does_not_block_another_site(self) -> None:
        broken, fine = self._product("missing"), self._product("working")
        tick = int(datetime.now(UTC).timestamp()) // INTERVAL * INTERVAL
        now = datetime.fromtimestamp(tick, UTC)
        value = Performance(traffic=Traffic(requests=10, elapsed=830), parts={"Web": Load(cores=1, peak=1024, limit=2048)})

        def read(product: Product, _history: metrics.History, _tick: int) -> Performance:
            if product == broken:
                raise OSError
            return value

        with patch.object(metrics, "measure", side_effect=read):
            for at in (tick - INTERVAL, tick, tick):
                metrics.collect(self.env, [broken.ids[0], fine.ids[0]], {}, at, Event())
        self.assertIn(eastern_time(now - 2 * metrics.PERIOD, now, show_date=True), broken["performance_lines"])
        self.assertNotIn("private", broken["performance_lines"])
        self.assertIn("83 ms", fine["performance_lines"])
        self.assertEqual(len(fine["performance_ids"]), 2)
        with patch.object(metrics, "measure", return_value=value):
            metrics.collect(self.env, [broken.ids[0]], {}, tick + INTERVAL, Event())
        windows = records(self.env, metrics.SiteWindow).search([("product_id", "=", broken.id)])
        self.assertNotIn("No complete readings", metrics.summary(windows, now + metrics.PERIOD))
        self.assertIn("No complete readings", metrics.summary(windows, now + 3 * metrics.PERIOD))

    def test_expiry_removes_a_week_old_reading_even_after_the_site_leaves(self) -> None:
        product = self._product("retired")
        tick = int(datetime.now(UTC).timestamp()) // INTERVAL * INTERVAL
        cutoff = datetime.fromtimestamp(tick, UTC).replace(tzinfo=None) - metrics.WEEK
        history = records(self.env, metrics.SiteWindow)
        before, kept = history.create(
            [{"product_id": product.id, "started": start, "failed_at": start} for start in (cutoff - metrics.PERIOD, cutoff)]
        )
        metrics.expire(self.env, tick)
        self.assertFalse(before.exists())
        self.assertTrue(kept.exists())

    def test_incomplete_collection_recovers_and_never_saves_request_text(self) -> None:
        product = self._product("sample-website")
        product["description"] = {
            "database": {"image": "postgres:18"},
            "odoo": {
                "repository": "owner/sample",
                "workflow": ".github/workflows/build.yml",
                "image": "fixture",
                "addons_path": ["/odoo/addons"],
                "modules": ["website"],
            },
        }
        target = Mock()
        host = target.connect.return_value
        lane = Mock()
        lane.active = Mock(container="web", data_set="current", is_update=False, state=InstanceState.RUNNING)
        lane.data_set.return_value.databases = [Mock(container="db")]
        lane.background_services = [Mock(container="jobs", instance="web")]
        containers = {name: Mock(id=name, attrs={"State": {"StartedAt": "original"}}) for name in ("web", "db", "jobs")}
        host.client.containers.get.side_effect = containers.__getitem__
        log = (
            b"2026-12-25 10:00:00,000 1 INFO sample odoo.http.server: 192.0.2.3 - - [date] "
            b'"GET /?private HTTP/1.1" 200 50 1 2.1 0.3 rw'
        )
        containers["web"].logs.side_effect = [BytesIO(log), BytesIO(log)]
        stop = int(datetime.now(UTC).timestamp()) // INTERVAL * INTERVAL
        history: metrics.History = {}
        with (
            patch.object(metrics, "lane_host", return_value=target),
            patch.object(metrics.ProductionStorage, "for_registration", return_value=Mock()),
            patch.object(metrics, "serving_lane", return_value=lane),
        ):
            for tick in range(stop - 2 * INTERVAL, stop + STEP, STEP):
                for part in containers.values():
                    part.stats.side_effect = None
                    part.stats.return_value = {
                        "read": datetime.fromtimestamp(tick, UTC).isoformat(),
                        "cpu_stats": {"cpu_usage": {"total_usage": tick * 100_000_000}},
                        "memory_stats": {"usage": 1048576, "limit": 2097152, "stats": {}},
                    }
                if tick == stop - INTERVAL - STEP:
                    containers["web"].stats.side_effect = OSError("private host error")
                metrics.collect(self.env, product.ids, history, tick, Event())
        failed, success = reversed(product["performance_ids"])
        self.assertTrue(failed.failed_at)
        self.assertFalse(failed.measurements)
        self.assertEqual(set(success.measurements["parts"]), {"Web", "Database", "Jobs"})
        self.assertNotIn("private", str(success.measurements))
        self.assertNotIn("192.0.2.3", str(success.measurements))
        self.assertIn("2400 ms", product["performance_lines"])
        self.assertNotIn("No complete readings", product["performance_lines"])

    def test_failed_collection_keeps_its_start_when_the_first_failed_interval_expires(self) -> None:
        product = self._product("unreachable")
        tick = int(datetime.now(UTC).timestamp()) // INTERVAL * INTERVAL
        first = tick - int(metrics.WEEK.total_seconds()) - INTERVAL
        with patch.object(metrics, "measure", side_effect=OSError):
            for when in (first, tick - INTERVAL, tick):
                metrics.collect(self.env, product.ids, {}, when, Event())
        metrics.expire(self.env, tick)
        start = datetime.fromtimestamp(first - INTERVAL, UTC)
        self.assertIn(eastern_time(start, datetime.now(UTC), show_date=True), product["performance_lines"])

    def test_a_host_sweep_excludes_other_hosts_and_prelaunch(self) -> None:
        prepared = [Mock(address=f"https://{label}.example.invalid") for label in ("east", "west")]
        for n, item in enumerate(prepared):
            item.name = f"sample-{n}"
        with patch.object(metrics.Host, "prepared", side_effect=prepared):
            host, other = self.env["launchplane.host"].create([{"name": item.name} for item in prepared])
        first, second, staging = [self._product(name) for name in ("live-a", "live-b", "before-launch")]
        staging["production_use"] = PRELAUNCH
        for product, owner in ((first, host), (second, other), (staging, host)):
            records(self.env, LaneRegistration).create([{"product_id": product.id, "host_id": owner.id, "name": "production"}])
        # The worker normally opens a separate transaction, which cannot see this test's uncommitted registrations.
        self.env.flush_all()
        registry = Mock()
        registry.cursor.return_value = nullcontext(self.env.cr)
        with patch.object(metrics, "collect") as collect:
            metrics.sweep(registry, Mock(id=host.id, is_default=False), {}, INTERVAL + STEP, Event())
            self.assertEqual(collect.call_args.args[1], first.ids)
