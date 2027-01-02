import errno
import json
import os
import socket
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientSession
from cryptography import x509
from markupsafe import escape
from odoo import api, fields, models, sql_db
from odoo.exceptions import AccessError, ValidationError
from odoo.orm.registry import Registry
from odoo.tests import TransactionCase
from psycopg2 import ProgrammingError
from werkzeug.datastructures import Headers

import launchplane.down_alert as down_alert
import launchplane.host_backup as host_backup
from launchplane.act import HOST_OPERATOR, LaneDescription, Status
from launchplane.control_release import PRODUCT
from launchplane.down_alert import eastern_time
from launchplane.git_work import MERGING_HELD, FinishedChanges, WaitingIssue, WaitingOn, WorkCounts
from launchplane.host_backup import BackupStatus
from launchplane.host_tls import RENEW_BEFORE, ServerCertificate
from launchplane.instance import (
    DataSet,
    InstanceState,
    LoadedRoute,
    OnHost,
    ProxySeen,
    Reading,
    RouteStatus,
    RunningInstance,
    Verdict,
    WrittenRoute,
    web_address_of,
)
from launchplane.judge import Condition, Finding, Judgement, Kind, Shown, Standing, WebAddressJudged, Work
from launchplane.outside_watch import HISTORY as OUTSIDE_HISTORY
from launchplane.product import Database
from launchplane.product import Product as ProductSpec
from launchplane.proxy import BACK_SOON_BODY, public_lane_url
from launchplane.public_check import REFERENCE, Outcome, PublicAddressError, Result, public_url
from launchplane.record import Gate, Stands
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer, running_answer
from launchplane.steps import Outcome as MoveOutcome
from launchplane.telling import Witness
from launchplane.updating import NOT_FINISHED
from launchplane.worker import Worker

from .. import (
    boundary,
    decisions,
    event_intake,
    failed_releases,
    holds,
    home,
    inventory,
    moves,
    operations,
    preview_idle,
    release_reviews,
    reports,
    requests,
    snapshot_retention,
    store,
    work_counts,
)
from .. import models as lane_models
from ..backups import Backup, BackupHealth, BackupReading
from ..boundary import process_secrets
from ..hosts import Host, HostRecord
from ..inventory import InventoryAnswer, InventoryUnavailable, Snapshot
from ..moves import Moves
from ..reports import Product
from ..requests import LATE, SELF_RELEASE, LaneRegistration, MoveRequest, records
from ..reviews import ReleaseReview
from ..store import RequestStore

QUESTION = {
    "subject": "Move the launch to Friday?",
    "why": "The testers need one more day.",
    "choices": [
        {"label": "Move it", "outcome": "Launch moves to Friday.", "recommended": True, "reason": "Testers need the day."},
        {"label": "Keep Thursday", "outcome": "Launch stays on Thursday."},
    ],
    "senior": "Move it, and tell the testers today so nobody plans around Thursday.",
}


class TestHome(TransactionCase):
    def test_github_counts_require_the_directors_browser_session(self) -> None:
        product = self._product("with-github-work")
        product.description = {
            "publisher": {
                "repository": "example/shop",
                "workflow": ".github/workflows/build.yml",
                "image": "ghcr.io/example/shop",
            }
        }
        now = datetime.now(UTC)
        title = "Ticket visible only to the Director on this product page"
        groups: dict[WaitingOn, int] = {"nobody": 2, "you": 1, "client": 0, "agent": 0, "unknown": 0}
        saved = work_counts.CachedWork(
            newest=WorkCounts(
                at=now,
                issues=3,
                change=-1,
                changes=2,
                groups=groups,
                waiting_issues=(WaitingIssue(number=17, title=title, person="you"),),
                finished=FinishedChanges(waiting=1, reasons=("Merging is on hold",)),
            )
        )
        admin = self.env.ref("base.user_admin")
        request = SimpleNamespace(session=SimpleNamespace(uid=admin.id), httprequest=SimpleNamespace(headers=Headers()))
        with (
            patch.object(decisions, "http", SimpleNamespace(request=request)),
            patch.object(work_counts, "load_counts", return_value={"example/shop": saved}),
        ):
            self.assertIsNone(next(row["work"] for row in self._dashboard()["rows"] if row["id"] == product.id))
            director = self._director()
            row = next(row["work"] for row in self._dashboard()["rows"] if row["id"] == product.id)
            self.assertEqual(row["issues"], "3 issues")
            self.assertNotIn(title, str(row))
            breakdown = product.with_user(director)["site_issue_waits"]
            self.assertIn(title, breakdown)
            self.assertIn("2 not started", breakdown)
            self.assertIn("1 finished, waiting to merge", breakdown)
            self.assertIn("Merging is on hold", breakdown)
            self.assertIn("/pulls?", breakdown)
            request.httprequest.headers["Authorization"] = "Bearer fixture"
            self.assertIsNone(next(row["work"] for row in self._dashboard()["rows"] if row["id"] == product.id))
            product.invalidate_recordset(["site_issue_waits"])
            self.assertFalse(product.with_user(director)["site_issue_waits"])

    def test_issue_titles_are_escaped_and_only_exact_issues_link(self) -> None:
        now = datetime.now(UTC)
        waiting = tuple(
            WaitingIssue(
                number=number,
                title="<img src=x onerror=alert(1)>" if number == 1 else f"Issue {number}",
                person="you",
                since=now - timedelta(days=9) if number == 1 else None,
            )
            for number in range(1, 8)
        )
        groups: dict[WaitingOn, int] = {"you": 7, "agent": 1, "nobody": 1}
        reading = WorkCounts(at=now, issues=9, changes=0, groups=groups, waiting_issues=waiting)
        shown = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=reading), product_page=True)
        breakdown = work_counts.issue_breakdown(self.env, shown)
        self.assertIn('href="https://github.com/example/shop/issues/1"', breakdown)
        self.assertIn("&lt;img", breakdown)
        self.assertNotIn("<img", breakdown)
        self.assertEqual(breakdown.count('class="lp_issue_age"'), 1)
        visible, expanded = breakdown.split("<details", 1)
        self.assertEqual(visible.count("/issues/"), 4)
        hidden, footer = expanded.split("</details>")
        self.assertEqual(hidden.count("/issues/"), 3)
        self.assertEqual(footer.count("/issues?"), 1)
        self.assertEqual(breakdown.count("<a "), 8)

    def test_a_said_ready_change_stays_finished_when_the_worker_will_update_it(self) -> None:
        self.assertFalse(work_counts.change_still_needs_work(work_counts.BEHIND, "Change author"))
        self.assertTrue(work_counts.change_still_needs_work(work_counts.CHECKS_PENDING, "CI"))

    def test_home_has_no_work_line_without_a_source_repository(self) -> None:
        product = self._product("without-a-source-repository")
        self.assertIsNone(self._work_on_home(product, {}))

    def test_home_shows_a_work_read_failure_for_a_known_repository(self) -> None:
        product = self._product("github-read-failed")
        product.description = {
            "publisher": {
                "repository": "example/shop",
                "workflow": ".github/workflows/build.yml",
                "image": "ghcr.io/example/shop",
            }
        }
        failed_read = work_counts.CachedWork(newest=WorkCounts(at=datetime.now(UTC), changes=0))
        shown = self._work_on_home(product, {"example/shop": failed_read})
        self.assertTrue(shown and shown.get("issue_note"))

    def test_unreadable_github_keeps_recent_counts_with_one_age(self) -> None:
        now = datetime.now(UTC)
        before = WorkCounts(
            at=now - timedelta(minutes=7),
            issues=18,
            change=5,
            changes=4,
            finished=FinishedChanges(waiting=3, reasons=("Merging is on hold",)),
        )
        current = work_counts.CachedWork(newest=before).refreshed(WorkCounts(at=now))
        shown = work_counts.shown_counts(self.env, "example/shop", current)
        self.assertEqual(shown["issues"], "18 issues")
        self.assertEqual(shown["home_finished"], "3 finished changes waiting")
        self.assertEqual(shown["home_age"], "as of 7 min ago")
        expired = before.model_copy(update={"at": now - timedelta(hours=1)})
        self.assertEqual(
            work_counts.shown_counts(self.env, "example/shop", current.model_copy(update={"last_issues": expired}))["issue_note"],
            "Issues unavailable",
        )

    def test_home_omits_denied_issues_but_keeps_waiting_changes(self) -> None:
        now = datetime.now(UTC)
        older = WorkCounts(at=now - timedelta(minutes=7), issues=18, change=5)
        denied = WorkCounts(at=now, issues_denied=True, changes=0)
        cached = work_counts.CachedWork(newest=denied, last_issues=older)
        quiet = work_counts.shown_counts(self.env, "example/shop", cached)
        self.assertFalse(quiet["issues"] or quiet["trend"] or quiet["issue_note"] or quiet["home_age"] or quiet["home_finished"])

        denied.changes = 3
        denied.finished = FinishedChanges(waiting=3, reasons=(MERGING_HELD,))
        waiting = work_counts.shown_counts(self.env, "example/shop", cached)
        self.assertFalse(waiting["issue_note"])
        self.assertTrue(waiting["home_finished"])

        product = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=denied), product_page=True)
        self.assertTrue(product["issue_note"])
        self.assertIn(escape(product["issue_note"]), work_counts.issue_breakdown(self.env, product))

    def test_a_failed_finished_read_can_keep_the_previous_merge_hold(self) -> None:
        now = datetime.now(UTC)
        before = WorkCounts(
            at=now - timedelta(minutes=7),
            issues=18,
            changes=4,
            finished=FinishedChanges(waiting=3, reasons=("Merging is on hold",)),
        )
        current = work_counts.CachedWork(newest=before).refreshed(WorkCounts(at=now, issues=19, changes=4))
        shown = work_counts.shown_counts(self.env, "example/shop", current)
        self.assertEqual(shown["issues"], "19 issues")
        self.assertEqual(shown["home_finished"], "3 finished changes waiting")
        self.assertEqual(shown["home_age"], "as of 7 min ago")
        cleared = current.refreshed(WorkCounts(at=now, issues=19, changes=0))
        self.assertFalse(work_counts.shown_counts(self.env, "example/shop", cleared)["home_finished"])

    def test_home_omits_healthy_changes_and_flags_a_day_old_merge(self) -> None:
        now = datetime.now(UTC)
        recent = FinishedChanges(waiting=3, oldest=now - timedelta(hours=23))
        answer = WorkCounts(at=now, issues=2, change=0, changes=3, finished=recent)
        shown = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=answer))
        self.assertEqual(shown["issues"], "2 issues")
        self.assertFalse(shown["trend"])
        self.assertFalse(shown["home_finished"])
        self.assertFalse(shown["home_age"])
        answer.finished = recent.model_copy(update={"oldest": now - timedelta(hours=25)})
        shown = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=answer))
        self.assertEqual(shown["home_finished"], "3 finished changes waiting")

    def test_a_product_with_no_issues_or_changes_has_no_work_line(self) -> None:
        answer = WorkCounts(at=datetime.now(UTC), issues=0, change=0, changes=0)
        shown = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=answer))
        self.assertFalse(shown["issues"] or shown["issue_note"] or shown["home_finished"])
        product = work_counts.shown_counts(self.env, "example/shop", work_counts.CachedWork(newest=answer), product_page=True)
        self.assertFalse(work_counts.issue_breakdown(self.env, product))

    def test_home_warns_for_the_server_certificate_and_clears_after_renewal(self) -> None:
        row = self._external_host("release-host")
        now = datetime.now(UTC)
        expires_soon = now + timedelta(days=1)
        expires_later = now + RENEW_BEFORE * 2
        with TemporaryDirectory() as root:
            credentials = Path(root) / "current"
            credentials.mkdir()
            (credentials / "cert.pem").write_bytes(b"client certificate")
            (credentials / "executor.pem").write_bytes(b"executor certificate")
            (credentials.parent / "renewal.json").write_text(json.dumps({"checked": now.isoformat()}))
            host = Host(row.ids[0], "release-host", "tcp://release-host.test:2376", credentials)
            with (
                patch.object(inventory, "host_connection", return_value=host),
                patch.object(home, "host_connection", return_value=host),
                patch.object(x509, "load_pem_x509_certificate", return_value=SimpleNamespace(not_valid_after_utc=expires_later)),
                patch.object(x509, "load_der_x509_certificate", return_value=SimpleNamespace(not_valid_after_utc=expires_later)),
                patch.object(inventory, "server_certificate", return_value=ServerCertificate("", expires_soon, b"issuer")) as server,
                patch.object(inventory, "read_from_host", side_effect=InventoryUnavailable("Inventory offline")),
            ):
                answer = self._host(row)
                self.assertEqual(answer["name"], host.name)
                self.assertIn("expires", answer["warning"])
                server.return_value = ServerCertificate("", now + timedelta(days=2, hours=12), b"issuer")
                self.assertIn("expires", self._host(row)["warning"])
                server.return_value = ServerCertificate("", now + timedelta(days=5), b"issuer")
                self.assertFalse(self._host(row)["warning"])
                server.return_value = ServerCertificate("", expires_later, b"issuer")
                (credentials.parent / "renewal.json").write_text(
                    json.dumps({"checked": now.isoformat(), "error": "Renewal failed.", "due": expires_soon.isoformat()})
                )
                self.assertIn("Renewal failed.", self._host(row)["warning"])
                (credentials.parent / "renewal.json").write_text(json.dumps({"checked": now.isoformat()}))
                self.assertFalse(self._host(row)["warning"])

    def _product(self, name: str) -> Product:
        admin = self.env.ref("base.user_admin")
        return records(self.env, Product).create({"name": name, "client_id": admin["partner_id"].id, "responsible_id": admin.id})

    def _move(self, product: Product, **values: str | datetime | int | bool) -> MoveRequest:
        return records(self.env(context={"self_release": SELF_RELEASE}), MoveRequest).create(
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

    def _work_on_home(self, product: Product, cache: dict[str, work_counts.CachedWork]) -> dict[str, Any] | None:
        director = self._director()
        request = SimpleNamespace(session=SimpleNamespace(uid=director.id), httprequest=SimpleNamespace(headers=Headers()))
        with (
            patch.object(decisions, "http", SimpleNamespace(request=request)),
            patch.object(work_counts, "load_counts", return_value=cache),
        ):
            return next(row["work"] for row in self._dashboard()["rows"] if row["id"] == product.id)

    def _host(self, host: models.BaseModel) -> dict[str, Any]:
        admin = self.env.ref("base.user_admin")
        return records(self.env, home.HomeProduct).with_user(admin).home_host(host.ids[0])

    def _read_rows(self) -> list[dict[str, Any]]:
        products = records(self.env, Product).with_user(self.env.ref("base.user_admin")).search([])
        try:
            snapshot = inventory.read_snapshot(products.env)
        except InventoryUnavailable:
            snapshot = None
        return home.home_rows(products, snapshot, home.observe(snapshot))

    def test_home_draws_saved_facts_without_asking_a_server(self) -> None:
        host = self._external_host()
        site, broken = self._product("answering"), self._product("needs-help")
        site.public_address = "https://example.com"
        lanes = records(self.env, LaneRegistration)
        lanes.create(
            [
                {"product_id": row.id, "name": name, "host_id": host.id}
                for row in (site, broken)
                for name in ("testing", "production")
            ]
        )
        at = datetime.now(UTC).replace(microsecond=0)
        targets = home.production_targets(self.env)
        home.save_public_checks(self.env, targets, {site.ids[0]: home.ManagedCheck(Outcome.HEALTHY, at=at)})
        failed = self._move(broken, stands="working", waiting_for="Director", needs_operator=True, error="private-host-detail")
        target = Host(host.ids[0], "external-host", "tcp://external-host.test:2376", Path("/unused"))
        with (
            patch.object(moves, "request_host", return_value=target),
            patch.object(boundary, "call_operation") as history,
            patch.object(operations, "call_operation") as backups,
            patch.object(inventory, "call_operation") as reader,
            patch.object(inventory, "server_certificate") as certificate,
        ):
            dashboard = self._dashboard()
            for asked in (history, backups, reader, certificate):
                asked.assert_not_called()
        rows = {row["id"]: row for row in dashboard["rows"]}
        live = rows[site.id]["production"]
        self.assertEqual((live["label"], live["observed"]), (Outcome.HEALTHY, at.isoformat()))
        self.assertEqual(rows[site.id]["testing"]["label"], home.CHECKING)
        self.assertFalse(rows[site.id]["backup_status"])
        problem = rows[broken.id]["production"]
        self.assertEqual((problem["label"], problem["request"]["id"]), ("Stuck", failed.id))
        self.assertNotIn("private-host-detail", str(rows))
        self.assertIn(host.id, dashboard["hosts"])

    def test_home_names_each_hold_until_someone_ends_it_and_leaves_the_state_alone(self) -> None:
        site = self._product("held")
        site.public_address = "https://example.com"
        director, tester = (
            self.env["res.users"].create(
                {"name": name, "login": name, "group_ids": [fields.Command.link(self.env.ref(group).ids[0])]}
            )
            for name, group in (("Pat Pauser", "base.group_system"), ("Sam Tester", "launchplane.group_staff"))
        )
        at = datetime.now(UTC).replace(microsecond=0)
        home.save_public_checks(self.env, home.public_targets(self.env), {site.ids[0]: Result(Outcome.HEALTHY, at=at)})

        def shown() -> dict[str, Any]:
            return next(row for row in self._dashboard()["rows"] if row["id"] == site.id)

        self.assertFalse(shown()["holds"])
        site.with_user(director).write({"releases_held": True})
        store.set_testing_hold(self.env(user=tester.ids[0]), site.with_user(tester), True)
        long_ago = at - timedelta(days=400)
        site.sudo()["release_hold_since"] = long_ago.replace(tzinfo=None)
        held = shown()
        texts = held["holds"]
        self.assertEqual(held["production"]["label"], Outcome.HEALTHY)
        self.assertIn("Pat Pauser", texts["production"])
        self.assertIn(eastern_time(long_ago, at).partition(" at ")[0], texts["production"])
        self.assertIn("Sam Tester", texts["testing"])

        site.with_user(director).write({"label": "Renamed", "releases_held": True})
        self.assertEqual(site.sudo()["release_hold_since"], long_ago.replace(tzinfo=None))
        site.with_user(director).write({"releases_held": False})
        store.set_testing_hold(self.env, site, False)
        self.assertFalse(shown()["holds"])

    def test_a_hold_from_before_people_were_recorded_still_shows(self) -> None:
        site = self._product("held-earlier")
        site.write({"releases_held": True})
        site.sudo().write({"release_hold_since": False, "release_hold_by_id": False})
        text = holds.product_holds(site)[site.ids[0]]["production"]
        self.assertTrue(text)
        self.assertNotIn("False", text)

    def test_a_dead_server_leaves_another_servers_sites_alone(self) -> None:
        dead, answering = self._external_host("dead-host"), self._external_host("answering-host")
        site = self._product("split")
        lanes = records(self.env, LaneRegistration)
        lanes.create({"product_id": site.id, "name": "testing", "host_id": dead.id})
        lanes.create({"product_id": site.id, "name": "production", "host_id": answering.id})
        empty = inventory.read_hosts(self.env, set())

        def read(_env: object, _products: object, target: SimpleNamespace) -> Snapshot:
            if target.name == "dead-host":
                raise InventoryUnavailable
            return empty

        def connection(row: HostRecord) -> SimpleNamespace:
            return SimpleNamespace(name=row.name)

        with (
            patch.object(home, "host_connection", side_effect=connection),
            patch.object(inventory, "certificate_warning", return_value=""),
            patch.object(inventory, "read_from_host", side_effect=read),
        ):
            unread, answered = self._host(dead), self._host(answering)
            self._move(
                site, lane="testing", stands="working", waiting_for="Director", needs_operator=True, error="On the dead server"
            )
            with patch.object(boundary, "mask_history") as mask:
                self._host(answering)
                mask.assert_not_called()
        self.assertEqual((unread["read"], answered["read"]), (False, True))
        [part] = unread["rows"]
        self.assertEqual(part["testing"]["label"], home.UNKNOWN)
        self.assertNotIn("production", part)
        [part] = answered["rows"]
        self.assertNotIn("testing", part)
        self.assertNotEqual(part["production"]["label"], home.UNKNOWN)

    def test_home_names_the_operator_while_a_bridge_port_is_missing(self) -> None:
        reason = "The host's proxy has no port for bridge callers."
        product = self._product("first-bot-release")
        move = self._move(product, stands="working")
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with patch.object(store, "transaction", return_value=nullcontext(self.env)):
            store.leave_open(move["attempt_ids"].ids[0], reason, waiting_for=HOST_OPERATOR)
        move.waiting_since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        with patch.object(home, "executor_running", return_value=True):
            surface = home.lane_surface(None, False, move, home.DataHealth(False, "", ""), move.browse())
        self.assertEqual(surface, home.Surface("Waiting", reason, move.ids[0], HOST_OPERATOR, internal=True))

    def test_home_shows_when_a_waiting_release_goes_live(self) -> None:
        product = self._product("planned-release")
        planned = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=2)
        move = self._move(product, stands="waiting", release_at=planned)
        self.assertTrue(RequestStore.wait_for_release_time(move, planned - timedelta(hours=1)))
        with (
            patch.object(requests, "executor_running", return_value=True),
            patch.object(home, "executor_running", return_value=True),
        ):
            surface = home.lane_surface(None, False, move, home.DataHealth(False, "", ""), move.browse())
            self.assertIn(requests.client_time(product["client_id"], planned), surface.reason)
            self.assertEqual((surface.label, surface.request_id, surface.next_actor), ("Scheduled", move.ids[0], ""))
            unavailable = home.lane_surface(None, True, move, home.DataHealth(False, "", ""), move.browse())
            self.assertEqual(unavailable.label, home.UNKNOWN)

    def test_testing_data_age_uses_the_serving_copy_even_after_a_newer_refresh(self) -> None:
        product = self._product("testing-data-age")
        host = cast(HostRecord, self._external_host())
        name, owner = str(product.name), product.ids[0]
        key = name, "testing"
        records(self.env, LaneRegistration).create([{"product_id": owner, "name": "testing", "host_id": host.id}])
        now = datetime.now(UTC)
        self._move(product, lane="testing", ended_at=(now - timedelta(hours=1)).replace(tzinfo=None))
        refreshed = self._move(
            product, lane="testing", work=Work.REFRESH, ended_at=(now - timedelta(minutes=1)).replace(tzinfo=None)
        )
        generation = str(refreshed.generation)
        serving = RunningInstance(
            product=name,
            lane="testing",
            container="shop-serving",
            build="shop:serving",
            state=InstanceState.RUNNING,
            networks=(),
            data_set="from-backup",
            generation=generation,
        )
        address = web_address_of(*key)
        captured = now - timedelta(days=6)
        current = DataSet(
            product=name,
            lane="testing",
            data_set="from-backup",
            volumes=(),
            databases=(),
            networks=(),
            generation=generation,
            live_backup_at=captured,
        )
        another = current.model_copy(update={"data_set": "newer-unused", "live_backup_at": now})
        routed = ProxySeen(
            runs=True,
            back_soon_runs=True,
            written={address: WrittenRoute("not-serving", now)},
            loaded={address: LoadedRoute(serving.container, RouteStatus.ENABLED)},
        )
        observed = WebAddressJudged(
            web_address=address,
            product=name,
            lane="testing",
            sends_to_container=serving.container,
            answers=True,
            shows_back_soon_page=False,
            error=None,
            says="",
            standing=Standing.GOOD,
        )
        owners: dict[tuple[str, str, str], int] = {(*key, generation): owner}
        website = ProductSpec(database=Database(image="fixture-db"))
        for label, description, proxy, copy in (
            ("Data 6 days old", website, routed, current),
            ("Data age unknown", website, routed, current.model_copy(update={"live_backup_at": None})),
            ("", ProductSpec(), routed, current),
            ("", website, ProxySeen(runs=True, back_soon_runs=True), current),
        ):
            with self.subTest(label=label, route=proxy):
                part = serving.model_copy(update={"data_set": None}) if description.guest_backup_only else serving
                data_sets = [] if description.guest_backup_only else [copy, another]
                reading = Reading(now, proxy, OnHost([part], [], data_sets))
                status = Status(reading, [Judgement(reading.lane(*key), None, Condition.GOOD, (), {})], [observed])
                ages = inventory.serving_copy_ages(status, {key: owner}, owners, {key: LaneDescription(description, "/")})
                raw = running_answer(status).model_dump_json().encode()
                snapshot = Snapshot(raw, owners, {key: owner}, {key: "shop:serving"}, {}, {}, copy_ages=ages)
                answer = InventoryAnswer.from_snapshot(snapshot).model_dump_json()
                [row] = home.host_rows(product, host, InventoryAnswer.model_validate_json(answer).snapshot())
                self.assertEqual(row["testing"]["data_age"], label)
                self.assertEqual(row["testing"]["serving"], home.serving_name(refreshed))

    def test_data_age_counts_calendar_days_across_midnight_in_eastern_time(self) -> None:
        key = "shop", "testing"
        saved = datetime(2027, 1, 2, 4, 56, tzinfo=UTC)
        for at, words in (
            (datetime(2027, 1, 2, 4, 59, tzinfo=UTC), "Data from today"),
            (datetime(2027, 1, 2, 5, 0, tzinfo=UTC), "Data 1 day old"),
            (datetime(2027, 1, 7, 5, 0, tzinfo=UTC), "Data 6 days old"),
        ):
            with self.subTest(at=at):
                self.assertEqual(inventory.copy_age_line({key: saved}, key, at), words)

    def test_the_running_version_says_when_it_went_live_in_eastern_time(self) -> None:
        product, now = self._product("site"), datetime(2026, 12, 30, 20, 30, tzinfo=UTC)
        for ended, said in (
            ((2026, 12, 30, 5, 0), "Updated 12:00 AM"),
            ((2026, 12, 30, 4, 59), "Updated yesterday"),
            ((2026, 12, 27, 20, 0), "Updated Dec 27"),
            ((2025, 12, 27, 20, 0), "Updated Dec 27, 2025"),
        ):
            with self.subTest(said=said):
                move = self._move(product, ended_at=datetime(*ended, tzinfo=UTC).replace(tzinfo=None))
                keys = self._move(product, ended_at=now.replace(tzinfo=None))
                keys["settings_source_id"] = move
                self.assertEqual(home.updated_line(move, now), said)
                self.assertEqual(home.updated_line(keys, now), said, "New keys are no update.")

    def test_today_counts_each_updated_live_site_once_from_midnight_eastern(self) -> None:
        now = datetime(2026, 12, 30, 20, 30, tzinfo=UTC)
        today, before = datetime(2026, 12, 30, 5, 0, tzinfo=UTC), datetime(2026, 12, 30, 4, 59, tzinfo=UTC)
        twice, earlier, failed, control = (self._product(name) for name in ("twice", "earlier", "failed", PRODUCT))
        for site, stands, at in (
            (twice, "done", today),
            (twice, "done", now),
            (earlier, "done", before),
            (failed, "failed", today),
            (control, "done", now),
        ):
            self._move(site, stands=stands, ended_at=at.replace(tzinfo=None))
        # The lane worker takes this one up again by itself.
        again = self._move(twice, stands="failed", ended_at=today.replace(tzinfo=None), saved_error=NOT_FINISHED)
        again["replaced_by_id"] = self._move(twice, stands="waiting")
        products = records(self.env, Product).browse([site.ids[0] for site in (twice, earlier, failed, control)])
        self.assertEqual(home.updates_today(products, now), {"sites": 2, "failed": 1})
        self._move(failed, ended_at=now.replace(tzinfo=None), release_verdict=Verdict.COMMITTED)
        self.assertEqual(home.updates_today(products, now), {"sites": 3, "failed": 0}, "A later version settled it.")

    def test_testing_lookups_choose_the_dated_move_over_an_undated_one(self) -> None:
        product = self._product("testing-move-history")
        lane = records(self.env, LaneRegistration).create([{"product_id": product.id, "name": "testing"}])
        self._move(
            product,
            lane="testing",
            lane_id=lane.ids[0],
            ended_at=False,
            release_verdict=Verdict.COMMITTED,
            testing_settings_move=True,
        )
        moved = self._move(
            product,
            lane="testing",
            lane_id=lane.ids[0],
            ended_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1),
            release_verdict=Verdict.COMMITTED,
            testing_settings_move=True,
        )
        refreshed = self._move(product, lane="testing", lane_id=lane.ids[0], work=Work.REFRESH)
        self.assertEqual(home.serving_name(refreshed), home.serving_name(moved))
        self.assertEqual(store.testing_switch(product), moved)
        self.assertEqual(requests.last_settings_request(lane), moved)

    def test_the_control_update_date_and_tile_agree_with_outside_watch_history(self) -> None:
        product = self._product(PRODUCT)
        product.public_address = "https://launchplane.example.com"
        now = datetime.now(UTC).replace(microsecond=0)
        self._move(product, ended_at=False)
        earlier = now - timedelta(hours=2)
        for minutes in (60, 45, 30, 15):
            self._move(product, ended_at=(earlier + timedelta(minutes=minutes)).replace(tzinfo=None))
        serving = self._move(product, ended_at=now.replace(tzinfo=None))
        target = home.production_targets(self.env)[product.ids[0]]
        checked = (now - timedelta(seconds=5)).replace(tzinfo=None)
        down_since = checked - timedelta(minutes=5)
        public = records(self.env, home.PublicCheck).create(
            [
                {
                    "product_id": product.id,
                    "address": target.address,
                    "health_path": target.health_path,
                    "observed": checked,
                    "checked": checked,
                    "previous_observed": down_since,
                    "outcome": Outcome.HEALTHY,
                    "latest": True,
                }
            ]
        )
        expected = home.updated_line(serving, now)
        at = int(now.timestamp())
        with TemporaryDirectory() as folder, patch.object(host_backup, "STATUS_DIRECTORY", Path(folder)):
            history = Path(folder) / OUTSIDE_HISTORY
            for outcome, label, watched in (
                (Outcome.HEALTHY, Outcome.HEALTHY, "up"),
                (Outcome.DOWN, Outcome.DOWN, "down"),
                (Outcome.STUCK, home.UNKNOWN, "unknown"),
            ):
                with self.subTest(watched=watched):
                    reason = home.HOST_UNREAD if outcome == Outcome.STUCK else ""
                    public.write({"outcome": outcome, "reason": reason})
                    history.write_text(json.dumps({"looked": at, "seen": [[at - 3600, "up"], [at - 120, watched]]}))
                    dashboard = self._dashboard()
                    row = next(row for row in dashboard["rows"] if row["id"] == product.id)
                    self.assertEqual(dashboard["today"]["sites"], 1)
                    production = row["production"]
                    self.assertEqual(production["label"], label)
                    self.assertEqual(production["reason"], reason)
                    self.assertEqual(production["observed"], checked.replace(tzinfo=UTC).isoformat())
                    last_checked = down_since if outcome == Outcome.DOWN else checked
                    self.assertEqual(production["checked"], last_checked.replace(tzinfo=UTC).isoformat())
                    self.assertTrue(row["week"]["line"])
                    self.assertEqual(row["week"]["unsure"], watched != "up")
                    self.assertEqual(production.get("updated"), expected)

    def test_a_preview_that_was_taken_away_is_not_listed(self) -> None:
        product = self._product("site")
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": f"preview-{number}"} for number in (7, 8)])
        self._move(product, lane="preview-7", work=Work.RETIRE)
        row = next(row for row in self._read_rows() if row["id"] == product.id)
        self.assertEqual([card["lane"] for card in row["previews"]], ["preview-8"])

    def test_home_rereads_the_host_allowance_and_shows_an_unread_report(self) -> None:
        product = self._product(PRODUCT)
        product.backup_binding = "control"
        now = datetime.now(UTC)
        status = BackupStatus(
            subject="tank/product-production",
            checked_at=now,
            valid_until=now + timedelta(minutes=1),
            newest_at=now - timedelta(minutes=3, seconds=10),
            max_age_seconds=600,
        )
        with (
            TemporaryDirectory() as folder,
            patch.object(host_backup, "STATUS_DIRECTORY", Path(folder)),
            patch.dict(os.environ, {"LAUNCHPLANE_CONTROL_DATASET": status.subject}),
            patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("Bed unreachable")),
        ):
            path = Path(folder) / "control.json"
            for publication, expected in (
                (status, ("", "3 min ago", status.valid_until.isoformat())),
                (
                    status.model_copy(update={"max_age_seconds": 120}),
                    ("Backup overdue", "3 min ago", status.valid_until.isoformat()),
                ),
                (status.model_copy(update={"valid_until": now}), ("Backup unread", "", None)),
            ):
                path.write_text(publication.model_dump_json())
                row = next(row for row in self._read_rows() if row["id"] == product.id)
                self.assertEqual((row["backup_status"], row["backup"], row.get("backup_valid_until")), expected)

    def test_a_switch_makes_the_previous_production_subject_unread_until_republished(self) -> None:
        product = self._product("switching")
        product.backup_binding = "switching"
        now = datetime.now(UTC)
        status = BackupStatus(
            subject="tank/previous",
            checked_at=now,
            valid_until=now + timedelta(minutes=1),
            newest_at=now - timedelta(minutes=1),
            max_age_seconds=600,
        )
        observed = home.Observed(production_subjects={product.ids[0]: status.subject})
        with (
            TemporaryDirectory() as folder,
            patch.object(host_backup, "STATUS_DIRECTORY", Path(folder)),
            patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("Fixture inventory")),
            patch.object(home, "observe", return_value=observed),
        ):
            publication = Path(folder) / "switching.json"
            publication.write_text(status.model_dump_json())
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(row["backup_status"], "")
            observed.production_subjects[product.ids[0]] = "tank/next"
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(row["backup_status"], "Backup unread")
            self.assertEqual(row["backup"], "")
            self.assertIn("other data", row["backup_reason"])
            publication.write_text(status.model_copy(update={"subject": "tank/next"}).model_dump_json())
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(row["backup_status"], "")

    def test_empty_prelaunch_has_no_backup_warning_until_production_exists(self) -> None:
        product = self._product("new-site")
        product.write({"production_use": reports.PRELAUNCH, "description": {"database": {"image": "postgres:16"}}})
        records(self.env, LaneRegistration).create({"product_id": product.id, "name": "testing"})
        empty = inventory.read_hosts(self.env, set())
        with patch.object(inventory, "read_snapshot", return_value=empty):
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertFalse(row["backup_status"])
            self.assertFalse(row["testing"]["label"])
            empty.production_subjects[product.ids[0]] = "serving"
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertTrue(row["backup_status"])
            empty.production_subjects.clear()
            lane = records(self.env, LaneRegistration).create({"product_id": product.id, "name": "production"})
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertTrue(row["backup_status"])
            lane.unlink()
            self._move(product)
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(row["backup_status"], "Backup unread")
            self.assertEqual(row["testing"]["label"], "Backup overdue")

    def test_testing_backup_stays_current_after_a_refresh_during_a_scheduled_release(self) -> None:
        product = self._product("refreshed-while-scheduled")
        product.write({"production_use": reports.LIVE, "description": {"database": {"image": "postgres:16"}}})
        now = datetime.now(UTC)
        receipts = records(self.env, Backup).create(
            [
                {
                    "product_id": product.id,
                    "snapshot": f"production@{copy}",
                    "guid": copy,
                    "facts": {"data_set": "production"},
                    "captured_at": (now - ago).replace(tzinfo=None),
                    "received_at": now.replace(tzinfo=None),
                }
                for copy, ago in (("reviewed", timedelta(hours=1)), ("restored", timedelta(minutes=5)))
            ]
        )
        reviewed, restored = receipts
        release = self._move(product, stands="waiting", invited_at=now.replace(tzinfo=None))
        release["accepted_backup_id"] = reviewed
        observed = inventory.read_hosts(self.env, set())
        current = BackupReading(receipt_id=restored.ids[0], captured_at=now - timedelta(minutes=5), received_at=now)
        with patch.object(
            lane_models, "live_backups", return_value={product.id: BackupHealth(verified=[current], testing_replica_missing=False)}
        ):
            health = lane_models.data_health(product, observed)[product.ids[0]]
            self.assertFalse(health.status)
            self.assertTrue(health.backup_age)

    def _external_host(self, name: str = "external-host") -> models.BaseModel:
        with TemporaryDirectory() as root, patch.dict(os.environ, {"LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS": root}):
            prepared = Path(root) / "hosts" / name
            prepared.mkdir(parents=True)
            (prepared / "address").write_text(f"tcp://{name}.test:2376")
            (prepared / "current").symlink_to("fixture")
            return self.env["launchplane.host"].create({"name": name})

    def test_a_sites_page_asks_only_its_own_servers_and_none_its_reader_may_not_see(self) -> None:
        live, testing, former, elsewhere = (self._external_host(name) for name in ("live", "testing", "former", "elsewhere"))
        site, other, unplaced = (self._product(name) for name in ("own-site", "other-site", "unplaced-site"))
        records(self.env, LaneRegistration).create(
            [
                {"product_id": site.id, "name": "production", "host_id": live.id},
                {"product_id": site.id, "name": "testing", "host_id": testing.id},
                {"product_id": other.id, "name": "production", "host_id": elsewhere.id},
                {"product_id": other.id, "name": "testing", "host_id": live.id},
            ]
        )
        self._move(site)["host_id"] = former

        def asked(page: models.BaseModel, products: set[int] | None) -> set[str]:
            return {str(host.name) for host in inventory.inventory_hosts(self.env(context={"site_reading": page.id}), products)}

        self.assertEqual(asked(site, None), {"live", "testing", "former"})
        self.assertEqual(asked(other, {site.ids[0]}), {"live", "testing"})
        self.assertEqual(asked(unplaced, None), set())

    def test_a_sites_page_still_reads_its_records_while_its_servers_are_down(self) -> None:
        site = self._product("down-site")
        down = inventory.InventoryUnavailable("No answer.")
        read_hosts = inventory.read_hosts

        def read(env: api.Environment, products: set[int] | None) -> Snapshot:
            if products is None:
                raise down
            return read_hosts(env, products)

        page = SimpleNamespace(httprequest=SimpleNamespace(environ={}))
        with patch.object(inventory, "request", page), patch.object(inventory, "read_hosts", side_effect=read):
            with cast(TestCase, self).assertRaises(inventory.InventoryUnavailable):
                inventory.read_snapshot(self.env)
            shown = inventory.read_snapshot(self.env(context={"site_reading": site.id}))
        self.assertFalse(shown.lanes)

    def test_failed_first_move_suppresses_warnings_only_on_a_confirmed_empty_host(self) -> None:
        product = self._product("failed-start")
        product.write({"production_use": reports.PRELAUNCH, "description": {"database": {"image": "postgres:16"}}})
        host = self._external_host()
        lane = records(self.env, LaneRegistration).create({"product_id": product.id, "name": "production", "host_id": host.id})
        move = self._move(product, stands="failed")
        empty = inventory.read_hosts(self.env, set())
        checked = inventory.TestingObservation(data_sets={}, owners={}, proxy_runs=True)
        empty.testing[host.ids[0]] = checked

        def warning() -> str:
            return next(row["backup_status"] for row in self._read_rows() if row["id"] == product.id)

        with patch.object(inventory, "read_snapshot", return_value=empty):
            self.assertFalse(warning())
            partial = replace(empty, body=json.dumps(json.loads(empty.body) | {"host_errors": {"other": "offline"}}).encode())
            with patch.object(inventory, "read_snapshot", return_value=partial):
                self.assertFalse(warning())
            checked.proxy_runs = False
            self.assertTrue(warning())
            empty.testing.clear()
            self.assertTrue(warning())
            empty.testing[host.ids[0]] = checked
            checked.proxy_runs = True
            empty.production_subjects[product.ids[0]] = "serving"
            self.assertTrue(warning())
            empty.production_subjects.clear()
            lane.unlink()
            with patch.dict(os.environ, {"LAUNCHPLANE_DEFAULT_HOST": str(host["name"])}):
                self.assertFalse(warning())
                former = self._external_host("former-host")
                move.write({"host_id": former.id})
                self.assertTrue(warning())
                empty.testing[former.ids[0]] = checked
                self.assertFalse(warning())
                stored = DataSet(
                    product=str(product.name), lane="production", data_set="orphan", networks=(), volumes=("db",), databases=()
                )
                answer = RunningAnswer.model_validate_json(empty.body)
                remaining = replace(empty, body=answer.model_copy(update={"data_sets": [stored]}).model_dump_json().encode())
                with patch.object(inventory, "read_snapshot", return_value=remaining):
                    self.assertTrue(warning())
                move.write({"release_verdict": "committed", "stands": "done"})
                self.assertFalse(warning())

    def test_verified_testing_copy_does_not_prove_the_host_backup(self) -> None:
        product = self._product("unbound-backup")
        product["description"] = {"database": {"image": "postgres:16"}}
        with (
            patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("Fixture inventory")),
            patch.object(home, "data_health", return_value={product.id: home.DataHealth(False, "", "3 min ago")}),
        ):
            row = next(row for row in self._read_rows() if row["id"] == product.id)
        self.assertEqual((row["backup_status"], row["backup"]), ("Backup unread", ""))

    def test_testing_copy_status_is_only_shown_for_testing(self) -> None:
        product = self._product("testing-copy-status")
        model = records(self.env, lane_models.Lane)
        with (
            patch.object(inventory, "read_snapshot", return_value=None),
            patch.object(
                lane_models, "data_health", return_value={product.id: home.DataHealth(True, "Backup overdue", "3 min ago")}
            ),
        ):
            testing = model.new({"product_id": product.id, "lane": "testing"})
            production = model.new({"product_id": product.id, "lane": "production"})
            self.assertEqual((testing["backup_status"], testing["last_backup"]), ("Backup overdue", "3 min ago"))
            self.assertFalse(production["backup_status"])
            self.assertFalse(production["last_backup"])

    def test_home_distinguishes_prelaunch_from_live_without_changing_site_health(self) -> None:
        from ..reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, PRODUCTION_USES

        product = self._product("rehearsal")
        product.public_address = "https://example.com"
        at = datetime.now(UTC).replace(microsecond=0)
        home.save_public_checks(self.env, home.public_targets(self.env), {product.ids[0]: Result(Outcome.HEALTHY, at=at)})
        labels = dict(PRODUCTION_USES)
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("Offline")):
            for use in (PRELAUNCH, FIRST_LIVE_RELEASE, LIVE):
                product.production_use = use
                row = next(row for row in self._read_rows() if row["id"] == product.id)
                self.assertEqual(row["stage"], labels[use] if use != LIVE else "")
                self.assertEqual(row["production"]["label"], Outcome.HEALTHY)
            product.production_use = PRELAUNCH
            records(self.env, LaneRegistration).create({"product_id": product.id, "name": "testing"})
            self.assertNotIn(product.id, home.public_targets(self.env))

    def test_launchplane_is_up_for_whoever_reads_its_home_even_without_inventory(self) -> None:
        product = self._product(PRODUCT)
        product.label = "Control room"
        self._move(product, ended_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=400))
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("No configured host")):
            rows = self._read_rows()
        row = next(row for row in rows if row["id"] == product.id)
        self.assertRegex(row["production"]["updated"], "^Updated ")
        self.assertEqual(row["name"], product.label)
        self.assertEqual(product.name, PRODUCT)
        self.assertEqual(row["kind"], "Odoo")
        self.assertEqual(row["production"]["label"], "Healthy")
        with patch.object(home, "is_test_copy", return_value=True):
            self.assertEqual(next(row for row in self._read_rows() if row["id"] == product.id)["production"]["label"], "")
        self.assertFalse(row["previews"])
        self.assertIsNone(row["production"]["request"])

    def test_home_tells_of_a_github_change_only_when_launchplane_is_stuck_on_it(self) -> None:
        product = records(self.env, home.HomeProduct).with_user(self.env.ref("base.user_admin"))
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        wake = records(self.env, event_intake.SourceWake).create({"repository": "a/b", "repository_number": "1", "version": "1"})
        failing = "Waiting for a readable host for preview-7."
        for reason, minutes, stuck in (
            (False, 29, False),
            (False, 31, True),
            (failing, 31, True),
            (event_intake.SLEEPING_PREVIEW, 600, False),
            (event_intake.APPROVED_CHANGE, 600, False),
        ):
            with self.subTest(reason=reason, minutes=minutes):
                at = now - timedelta(minutes=minutes)
                wake.write({"reason": reason, "since": at})
                self.assertEqual(product.home_dashboard()["stuckWake"], at.replace(tzinfo=UTC).isoformat() if stuck else "")

        long_ago = now - timedelta(days=3)
        wake.write({"reason": event_intake.SLEEPING_PREVIEW, "since": long_ago})
        wake.follow({"reason": failing})
        self.assertFalse(product.home_dashboard()["stuckWake"], "Its first failure after a long sleep is not stuck.")
        wake.write({"since": long_ago})
        wake.follow({"reason": False})
        wake.follow({"reason": failing})
        self.assertTrue(product.home_dashboard()["stuckWake"], "Another change in between doesn't hide a lasting failure.")

    def test_a_site_that_has_not_moved_is_told_apart_from_one_that_runs_here(self) -> None:
        elsewhere, here = self._product("still-elsewhere"), self._product("runs-here")
        control = self._product(PRODUCT)
        elsewhere.public_address = "https://example.com"
        lanes = records(self.env, LaneRegistration)
        lanes.create([{"product_id": elsewhere.id, "name": "preview-7"}, {"product_id": here.id, "name": "production"}])
        rows = {row["id"]: row for row in self._read_rows()}
        self.assertEqual([rows[each.id]["moved"] for each in (elsewhere, here, control)], [False, True, True])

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

    def test_a_move_body_cannot_supply_the_backup_binding(self) -> None:
        answer = Moves().move("control", "testing", build="fixture", backup_binding="another-host")
        self.assertEqual(answer.status_code, 422)

    def test_a_public_success_never_hides_an_unread_managed_lane(self) -> None:
        product = self._product("external")
        product.public_address = "https://example.com"
        at = datetime.now(UTC).replace(microsecond=0)
        home.save_public_checks(self.env, home.public_targets(self.env), {product.ids[0]: Result(Outcome.HEALTHY, at=at)})
        with patch.object(inventory, "read_snapshot", side_effect=InventoryUnavailable("No configured host")):
            cell = next(row["production"] for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(cell["label"], "Healthy")
            self.assertEqual(cell["observed"], at.isoformat())
            self.assertEqual(cell["checked"], cell["observed"])
            self.assertEqual(cell["url"], product.public_address)
            product.public_address = "https://example.org"
            cell = next(row["production"] for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual(cell["label"], "")
            product.public_address = "https://example.com"
            host = self._external_host()
            product.host_id = host
            registrations = records(self.env, LaneRegistration)
            registrations.create({"product_id": product.id, "name": "testing", "host_id": host.id})
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual((row["production"]["label"], row["production"]["url"]), ("Healthy", product.public_address))
            self.assertEqual(row["testing"]["label"], home.UNKNOWN)

            registrations.create({"product_id": product.id, "name": "preview-7", "host_id": host.id})
            row = next(row for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual((row["production"]["label"], row["production"]["url"]), ("Healthy", product.public_address))
            [preview] = row["previews"]
            self.assertEqual((preview["name"], preview["url"]), ("PR #7", ""))

            registrations.create({"product_id": product.id, "name": "production", "host_id": host.id})
            number = product.ids[0]
            self.assertIn(number, home.public_targets(self.env))
            cell = next(row["production"] for row in self._read_rows() if row["id"] == product.id)
            self.assertEqual((cell["label"], cell["url"]), (home.UNKNOWN, ""))

    def test_both_routes_must_recover_before_the_director_gets_one_recovery(self) -> None:
        product = self._product("moved")
        product.write({"public_address": "https://moved.example.com", "description": {"health_path": "/ready"}})
        host = self._external_host()
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": "production", "host_id": host.id}])
        number = product.ids[0]
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        at = datetime.now(UTC).replace(microsecond=0)
        lane = MagicMock(a_move_is_at_work=False, in_maintenance=False, condition=Condition.GOOD, findings=[])
        address = MagicMock(answers=True, shows_back_soon_page=False, public_host="moved.example.com", error=None)
        check = home.LaneCheck(lane, address, None, at, serving=True, paused=False)
        observed = home.Observed(checks={(number, "production"): check})
        snapshot = Snapshot(b"", {}, {}, {}, {}, {})
        response: int | OSError = 200

        def visit(url: str, *, allow_redirects: bool) -> MagicMock:
            self.assertFalse(allow_redirects)
            status = 204 if url == REFERENCE else response
            if isinstance(status, OSError):
                raise status
            page = MagicMock()
            page.__aenter__.return_value.status = status
            page.__aenter__.return_value.headers = {}
            page.__aenter__.return_value.content.readexactly = AsyncMock(return_value=BACK_SOON_BODY.encode())
            return page

        def production_label() -> str:
            return next(row["production"]["label"] for row in self._read_rows() if row["id"] == number)

        def sweep(answer: int | OSError) -> str:
            nonlocal response
            response = answer
            current = observed.checks[number, "production"]
            current = replace(current, at=datetime.now(UTC))
            observed.checks[number, "production"] = current
            probe.reset_mock()
            home.sweep_public_checks(registry, Event())
            self.assertIn(f"{product.public_address}/ready", [call.args[0] for call in probe.call_args_list])
            return production_label()

        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
            patch.object(home, "host_connection"),
            patch.object(inventory, "read_inventory", return_value=snapshot),
            patch.object(inventory, "read_snapshot", return_value=snapshot),
            patch.object(home, "observe", return_value=observed),
            patch.object(ClientSession, "get", side_effect=visit) as probe,
        ):
            self.assertEqual(production_label(), home.UNKNOWN)
            for guard in ("release", "maintenance", "pause"):
                lane.a_move_is_at_work = address.shows_back_soon_page = guard == "release"
                lane.in_maintenance = guard == "maintenance"
                observed.checks[number, "production"] = replace(check, paused=guard == "pause")
                for _ in range(2):
                    self.assertNotEqual(sweep(503), Outcome.DOWN, guard)
                    self.assertEqual(home.latest_public_checks(self.env, [number])[number].outcome, Outcome.STUCK)
            observed.checks[number, "production"] = check
            self.assertEqual(sweep(401), Outcome.HEALTHY)
            address.answers = False
            self.assertEqual(production_label(), Outcome.DOWN)
            address.answers = True
            post.assert_not_called()
            self._check_route_notices(product, sweep, address, post)

    def _check_route_notices(
        self, product: Product, sweep: Callable[[int | OSError], str], address: MagicMock, post: MagicMock
    ) -> None:
        for fault in (socket.gaierror(), ssl.SSLCertVerificationError()):
            with self.subTest(fault=type(fault).__name__):
                post.reset_mock()
                self.assertEqual(sweep(fault), Outcome.DOWN)
                post.assert_not_called()
                self.assertEqual(sweep(fault), Outcome.DOWN)
                post.assert_called_once()
                address.answers = False
                self.assertEqual(sweep(fault), Outcome.DOWN)
                self.assertEqual(sweep(401), Outcome.DOWN)
                address.answers = True
                for label in ("Scheduled", "Release failed", ""):
                    with patch.object(home, "lane_surface", return_value=home.Surface(label)):
                        self.assertEqual(sweep(fault), Outcome.DOWN)
                post.assert_called_once()
                product.public_address = f"https://fixed-{type(fault).__name__.lower()}.example.com"
                self.assertEqual(sweep(401), Outcome.HEALTHY)
                self.assertEqual(sweep(401), Outcome.HEALTHY)
                self.assertEqual([call.args[-1] for call in post.call_args_list], [Outcome.DOWN, Outcome.HEALTHY])

    def test_a_broken_second_name_sends_one_message_and_leaves_the_site_up_before_and_after_a_move(self) -> None:
        product = self._product("two-names")
        product.write({"public_address": "https://shop.example.com", "description": {"production_alias": "side.example.com"}})
        number, host = product.ids[0], self._external_host()
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        broken: list[str] = []
        no_connection: list[str] = []
        server = Outcome.HEALTHY

        def visit(url: str, *, allow_redirects: bool) -> MagicMock:
            self.assertFalse(allow_redirects)
            if url in no_connection:
                raise OSError(errno.EMFILE, "Too many open files")
            page = MagicMock()
            reply = page.__aenter__.return_value
            reply.status, reply.headers = 204 if url == REFERENCE else 502 if url in broken else 401, {}
            return page

        def serving(*_: object) -> dict[int, home.ManagedCheck]:
            return {number: home.ManagedCheck(server)}

        def sweep(*failing: str, unread: tuple[str, ...] = ()) -> tuple[str, str]:
            broken[:] = [f"https://{name}.example.com" for name in failing]
            no_connection[:] = [f"https://{name}.example.com" for name in unread]
            home.sweep_public_checks(registry, Event())
            row = home.latest_public_checks(self.env, [number])[number]
            target = home.production_targets(self.env)[number]
            return str(row.outcome), home.second_name_problem(row, target, datetime.now(UTC))

        problem = "side.example.com: Site returned HTTP 502"
        message = f"{product.display_name}'s other address, side.example.com, isn't working. The site is up."
        history = records(self.env, home.PublicCheck).sudo()
        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
            patch.object(home, "read_managed_checks", side_effect=serving),
            patch.object(ClientSession, "get", side_effect=visit),
        ):
            for moved in (False, True):
                with self.subTest(moved=moved):
                    if moved:
                        lane = {"product_id": number, "name": "production", "host_id": host.id}
                        records(self.env, LaneRegistration).create(lane)
                    self.assertEqual(sweep(), (Outcome.HEALTHY, ""))
                    self.assertEqual(sweep("side"), (Outcome.HEALTHY, problem))
                    post.assert_not_called()
                    for _ in range(3):
                        self.assertEqual(sweep("side"), (Outcome.HEALTHY, problem))
                    self.assertEqual([call.kwargs["message"] for call in post.call_args_list], [message])
                    self.assertFalse(history.search([("product_id", "=", number), ("outcome", "!=", Outcome.HEALTHY)]))
                    self.assertEqual(sweep(), (Outcome.HEALTHY, ""))
                    post.assert_called_once()
                    post.reset_mock()
            for server, failing in ((Outcome.HEALTHY, "side"), (Outcome.HEALTHY, "side"), (Outcome.DOWN, "")):  # noqa: B007
                sweep(failing)
            server = Outcome.HEALTHY
            sweep("side")
            post.assert_called_once()
            sweep("side")
            self.assertEqual([call.kwargs["message"] for call in post.call_args_list], [message, message])
            sweep()
            post.reset_mock()
            self.assertEqual(sweep("side"), (Outcome.HEALTHY, problem))
            self.assertEqual(sweep(unread=("side",)), (Outcome.HEALTHY, ""))
            self.assertEqual(sweep("side"), (Outcome.HEALTHY, problem))
            post.assert_not_called()
            for _ in range(3):
                self.assertEqual(sweep("shop", "side"), (Outcome.DOWN, ""))
            self.assertEqual([call.args[-1] for call in post.call_args_list], [Outcome.DOWN])
            self.assertNotIn("side.example.com", post.call_args.kwargs["message"])

    def test_a_lost_server_sends_one_notice_while_its_public_page_still_answers(self) -> None:
        product = self._product("lost-server")
        product.public_address = "https://example.com"
        number, host = product.ids[0], self._external_host()
        records(self.env, LaneRegistration).create([{"product_id": number, "name": "production", "host_id": host.id}])
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)

        async def page_answers(_targets: object) -> dict[int, Result]:
            return {number: Result(Outcome.HEALTHY)}

        def sweep() -> home.PublicCheck:
            home.sweep_public_checks(registry, Event())
            return home.latest_public_checks(self.env, [number])[number]

        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
            patch.object(home, "host_connection"),
            patch.object(home, "check_products", side_effect=page_answers),
        ):
            with patch.object(inventory, "read_inventory", side_effect=InventoryUnavailable("unreachable")):
                first = sweep()
                self.assertEqual(home.check_surface(first).label, home.UNKNOWN)
                post.assert_not_called()
                first["previous_observed"] -= home.UNREAD_NOTICE_AFTER
                sweep()
                sweep()
                post.assert_called_once()
            back = home.ManagedCheck(Outcome.HEALTHY, at=datetime.now(UTC))
            with patch.object(home, "read_managed_checks", return_value={number: back}):
                sweep()
        self.assertEqual([call.args[-1] for call in post.call_args_list], [Outcome.STUCK, Outcome.HEALTHY])

    def test_a_waiting_release_behind_back_soon_keeps_the_directors_next_action(self) -> None:
        now = datetime.now(UTC)
        page = MagicMock(answers=False, shows_back_soon_page=True)
        # Production's own server doesn't see a release that runs under Testing's.
        closed = now - timedelta(minutes=3)
        for seen in (True, False):
            lane = MagicMock(a_move_is_at_work=seen, in_maintenance=True, in_maintenance_since=closed)
            check = home.LaneCheck(lane, page, None, now, serving=False, paused=False)
            waiting = home.managed_check(MagicMock(), check, 1, now, waiting=home.NEEDS_YOU)
            self.assertEqual((waiting.reason, waiting.back_soon_since), (home.NEEDS_YOU, closed))
            self.assertTrue(home.check_unread(waiting.reason))
            self.assertEqual(home.combined_check(waiting, Result(Outcome.STUCK, at=now)), waiting)
        # Closed with nobody to wait for is a pause on purpose, or a release under Testing's server. Both stay quiet.
        for on_purpose in (check, replace(check, paused=True)):
            waits = home.NEEDS_YOU if on_purpose.paused else ""
            paused = home.managed_check(MagicMock(), on_purpose, 1, now, waiting=waits)
            self.assertEqual(paused.reason, home.PAUSED_CHECK)
            self.assertFalse(home.check_unread(paused.reason))

    def test_a_live_site_that_its_update_keeps_on_back_soon_is_told_of(self) -> None:
        product, now, host = self._product("stuck"), datetime.now(UTC), self._external_host()
        number, page = product.ids[0], MagicMock(answers=False, shows_back_soon_page=True)
        move = self._move(product, stands="working")

        def check(minutes: int | None, *, began: int = 60, stopped: bool = True, **values: object) -> home.ManagedCheck:
            closed = now - timedelta(minutes=minutes) if minutes else None
            move.write(values)
            self.env.flush_all()
            started = [now.replace(tzinfo=None) - timedelta(minutes=began), move.id]
            self.env.cr.execute("UPDATE launchplane_attempt SET create_date = %s WHERE request_id = %s", started)  # pyright: ignore[reportUnknownMemberType]
            self.env.invalidate_all()
            # Until everything has stopped, Launchplane doesn't call the lane in maintenance, though visitors see the page.
            since = closed if stopped else None
            lane = MagicMock(a_move_is_at_work=True, in_maintenance=stopped, in_maintenance_since=since, back_soon_since=closed)
            seen = home.LaneCheck(lane, page, None, now, serving=False, paused=False)
            with (
                patch.object(home, "host_connection"),
                patch.object(home, "observe", return_value=home.Observed(checks={(number, "production"): seen})),
                patch.object(inventory, "read_inventory"),
            ):
                return home.read_managed_checks(self.env, host.ids[0], [number])[number]

        self.assertEqual(check(14).reason, home.WORK_UNDER_WAY, "An update may take this long.")
        self.assertEqual(check(600, began=14).reason, home.WORK_UNDER_WAY, "Someone had closed the site before.")
        self.assertEqual(check(None).reason, home.NEEDS_AGENT, "It switched, but the proxy never took the new route.")
        page.shows_back_soon_page = False
        self.assertEqual(check(16).reason, home.WORK_UNDER_WAY, "Visitors don't see Back soon.")
        self.assertIsNone(check(16, stopped=False, waiting_for="Director").back_soon_since)
        page.shows_back_soon_page = True
        self.assertEqual(check(16, stopped=False, waiting_for=False).back_soon_since, now - timedelta(minutes=16))

        records(self.env, LaneRegistration).create({"product_id": number, "name": "production", "host_id": host.id})
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
        ):
            # What the update says of itself changes with each try, and each try starts its own clocks again.
            for minutes, waiting_for in enumerate([False, "Launchplane", False, "Launchplane", False]):
                recent = datetime.now(UTC).replace(tzinfo=None)
                found = check(16, error=f"No room {minutes}.", waiting_for=waiting_for, waiting_since=recent)
                samples = {number: replace(found, at=now + timedelta(minutes=minutes))}
                home.record_production_checks(registry, home.production_targets(self.env), samples, Event())
        self.assertEqual(post.call_count, 1, "One message, however long it lasts.")
        self.assertIn("has been on Back soon since", post.call_args.kwargs["message"])
        self.assertIn(home.NEEDS_AGENT, post.call_args.kwargs["message"])

    def test_managed_bots_and_addressless_sites_keep_only_the_host_check(self) -> None:
        bot = self._product("private-bot")
        bot.write(
            {"description": {"single_instance": True, "health_path": "/heartbeat"}, "public_address": "https://bot.example.com"}
        )
        site = self._product("no-public-name")
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": "production"} for product in (bot, site)])
        self.assertTrue({bot.id, site.id}.isdisjoint(home.public_targets(self.env)))
        targets = home.production_targets(self.env)
        for product in (bot, site):
            self.assertIsInstance(targets[product.ids[0]], home.ManagedTarget)

    def test_live_address_is_checked_and_notifies_down_after_testing_is_registered(self) -> None:
        product = self._product("migration-fixture")
        product.public_address = "https://example.com"
        records(self.env, LaneRegistration).create({"product_id": product.id, "name": "testing"})
        number = product.ids[0]
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        at = datetime.now(UTC).replace(microsecond=0)
        samples = [{number: Result(Outcome.DOWN, at=at + timedelta(seconds=offset))} for offset in (0, home.PUBLIC_CHECK_INTERVAL)]
        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "check_products", side_effect=samples) as probe,
            patch.object(home, "post_notice", return_value=True) as post,
        ):
            home.sweep_public_checks(registry, Event())
            self.assertIn(number, probe.call_args.args[0] if probe.call_args else {})
            post.assert_not_called()
            home.sweep_public_checks(registry, Event())
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args, ("fixture-sender", product.display_name, Outcome.DOWN))
        self.assertEqual(home.latest_public_checks(self.env, product.ids)[number].outcome, Outcome.DOWN)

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
            cell = next(row["production"] for row in self._read_rows() if row["id"] == product.id)
        self.assertEqual(cell["label"], home.UNKNOWN)
        self.assertEqual(cell["observed"], (start + timedelta(seconds=30)).isoformat())
        self.assertEqual(cell["checked"], (start + timedelta(seconds=10)).isoformat())

    def _checking_tick(self, now: datetime, *, started: datetime | None = None) -> None:
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        stopped = Event()

        def finish_tick(_delay: float) -> bool:
            stopped.set()
            return True

        with (
            patch.object(self.env.cr, "commit"),
            patch.object(stopped, "wait", side_effect=finish_tick),
            patch.object(event_intake, "datetime") as clock,
            patch.object(preview_idle, "refresh_idle_previews"),
            patch.object(snapshot_retention, "prune_snapshots"),
            patch.object(release_reviews, "clear_recovered_rejections"),
        ):
            clock.now.side_effect = [started or now - timedelta(minutes=10), now]
            event_intake.run_housekeeping(registry, stopped)

    def test_silent_live_products_are_found_without_a_sweep_and_paused_sites_stay_quiet(self) -> None:
        old = datetime.now(UTC).replace(microsecond=0)
        now = old + timedelta(minutes=6)
        missing = self._product("Missing fixture")
        unseen = self._product("Never sampled fixture")
        prelaunch = self._product("Prelaunch fixture")
        self._product(PRODUCT)
        paused = self._product("Paused fixture")
        prelaunch.production_use = reports.PRELAUNCH
        missing.public_address = "https://example.com"
        home.save_public_checks(self.env, home.public_targets(self.env), {missing.ids[0]: Result(Outcome.HEALTHY, at=old)})
        missing.public_address = False
        host = self._external_host()
        registration = records(self.env, LaneRegistration).create(
            {"product_id": paused.id, "name": "production", "host_id": host.id}
        )
        lane = LaneAnswer(
            product=str(paused.name),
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
        check = home.LaneCheck(lane, None, None, old, serving=False, paused=True)
        paused_id = paused.ids[0]
        sample = home.managed_check(Snapshot(b"", {}, {}, {}, {}, {}), check, paused_id, old)
        home.save_public_checks(self.env, home.production_targets(self.env), {paused_id: sample})
        self.assertTrue({missing.id, unseen.id}.isdisjoint(home.production_targets(self.env)))

        with (
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
            patch.object(home, "read_managed_checks", return_value={paused_id: replace(sample, at=now)}) as read,
        ):
            with patch.dict(os.environ, {"LAUNCHPLANE_PRIVATE_WORKER_CHECK": "1"}):
                self._checking_tick(now)
            post.assert_not_called()
            self._checking_tick(now)
            self._checking_tick(now + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
            self.assertCountEqual([call.args[1] for call in post.call_args_list], [missing.display_name, unseen.display_name])
            self.assertEqual(read.call_args.args[1:], (host.id, {paused_id}))
            registration.unlink()
            self._checking_tick(now + timedelta(seconds=2 * home.PUBLIC_CHECK_INTERVAL))
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args.args[1], paused.display_name)
        for call in post.call_args_list:
            self.assertEqual(call.args[2], Outcome.STUCK)
            self.assertIn("Can't check", call.kwargs["message"])
            self.assertNotIn("down", call.kwargs["message"].lower())
        self.assertFalse(home.latest_public_checks(self.env, unseen.ids))

    def test_inconclusive_public_checks_report_a_gap_until_a_verdict_returns(self) -> None:
        old = datetime.now(UTC).replace(microsecond=0)
        now = old + timedelta(minutes=6)
        failures = {
            "Sweep failure fixture": "No public check",
            "Unread address fixture": "Public address or health path unavailable",
            "Failed reference fixture": "Internet check unavailable",
        }
        products: list[Product] = []
        for number, name in enumerate(failures):
            product = self._product(name)
            product.public_address = f"https://fixture-{number}.example.com"
            products.append(product)
        releasing = self._product("Releasing fixture")
        records(self.env, LaneRegistration).create({"product_id": releasing.id, "name": "production"})
        targets = home.production_targets(self.env)
        checked = {product.ids[0]: Result(Outcome.HEALTHY, at=old) for product in (*products, releasing)}
        home.save_public_checks(self.env, targets, checked)
        with (
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
        ):
            for _ in range(2):
                failed = {
                    product.ids[0]: Result(Outcome.STUCK, reason, at=now)
                    for product, reason in zip(products, failures.values(), strict=True)
                }
                failed[releasing.ids[0]] = home.ManagedCheck(Outcome.STUCK, at=now)
                home.save_public_checks(self.env, targets, failed)
                self._checking_tick(now)
                now += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
            self.assertCountEqual([call.args[1] for call in post.call_args_list], [p.display_name for p in products])
            for call in post.call_args_list:
                self.assertEqual(call.args[2], Outcome.STUCK)
                self.assertIn("Can't check", call.kwargs["message"])
            home.save_public_checks(self.env, targets, {product.ids[0]: Result(Outcome.DOWN, at=now) for product in products})
            self._checking_tick(now)
            self._checking_tick(now + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
        resumed = post.call_args_list[len(products) :]
        self.assertCountEqual([call.args[1] for call in resumed], [p.display_name for p in products])
        for call in resumed:
            self.assertIn("again", call.kwargs["message"])
            self.assertIn("again", call.kwargs["message"])
            self.assertNotIn("is back", call.kwargs["message"])

    def test_checks_have_stopped_when_a_live_site_goes_unchecked_and_none_is_finished(self) -> None:
        records(self.env, Product).search([]).write({"production_use": "prelaunch"})
        now = datetime.now(UTC).replace(microsecond=0)
        self._product("not-installed-yet")
        self.assertFalse(home.checks_have_stopped(self.env, now))
        first, second = self._product("first-site"), self._product("second-site")
        first.public_address = "https://first-site.example.com"
        records(self.env, LaneRegistration).create([{"product_id": second.id, "name": "production"}])
        self.assertTrue(home.checks_have_stopped(self.env, now), "A worker that never finished its first check is noticed.")

        healthy, unchecked = Result(Outcome.HEALTHY, at=now), Result(Outcome.STUCK, "No public check", at=now)
        paused, jobs_off = (Result(Outcome.STUCK, reason, at=now) for reason in (home.PAUSED_CHECK, home.JOBS_OFF))
        updating = Result(Outcome.STUCK, home.WORK_UNDER_WAY, at=now)
        for one, other, stopped in (
            (healthy, unchecked, False),
            (Result(Outcome.DOWN, "No answer", at=now), unchecked, False),
            (jobs_off, unchecked, False),
            (unchecked, unchecked, True),
            (unchecked, Result(Outcome.STUCK, home.HOST_UNREAD, at=now), True),
            (paused, unchecked, True),
            (paused, Result(Outcome.STUCK, home.LANE_UNVERIFIED, at=now), True),
            (paused, paused, False),
            (paused, updating, False),
            (paused, Result(Outcome.STUCK, home.NEEDS_YOU, at=now), False),
            (paused, Result(Outcome.STUCK, home.NEEDS_AGENT, at=now), False),
        ):
            with self.subTest(one=one.reason or one.outcome, other=other.reason):
                records(self.env, home.PublicCheck).search([]).unlink()
                results = {first.ids[0]: one, second.ids[0]: other}
                home.save_public_checks(self.env, home.production_targets(self.env), results)
                self.assertEqual(home.checks_have_stopped(self.env, now), stopped)
                self.assertTrue(home.checks_have_stopped(self.env, now + home.CHECK_FRESHNESS), "Old results count as unchecked.")

    def test_a_server_lost_after_a_long_pause_or_release_alerts_only_when_it_stays_lost(self) -> None:
        started = datetime.now(UTC).replace(microsecond=0)
        host = self._external_host()
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        for name, quiet in (
            ("paused", home.PAUSED_CHECK),
            ("releasing", home.WORK_UNDER_WAY),
            ("back-soon", home.SHOWS_BACK_SOON),
        ):
            with self.subTest(name):
                product = self._product(name)
                number = product.ids[0]
                records(self.env, LaneRegistration).create([{"product_id": number, "name": "production", "host_id": host.id}])
                targets = home.production_targets(self.env)
                at = started
                home.save_public_checks(self.env, targets, {number: home.ManagedCheck(Outcome.HEALTHY, at=at)})
                while at - started <= home.CHECK_GAP_GRACE:
                    at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
                    home.save_public_checks(self.env, targets, {number: home.ManagedCheck(Outcome.STUCK, quiet, at=at)})
                at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
                unread = home.ManagedCheck(Outcome.STUCK, home.HOST_UNREAD, at=at)
                with (
                    patch.object(self.env.cr, "commit"),
                    patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
                    patch.object(home, "post_notice", return_value=True) as post,
                ):
                    home.record_production_checks(registry, targets, {number: unread}, Event())
                    self._checking_tick(at)
                    lost = at
                    while at - lost < home.UNREAD_NOTICE_AFTER:
                        post.assert_not_called()
                        at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
                        home.record_production_checks(registry, targets, {number: replace(unread, at=at)}, Event())
                        self._checking_tick(at)
                    post.assert_called_once()
                    self.assertIn("server isn't answering", post.call_args.kwargs["message"])

    def test_check_gap_waits_through_restart_and_resumption_does_not_claim_recovery(self) -> None:
        old = datetime.now(UTC).replace(microsecond=0)
        now = old + timedelta(minutes=6)
        product = self._product("Recovering checker fixture")
        product.public_address = "https://example.com"
        number = product.ids[0]
        targets = home.public_targets(self.env)
        home.save_public_checks(self.env, targets, {number: Result(Outcome.HEALTHY, at=old)})
        with (
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", side_effect=[False, True, True]) as post,
        ):
            self._checking_tick(now, started=now - timedelta(minutes=2))
            post.assert_not_called()
            self._checking_tick(now)
            self._checking_tick(now + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args_list[0].kwargs["message"], post.call_args_list[1].kwargs["message"])
            records(self.env, LaneRegistration).create({"product_id": number, "name": "production"})
            managed_targets = home.production_targets(self.env)
            now += timedelta(seconds=2 * home.PUBLIC_CHECK_INTERVAL)
            unread = home.ManagedCheck(Outcome.STUCK, home.HOST_UNREAD, at=now)
            home.save_public_checks(self.env, managed_targets, {number: unread})
            self._checking_tick(now)
            self.assertEqual(post.call_count, 2)
            now += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
            home.save_public_checks(self.env, managed_targets, {number: home.ManagedCheck(Outcome.DOWN, at=now)})
            self._checking_tick(now)
            self._checking_tick(now + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
        self.assertEqual(post.call_count, 3)
        resumed = post.call_args.kwargs["message"]
        self.assertIn("again", resumed)
        self.assertIn("again", resumed)
        self.assertNotIn("is back", resumed)

    def test_every_failed_release_sends_one_message_that_says_what_runs(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        ended = now.replace(tzinfo=None) - timedelta(seconds=20)
        failed: dict[str, Any] = {"stands": "failed", "ended_at": ended, "release_verdict": Verdict.NONE}

        targets: dict[int, home.Target] = {}

        def site(name: str, outcome: Outcome | None = Outcome.HEALTHY, **values: Any) -> str:  # noqa: ANN401
            product = self._product(name)
            baseline, tested = self._move(product), self._move(product, lane="testing")
            review = records(self.env, ReleaseReview).create(
                {
                    "product_id": product.id,
                    "client_id": product["client_id"].id,
                    "testing_id": tested.id,
                    "baseline_id": baseline.id,
                    "build": "fixture",
                    "changes": "Faster search",
                    "invited_at": ended,
                }
            )
            self._move(product, **failed)["release_review_id"] = review
            row = records(self.env, MoveRequest).search([("release_review_id", "=", review.id)])
            row.write(values)
            if outcome:
                product.public_address = f"https://{name.lower().replace(' ', '-')}.example.com"
                target = {product.ids[0]: home.production_targets(self.env)[product.ids[0]]}
                if outcome is Outcome.HEALTHY:
                    targets.update(target)
                home.save_public_checks(self.env, target, {product.ids[0]: Result(outcome, at=now)})
            return str(product.display_name)

        committed: dict[str, Any] = {"release_verdict": Verdict.COMMITTED, "release_switch_sent": True}
        jobs_off = {"answer": {"outcome": MoveOutcome.BACKGROUND_SERVICE_FAILED}}
        expected = {
            site("Kept fixture"): failed_releases.EARLIER,
            site("Cancelled too late fixture", cancel_asked_at=ended): failed_releases.EARLIER,
            site("Switched fixture", **committed): failed_releases.UNKNOWN,
            site("Unchecked fixture", None): failed_releases.UNKNOWN,
            site("Jobs fixture", **jobs_off, **committed): failed_releases.JOBS_OFF,
        }
        site("Overtaken fixture")
        # Neither a later release that went back nor new keys replaced the failed one, so it still reports.
        expected |= {site(name): failed_releases.EARLIER for name in ("Went back fixture", "New keys fixture")}
        products = {str(row["display_name"]): row for row in records(self.env, Product).search([])}
        overtaken = next(product for name, product in products.items() if name.startswith("Overtaken"))
        self._move(overtaken, release_verdict=Verdict.COMMITTED)
        older_keys = self._move(self._product("Older keys")).id
        laters: dict[str, dict[str, Any]] = {
            "Went back fixture": {"stands": "failed", "failure_notified": True},
            "New keys fixture": {"settings_source_id": older_keys},
        }
        for name, later in laters.items():
            product = records(self.env, Product).search([("name", "=", name)])
            self._move(product, release_verdict=Verdict.COMMITTED, **later)
        prelaunch = next(product for name, product in products.items() if name.startswith("Unchecked"))
        prelaunch.production_use = reports.PRELAUNCH
        late: dict[str, Any] = {"stands": "waiting", "ended_at": False, "waiting_for": "Release window", "waiting_since": ended}
        unstarted = site("Late fixture", **late, error=f"{LATE} Updates were paused.")
        passed_over = site("Passed over fixture", **late, error=f"{LATE} Updates were paused.")
        newer = records(self.env, Product).search([("name", "=", "Passed over fixture")])
        self._move(newer, release_verdict=Verdict.COMMITTED)
        site("Cancelled fixture", stands="cancelled", cancel_asked_at=ended)
        keys = site("Keys fixture", settings_source_id=self._move(self._product("Keys source")).id)
        again = self._move(self._product("Queued source"))
        site("Queued again fixture", replaced_by_id=again.id, error=NOT_FINISHED)
        site("Down fixture", Outcome.DOWN)
        found = home.latest_public_checks(self.env, records(self.env, Product).search([("name", "=", "Down fixture")]).ids)
        for check in found.values():
            check.notified_outcome = Outcome.DOWN.value
        posted: list[tuple[str, str]] = []

        def deliver(*_args: object, message: str, link: str) -> bool:
            posted.append((message, link))
            return len(posted) > 1

        with (
            patch.object(failed_releases, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "read_alert_webhook", return_value=""),
            patch.object(failed_releases, "post_notice", side_effect=deliver),
            patch.dict(os.environ, {"LAUNCHPLANE_NOTICE_ORIGIN": "https://launchplane.example.com"}),
        ):
            self._checking_tick(now)
            self._checking_tick(now)
            early = [message for message, _link in posted if "Unchecked" in message]
            for minutes in range(4, 12):
                home.save_public_checks(
                    self.env, targets, {number: Result(Outcome.HEALTHY, at=now + timedelta(minutes=minutes)) for number in targets}
                )
                self._checking_tick(now + timedelta(minutes=minutes))
        self.assertFalse(early, "The site's check hasn't had its say yet.")
        self.assertIn(posted[0], posted[1:], "It tries again until Discord takes it.")
        self.assertCountEqual(
            [message for message, _link in posted[1:]],
            [
                *(f"{name}'s release failed. {runs}" for name, runs in expected.items()),
                f"{keys}'s key change failed. {failed_releases.EARLIER}",
                f"{unstarted}'s release didn't start. Updates were paused. {failed_releases.EARLIER}",
                f"{passed_over}'s release didn't start. Updates were paused. {failed_releases.LATER}",
            ],
        )
        self.assertTrue(all(link.startswith("https://launchplane.example.com/odoo/") for _message, link in posted))

    def test_a_live_site_that_a_failed_release_left_closed_is_told_also_after_a_restart(self) -> None:
        product = self._product("shop")
        product.public_address = "https://shop.example.com"
        number, target = product.ids[0], home.production_targets(self.env)[product.ids[0]]
        move = self._move(product, stands="waiting", attempt_ids=False)
        lanes = MagicMock(move=MagicMock(side_effect=KeyError("unheard of")), is_closed=MagicMock(return_value=True))
        lanes.fence.return_value.verdict, lanes.clean_up.return_value = Verdict.NONE, []
        store = RequestStore(self.env.registry, Gate(process_secrets))
        closed, sent = datetime(2027, 1, 1, 20, 41, tzinfo=UTC), MagicMock()
        with patch.object(store, "transaction", side_effect=lambda: nullcontext(self.env)):
            taken = store.take_up(move.ids[0])
            if taken is None:
                raise AssertionError("The release did not start.")
            store.observe_pause(taken.attempt, True, closed)
            worker = Worker(store, lanes, MagicMock(secrets_seen=MagicMock(return_value=frozenset())))
            witness = Witness(generation=str(move.generation), attempt=taken.attempt)
            self.assertTrue(worker.ended_or_left_open(requests.as_request(move), taken.attempt, witness, again=False))
        move.invalidate_recordset()
        self.assertEqual((move.stands, lanes.move.call_count), ("failed", 2))

        look = datetime.now(UTC) + timedelta(seconds=1)
        home.save_public_checks(self.env, {number: target}, {number: Result(Outcome.STUCK, home.PAUSED_CHECK, at=look)})
        with (
            patch.object(failed_releases, "read_alert_webhook", return_value="https://discord.com/api/webhooks/fixture"),
            patch.object(home, "read_alert_webhook", return_value=""),
            patch.object(down_alert, "HTTPSConnection", sent),
            patch.dict(os.environ, {"LAUNCHPLANE_NOTICE_ORIGIN": "https://launchplane.example.com"}),
        ):
            sent.return_value.request.side_effect = OSError("Launchplane stopped while it sent this.")
            self._checking_tick(look)
            sent.return_value.request.side_effect, sent.return_value.getresponse.return_value.status = None, 204
            # Another worker knows only what is saved.
            self._checking_tick(look)
            self._checking_tick(look)
        self.assertEqual(sent.return_value.request.call_count, 2, "It is sent once it can be, and then no more.")
        content = json.loads(sent.return_value.request.call_args.args[2])["content"]
        self.assertRegex(
            content,
            r"^shop's release failed\. The site has been closed since .*3:41 PM ET\. Needs an agent\.\nhttps://launchplane\.",
        )

    def test_a_failed_key_change_is_told_and_those_from_before_this_version_stay_quiet(self) -> None:
        now = datetime.now(UTC)
        product = self._product("Keys site")
        source = self._move(product)
        at = now.replace(tzinfo=None) - timedelta(minutes=1)
        failed = self._move(product, stands="failed", ended_at=at, release_verdict=Verdict.NONE)
        failed["settings_source_id"] = source
        up = cast(home.PublicCheck, SimpleNamespace(observed=now.replace(tzinfo=None), outcome=Outcome.HEALTHY, reason=""))
        said = failed_releases.what_happened(failed), failed_releases.what_runs(failed, up, now)
        self.assertEqual(said, ("'s key change failed.", failed_releases.EARLIER))
        self.assertIn(failed, failed_releases.unreported_failures(self.env))
        path = Path(__file__).parents[1] / "upgrades/20.0.1.39.0/post-old-key-changes.py"
        self.env.flush_all()
        run_path(str(path))["migrate"](self.env.cr, "20.0.1.38.0")
        self.env.invalidate_all()
        self.assertNotIn(failed, failed_releases.unreported_failures(self.env))

    def test_a_closed_site_is_not_told_at_once_while_the_next_try_already_waits(self) -> None:
        now = datetime.now(UTC)
        at, product = now.replace(tzinfo=None), self._product("Tried again")
        failed: dict[str, Any] = {"stands": "failed", "release_verdict": Verdict.NONE}
        move = self._move(
            product, **failed, ended_at=at - timedelta(seconds=30), release_pause_observed_at=at - timedelta(minutes=9)
        )
        self._move(product, stands="waiting", attempt_ids=False)
        for minutes, is_told in ((0, False), (4, True)):
            look = now + timedelta(minutes=minutes)
            seen = SimpleNamespace(observed=look.replace(tzinfo=None), outcome=Outcome.STUCK, reason=home.PAUSED_CHECK)
            said = failed_releases.what_runs(move, cast(home.PublicCheck, seen), look)
            self.assertEqual("has been closed since" in (said or ""), is_told)

    def test_only_a_site_the_release_closed_itself_is_told_as_closed(self) -> None:
        now = datetime.now(UTC)
        at = now.replace(tzinfo=None)
        move = self._move(self._product("Paused"), stands="failed", ended_at=at - timedelta(minutes=4), release_verdict=Verdict.NONE)
        seen = cast(home.PublicCheck, SimpleNamespace(observed=at, outcome=Outcome.STUCK, reason=home.PAUSED_CHECK))
        self.assertEqual(
            failed_releases.what_runs(move, seen, now), failed_releases.UNKNOWN, "Someone may have closed it on purpose."
        )
        move.release_pause_observed_at = at - timedelta(minutes=5)
        for check in (seen, None):
            with self.subTest(checked=bool(check)):
                self.assertIn("has been closed since", failed_releases.what_runs(move, check, now) or "")

    def test_a_failed_release_waits_for_the_next_try_only_while_that_may_settle_what_runs(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        at = now.replace(tzinfo=None)
        earlier, unknown, later = failed_releases.EARLIER, failed_releases.UNKNOWN, failed_releases.LATER
        waits, switched = {"waiting_for": "Storage operator"}, {"release_switch_sent": True}
        jobs_off = {"answer": {"outcome": MoveOutcome.BACKGROUND_SERVICE_FAILED}}
        failed = {"stands": "failed", "release_verdict": Verdict.COMMITTED}
        # What the next request is, whether the failed one kept the earlier version, and what is said now and after 20 minutes.
        cases: dict[str, tuple[dict[str, Any], bool, str | None, str | None]] = {
            "under way": ({}, True, None, earlier),
            "under way after an unclear try": ({}, False, None, unknown),
            "cleaning up after its switch": (switched, True, None, unknown),
            "cleaning up after a wait": (switched | waits, True, None, unknown),
            "waiting before its switch": (waits, True, earlier, earlier),
            "waiting before its switch after an unclear try": (waits, False, unknown, unknown),
            "changing only keys": ({"settings_source_id": self._move(self._product("Keys")).id}, True, earlier, earlier),
            "only a restart": ({"work": Work.RESTART}, True, earlier, earlier),
            "live": ({"stands": "done", "release_verdict": Verdict.COMMITTED}, True, later, later),
            "live without its jobs": (failed | jobs_off, True, later, later),
            "gone back itself": (failed, True, earlier, earlier),
        }
        for name, (values, kept, at_once, after) in cases.items():
            product = self._product(f"Site {name}")
            row = self._move(product, stands="failed", ended_at=at - timedelta(seconds=30), release_verdict=Verdict.NONE)
            self._move(product, **({"stands": "working", "release_verdict": False} | values))
            with patch.object(failed_releases, "kept_the_old_version", return_value=kept):
                for minutes, says in ((0, at_once), (20, after)):
                    look = now + timedelta(minutes=minutes)
                    check = cast(home.PublicCheck, SimpleNamespace(observed=look.replace(tzinfo=None), outcome=Outcome.HEALTHY))
                    with self.subTest(next_try=name, minutes=minutes):
                        self.assertEqual(failed_releases.what_runs(row, check, look), says)

    def test_an_own_update_that_could_not_finish_says_so_once_while_the_new_version_works(self) -> None:
        now = datetime.now(UTC)
        product = self._product("Own fixture")
        product.name = failed_releases.CONTROL_PRODUCT
        waits: dict[str, Any] = {"stands": "working", "waiting_for": "Control administrator", "release_switch_sent": True}
        as_itself = records(self.env(context={"self_release": requests.SELF_RELEASE}), MoveRequest)
        row = as_itself.create(
            {"product": product.name, "product_id": product.id, "lane": "production", "work": "moving", "build": "fixture"}
        )
        other = self._product("Other fixture")
        posted: list[str] = []

        def deliver(*_args: object, message: str, link: str) -> bool:
            posted.append(message)
            self.assertIn("/odoo/", link)
            return posted.count(failed_releases.OWN_UPDATE) > 1 or message != failed_releases.OWN_UPDATE

        with (
            patch.object(failed_releases, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "read_alert_webhook", return_value=""),
            patch.object(failed_releases, "post_notice", side_effect=deliver),
            patch.dict(os.environ, {"LAUNCHPLANE_NOTICE_ORIGIN": "https://launchplane.example.com"}),
        ):
            for unlike in (
                {"release_switch_sent": False},
                {"waiting_for": "Launchplane"},
                {"waiting_for": False},
                {"stands": "done"},
            ):
                row.write(waits | unlike)
                self._checking_tick(now)
            self.assertFalse(posted, "The earlier version serves, it goes on by itself, or it has ended.")
            row.write(waits)
            long_ago = now.replace(tzinfo=None) - timedelta(hours=1)
            self._move(other, stands="failed", ended_at=long_ago, release_verdict=Verdict.NONE)
            for _tick in range(4):
                self._checking_tick(now)
            late = f"{other.display_name}'s release failed. {failed_releases.UNKNOWN}"
            self.assertEqual(posted, [failed_releases.OWN_UPDATE, late, failed_releases.OWN_UPDATE], "It holds up no other message.")
            row.write({"stands": "done", "failure_notified": False, "saved_answer": {"proxy_went_back": True}})
            for _tick in range(2):
                self._checking_tick(now)
            self.assertEqual(posted[3:], [failed_releases.OWN_PROXY])
            # A message that couldn't be sent is still sent when the next update has ended.
            row.failure_notified = False
            as_itself.create(
                {"product": product.name, "product_id": product.id, "lane": "production", "work": "moving", "stands": "done"}
            )
            self._checking_tick(now)
        self.assertEqual(posted[4:], [failed_releases.OWN_PROXY])

    def test_live_transition_gets_grace_and_leaving_live_resets_the_gap_notice(self) -> None:
        product = self._product("Newly live fixture")
        product.public_address = "https://example.com"
        old = datetime.now(UTC) - timedelta(minutes=10)
        home.save_public_checks(self.env, home.public_targets(self.env), {product.ids[0]: Result(Outcome.HEALTHY, at=old)})
        product.production_use = reports.PRELAUNCH
        product.production_use = reports.LIVE
        now = datetime.now(UTC)
        with (
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
        ):
            self._checking_tick(now)
            post.assert_not_called()
            self._checking_tick(now + timedelta(minutes=6))
            self.assertEqual(post.call_count, 1)
            product.production_use = reports.PRELAUNCH
            self._checking_tick(now + timedelta(minutes=7))
            self.assertEqual(post.call_count, 1)
            product.production_use = reports.LIVE
            self._checking_tick(now + timedelta(minutes=7))
        self.assertEqual(post.call_count, 2)
        self.assertEqual([call.args[2] for call in post.call_args_list], [Outcome.STUCK, Outcome.STUCK])

    def test_raw_home_shows_unknown_when_a_healthy_public_sample_ages_out(self) -> None:
        product = self._product("Old public fixture")
        product.public_address = "https://example.com"
        now = datetime.now(UTC).replace(microsecond=0)
        old = now - 2 * home.CHECK_FRESHNESS
        home.save_public_checks(self.env, home.public_targets(self.env), {product.ids[0]: Result(Outcome.HEALTHY, at=old)})
        with patch.object(inventory, "read_snapshot", return_value=None):
            card = next(row["production"] for row in self._read_rows() if row["id"] == product.id)
        self.assertEqual((card["label"], card["observed"]), (home.UNKNOWN, old.isoformat()))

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

    def test_two_workers_cannot_sample_the_same_database_at_once(self) -> None:
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = sql_db.db_connect(self.env.cr.dbname).cursor
        stop = Event()
        with ThreadPoolExecutor(max_workers=1) as other:

            def overlap(_registry: Registry, _stop: Event, _previous_sweep: datetime | None) -> None:
                other.submit(home.sweep_public_checks, registry, stop).result(timeout=10)

            with patch.object(home, "sample_public_checks", side_effect=overlap) as sample:
                home.sweep_public_checks(registry, stop)
                sample.assert_called_once()
            with patch.object(home, "sample_public_checks") as sample:
                home.sweep_public_checks(registry, stop)
                sample.assert_called_once()

    def _send_alert_samples(
        self, samples: list[tuple[Outcome, int]], post: MagicMock, *, origin: str = "https://control.example.invalid"
    ) -> Product:
        product = self._product("External site")
        product.public_address = "https://example.com"
        number = product.ids[0]
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        at = datetime.now(UTC).replace(microsecond=0)
        stop = Event()
        with (
            patch.object(self.env.cr, "commit"),
            patch.dict(os.environ, {"LAUNCHPLANE_NOTICE_ORIGIN": origin, "LAUNCHPLANE_PUBLIC_ORIGIN": "http://scratch.invalid"}),
            patch.object(home, "read_alert_webhook", return_value="test-sender"),
        ):
            for index, (outcome, calls) in enumerate(samples):
                result = {number: Result(outcome, at=at + timedelta(seconds=30 * index))}
                home.record_production_checks(registry, home.public_targets(self.env), result, stop)
                self.assertEqual(post.call_count, calls)
        return product

    def test_alert_retries_until_accepted_and_stuck_never_sends(self) -> None:
        samples = [
            (Outcome.DOWN, 0),
            (Outcome.STUCK, 0),
            (Outcome.DOWN, 0),
            (Outcome.DOWN, 1),
            (Outcome.STUCK, 1),
            (Outcome.DOWN, 2),
            (Outcome.DOWN, 2),
            (Outcome.HEALTHY, 3),
            (Outcome.HEALTHY, 3),
        ]
        with patch.object(home, "post_notice", side_effect=[False, True, True]) as post:
            product = self._send_alert_samples(samples, post)
        self.assertEqual([call.args[-1] for call in post.call_args_list], [Outcome.DOWN, Outcome.DOWN, Outcome.HEALTHY])
        action = self.env.ref("launchplane.action_products")
        for notice in post.call_args_list:
            self.assertEqual(notice.kwargs["link"], f"https://control.example.invalid/odoo/{action['path']}/{product.id}")

    def test_default_bed_sends_both_notices_without_scratch_proxy_links(self) -> None:
        samples = [(Outcome.DOWN, 0), (Outcome.DOWN, 1), (Outcome.HEALTHY, 2)]
        with patch.object(home, "post_notice", return_value=True) as post:
            self._send_alert_samples(samples, post, origin="")
        self.assertIn("1 minute", post.call_args.kwargs["message"])
        self.assertEqual(
            [(notice.args[-1], notice.kwargs["link"]) for notice in post.call_args_list],
            [
                (Outcome.DOWN, ""),
                (Outcome.HEALTHY, ""),
            ],
        )

    def test_recovery_discards_an_undelivered_down_without_sending_recovered(self) -> None:
        samples = [(Outcome.DOWN, 0), (Outcome.DOWN, 1), (Outcome.HEALTHY, 1), (Outcome.HEALTHY, 1)]
        with patch.object(home, "post_notice", return_value=False) as post:
            self._send_alert_samples(samples, post)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ("test-sender", "External site", Outcome.DOWN))

    def test_a_serving_site_without_jobs_sends_one_notice_until_the_jobs_return(self) -> None:
        product = self._product("job-site")
        number = product.ids[0]
        host = self._external_host()
        records(self.env, LaneRegistration).sudo().create([{"product_id": number, "name": "production", "host_id": host.id}])
        targets = home.production_targets(self.env)
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        missing = Finding(kind=Kind.NO_BACKGROUND_SERVICE, subject="site", sentence="Missing", shown=Shown.LEFT_UNFINISHED)
        lane = MagicMock(a_move_is_at_work=False, in_maintenance=False, findings=[missing])
        check = home.LaneCheck(lane, None, None, datetime.now(UTC), serving=True, paused=False)
        with (
            patch.object(self.env.cr, "commit"),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "post_notice", return_value=True) as post,
        ):

            def sample() -> None:
                result = home.managed_check(MagicMock(), check, number, check.at)
                home.record_production_checks(registry, targets, {number: result}, Event())

            sample()
            post.assert_not_called()
            until = check.at + 2 * home.UNREAD_NOTICE_AFTER
            while check.at < until:
                check = replace(check, at=check.at + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
                sample()
            post.assert_called_once()
            self.assertEqual(post.call_args.args[-1], Outcome.STUCK)
            self.assertIn("jobs", post.call_args.kwargs["message"])
            lane.findings.clear()
            check = replace(check, at=check.at + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL))
            sample()
            self.assertEqual(post.call_args.args[-1], Outcome.HEALTHY)

    def test_live_production_notices_distinguish_down_unread_and_recovery(self) -> None:
        product = self._product("managed-bot")
        product.label = "Managed Bot"
        title = "Add pickup dates"
        move = self._move(product, generation="accepted", saved_release_changes="Original request note")
        testing_request = self._move(product, lane="testing")
        move["release_review_id"] = self.env["launchplane.release.review"].create(
            {
                "product_id": product.id,
                "client_id": product["client_id"].id,
                "testing_id": testing_request.id,
                "build": move.build,
                "changes": f"{title}\nUpdated the pickup screen.",
                "invited_at": datetime.now(UTC).replace(tzinfo=None),
            }
        )
        later = self._move(product, build="sha256:" + "a" * 64, saved_release_changes="Later change")
        self.assertEqual(home.live_release_title(self.env, product.ids[0], str(later.generation)), later.saved_release_changes)
        for identifier in (later.build, f"Request {later.id}", "2026-12-21T07:00:00Z"):
            later.saved_release_changes = str(identifier)
            self.assertFalse(home.live_release_title(self.env, product.ids[0], str(later.generation)))
        host = self._external_host()
        lanes = records(self.env, LaneRegistration).sudo()
        lanes.create({"product_id": product.ids[0], "name": "production", "host_id": host.ids[0]})
        prelaunch = self._product("prelaunch-site")
        prelaunch.production_use = reports.PRELAUNCH
        lanes.create({"product_id": prelaunch.id, "name": "production", "host_id": host.ids[0]})
        testing = self._product("testing-site")
        for name in ("testing", "preview-1"):
            lanes.create({"product_id": testing.id, "name": name, "host_id": host.ids[0]})
        registry = MagicMock(spec=Registry)
        registry.cursor.side_effect = lambda: nullcontext(self.env.cr)
        start = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
        key: tuple[str, str] = str(product.name), "production"
        instance = InstanceAnswer(
            container="managed-bot-web",
            product=key[0],
            lane=key[1],
            state=InstanceState.STOPPED,
            generation="accepted",
            build="fixture:accepted",
            receives_visitors_for=web_address_of(*key),
            networks=(),
        )
        lane = LaneAnswer(
            product=key[0],
            lane=key[1],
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
        address = WebAddressJudged(
            web_address=web_address_of(*key),
            product=key[0],
            lane=key[1],
            sends_to_container=instance.container,
            answers=False,
            shows_back_soon_page=False,
            error=None,
            says="",
            standing=Standing.WRONG,
        )

        def sweep(read_at: datetime, previous: datetime | None = None) -> None:
            answer = RunningAnswer(
                read_at=read_at,
                instances=[instance],
                background_services=[],
                data_sets=[],
                networks=[],
                web_addresses=[address],
                lanes=[lane],
                requests=[],
                cancels=[],
            )
            builds: dict[tuple[str, str], str] = {key: instance.build} if address.answers and instance.build else {}
            read.return_value = Snapshot(
                answer.model_dump_json().encode(), {(*key, "accepted"): product.ids[0]}, {key: product.ids[0]}, builds, {}, {}
            )
            home.sweep_public_checks(registry, Event(), previous)

        with (
            patch.object(self.env.cr, "commit"),
            patch.dict(os.environ, {"LAUNCHPLANE_NOTICE_ORIGIN": "https://control.example.invalid"}),
            patch.object(home, "read_alert_webhook", return_value="fixture-sender"),
            patch.object(home, "host_connection"),
            patch.object(inventory, "read_inventory") as read,
            patch.object(home, "post_notice", return_value=True) as post,
        ):
            at = previous_sweep = first_down_at = start
            for step, guard in enumerate(("stale", "maintenance", "release", "paused", "back-soon", "", "")):
                at = start + timedelta(seconds=step * home.PUBLIC_CHECK_INTERVAL)
                if not guard and step == 6:
                    at += home.CHECK_FRESHNESS
                lane.in_maintenance = guard == "maintenance"
                lane.a_move_is_at_work = guard == "release"
                state = InstanceState.PAUSED if guard == "paused" else InstanceState.STOPPED
                instance = instance.model_copy(update={"state": state})
                address.shows_back_soon_page = guard == "back-soon"
                sweep(start - 2 * home.CHECK_FRESHNESS if guard == "stale" else at, previous_sweep)
                first_down_at = previous_sweep
                previous_sweep = at
                saved = home.latest_public_checks(self.env, [product.ids[0]])[product.ids[0]]
                self.assertEqual(saved.outcome, Outcome.STUCK if guard else Outcome.DOWN, guard)
                if guard in {"release", "back-soon"}:
                    self.assertEqual(saved.reason, home.WORK_UNDER_WAY if guard == "release" else home.SHOWS_BACK_SOON)
                    self.assertFalse(home.check_unread(saved.reason), guard)
                self.assertEqual(post.call_count, int(step == 6), guard)
            self.assertEqual(read.call_args.args[1], {product.ids[0]})
            self.assertEqual(post.call_args.args, ("fixture-sender", product.display_name, Outcome.DOWN))
            message = post.call_args.kwargs["message"]
            self.assertIn(f"{title}.", message)
            self.assertNotIn(str(instance.build), message)
            self.assertNotIn(first_down_at.isoformat(), message)
            self.assertEqual(post.call_args.kwargs["link"], f"https://control.example.invalid{home.HOME}?product={product.ids[0]}")

            at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
            targets = home.production_targets(self.env)
            read.side_effect = InventoryUnavailable("unreachable")
            unread = home.read_managed_checks(self.env, host.ids[0], targets)[product.ids[0]]
            read.side_effect = None
            for elapsed in range(
                0, int(home.UNREAD_NOTICE_AFTER.total_seconds()) + 2 * home.PUBLIC_CHECK_INTERVAL, home.PUBLIC_CHECK_INTERVAL
            ):
                samples = {product.ids[0]: replace(unread, at=at + timedelta(seconds=elapsed))}
                home.record_production_checks(registry, targets, samples, Event())
                self.assertEqual(post.call_count, 1 + int(timedelta(seconds=elapsed) >= home.UNREAD_NOTICE_AFTER))
            self.assertEqual(post.call_args.args[-1], Outcome.STUCK)
            self.assertIn("server", post.call_args.kwargs["message"])

            at += home.UNREAD_NOTICE_AFTER + timedelta(seconds=2 * home.PUBLIC_CHECK_INTERVAL)
            for _ in range(2):
                sweep(at)
                at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
                self.assertEqual(post.call_count, 2)
            instance = instance.model_copy(update={"state": InstanceState.RUNNING})
            address.answers, address.standing = True, Standing.GOOD
            for _ in range(2):
                sweep(at)
                at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
                self.assertEqual(post.call_count, 3)
            self.assertEqual(post.call_args.args[-1], Outcome.HEALTHY)

            self._check_release_waits(move, lane, post, at, sweep, address=address)
        history = records(self.env, home.PublicCheck).search([("product_id", "=", product.ids[0]), ("latest", "=", False)])
        self.assertEqual(set(history.filtered(lambda row: row.outcome == Outcome.DOWN).mapped("reason")), {home.SITE_UNREACHABLE})

    def _check_release_waits(
        self,
        move: MoveRequest,
        lane: LaneAnswer,
        post: MagicMock,
        at: datetime,
        sweep: Callable[[datetime], None],
        *,
        address: WebAddressJudged,
    ) -> None:
        for actor, switched in (("Director", True), (HOST_OPERATOR, False), ("Director", False)):
            move.write(
                {
                    "stands": "working",
                    "waiting_for": actor,
                    "needs_operator": actor == "Director",
                    "release_switch_sent": switched,
                    "release_verdict": Verdict.COMMITTED if switched else False,
                }
            )
            lane.a_move_is_at_work = True
            post.reset_mock()
            address.shows_back_soon_page = actor == "Director" and not switched
            started = at
            while at - started <= 2 * home.UNREAD_NOTICE_AFTER:
                sweep(at)
                self.assertEqual(post.call_count, int(at - started >= home.UNREAD_NOTICE_AFTER))
                at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
            self.assertEqual(post.call_args.args[-1], Outcome.STUCK)
            number = move["product_id"].ids[0]
            saved = home.latest_public_checks(self.env, [number])[number]
            self.assertTrue(saved.reason)
            self.assertIn(saved.reason, post.call_args.kwargs["message"])
            address.shows_back_soon_page = False
            address.answers, address.standing = False, Standing.WRONG
            for _ in range(2):
                sweep(at)
                at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)
            self.assertEqual(post.call_args.args[-1], Outcome.DOWN)
            self.assertIn(home.release_title(move), post.call_args.kwargs["message"])
            address.answers, address.standing = True, Standing.GOOD
            move.write({"stands": "done", "waiting_for": False, "needs_operator": False})
            lane.a_move_is_at_work = False
            sweep(at)
            self.assertEqual(post.call_args.args[-1], Outcome.HEALTHY)
            at += timedelta(seconds=home.PUBLIC_CHECK_INTERVAL)

    def test_a_moved_site_keeps_each_change_and_a_quick_restart_adds_none(self) -> None:
        product = self._product("moved")
        number, host = product.ids[0], self._external_host()
        records(self.env, LaneRegistration).create([{"product_id": number, "name": "production", "host_id": host.id}])
        targets = home.production_targets(self.env)
        start = datetime.now(UTC).replace(microsecond=0)
        up, down = (Outcome.HEALTHY, ""), (Outcome.DOWN, home.SITE_UNREACHABLE)
        unread = (Outcome.STUCK, home.HOST_UNREAD)
        times = [start + timedelta(seconds=step * home.PUBLIC_CHECK_INTERVAL) for step in range(8)]
        for at, (outcome, reason) in zip(times, (up, up, down, down, up, unread, unread, up), strict=True):
            home.save_public_checks(self.env, targets, {number: home.ManagedCheck(outcome, reason, at)}, previous_sweep=at)
        rows = records(self.env, home.PublicCheck).search([("product_id", "=", number), ("latest", "=", False)], order="observed")
        self.assertEqual(
            [(row.observed, row.outcome, row.reason or "") for row in rows],
            [(times[step].replace(tzinfo=None), *change) for step, change in ((0, up), (2, down), (4, up), (5, unread), (7, up))],
        )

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

    def test_an_address_without_https_is_refused_for_that_reason(self) -> None:
        product = self._product("external")
        with cast(TestCase, self).assertRaises(PublicAddressError) as wrong:
            public_url("testing.example.com")
        for typed in ("testing.example.com", "http://testing.example.com", "https://[testing.example.com"):
            for field in ("public_address", "testing_address", "preview_address"):
                with cast(TestCase, self).assertRaises(ValidationError) as refused, self.env.cr.savepoint():
                    product.write({field: typed})
                self.assertIn(str(wrong.exception), str(refused.exception))

    def test_lane_hostnames_are_unique_across_products_and_lanes(self) -> None:
        first, second = self._product("first-site"), self._product("second-site")
        first.public_address = "https://Shop.example.com:443/home"
        for record in (first, second):
            for field in ("testing_address", "preview_address"):
                with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
                    record.write({field: "https://shop.example.com/"})
        first.public_address = False
        second.testing_address = "https://shop.example.com/"
        with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
            first.public_address = "https://shop.example.com"

    def test_an_alias_needs_a_public_name_before_a_release_can_close_the_site(self) -> None:
        site = self._product("catalog")
        site.write({"public_address": "https://shop.example.org", "description": {"production_alias": "staff.example.net"}})
        with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
            site.public_address = False

    def test_an_alias_and_a_lane_cannot_claim_the_same_name_in_either_order(self) -> None:
        site, neighbor = self._product("catalog"), self._product("another")
        alias = "staff.example.org"
        address = f"https://{alias}/"
        description = {"production_alias": alias}
        site.write({"public_address": "https://shop.example.org", "description": description})
        neighbor.public_address = "https://another.example.org"
        for record in (site, neighbor):
            for field in ("public_address", "testing_address"):
                with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
                    record.write({field: address})
        with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
            neighbor.description = description
        site.description = {}
        neighbor.testing_address = address
        with cast(TestCase, self).assertRaises(ValidationError), self.env.cr.savepoint():
            site.description = description

    def _director(self) -> models.BaseModel:
        admin = self.env.ref("base.user_admin")
        admin.write({"group_ids": [fields.Command.link(self.env.ref("launchplane.group_director").ids[0])]})
        return admin

    def test_home_counts_open_questions_by_product_and_includes_steps_until_answered(self) -> None:
        director = self._director()
        product = self._product("with-questions")
        calm = self._product("without-questions")
        questions = records(self.env, decisions.Question).with_user(director)
        agent = self.env["res.users"].create(
            {"name": "Agent", "login": "home-agent", "group_ids": [fields.Command.set(self.env.ref("launchplane.group_agent").ids)]}
        )
        agent.write({"launchplane_seat_product_ids": [fields.Command.link(product.ids[0])]})
        first, second = questions.with_user(agent).create([QUESTION | {"product_id": product.id}] * 2).with_user(director)
        step = questions.with_user(agent).create(QUESTION | {"step": "45"}).with_user(director)
        request = SimpleNamespace(session=SimpleNamespace(uid=director.id), httprequest=SimpleNamespace(headers=Headers()))
        # noinspection PyUnresolvedReferences
        with patch.object(decisions, "http", SimpleNamespace(request=request)):
            counts = self._dashboard()["questions"]
            self.assertEqual(counts["total"], 3)
            self.assertEqual(counts["by_product"], {product.id: {"count": 2, "first": first.id}})
            settled = questions.with_user(agent).create(QUESTION | {"product_id": product.id}).with_user(director)
            settled.action_choose(0)
            self.assertEqual(self._dashboard()["questions"]["total"], 3)
            self.assertNotIn(calm.id, counts["by_product"])
            first.action_choose(0)
            self.assertEqual(self._dashboard()["questions"]["by_product"][product.id], {"count": 1, "first": second.id})
            second.message_post(body="Which Friday?", message_type="comment", subtype_xmlid="mail.mt_comment")
            self.assertEqual(self._dashboard()["questions"]["total"], 1)
            second.with_user(agent).message_post(body="This Friday.", message_type="comment", subtype_xmlid="mail.mt_comment")
            self.assertEqual(self._dashboard()["questions"]["total"], 2)
            second.action_choose(1)
            step.action_choose(0)
            self.assertEqual(self._dashboard()["questions"]["total"], 0)

    def test_home_question_read_failure_keeps_products_and_an_unknown_count(self) -> None:
        director = self._director()
        product = self._product("with-unread-questions")
        request = SimpleNamespace(session=SimpleNamespace(uid=director.id), httprequest=SimpleNamespace(headers=Headers()))
        # noinspection PyUnresolvedReferences
        with (
            patch.object(decisions, "http", SimpleNamespace(request=request)),
            patch.object(decisions.Question, "_read_group", side_effect=ProgrammingError("fixture read failed")),
        ):
            dashboard = self._dashboard()
        self.assertIn(product.id, {row["id"] for row in dashboard["rows"]})
        self.assertIsNone(dashboard["questions"]["total"])

    def test_home_question_data_requires_director_session_even_for_an_admin(self) -> None:
        admin = self.env.ref("base.user_admin")
        request = SimpleNamespace(session=SimpleNamespace(uid=admin.id), httprequest=SimpleNamespace(headers=Headers()))
        # noinspection PyUnresolvedReferences
        with patch.object(decisions, "http", SimpleNamespace(request=request)):
            self.assertIsNone(self._dashboard()["questions"])
            self._director()
            request.httprequest.headers["Authorization"] = "Bearer fixture"
            self.assertIsNone(self._dashboard()["questions"])

    def test_a_preview_opening_for_the_first_time_has_progress_before_it_answers(self) -> None:
        product = self._product("preview-opening")
        host = cast(HostRecord, self._external_host())
        lane = "preview-7"
        records(self.env, LaneRegistration).create([{"product_id": product.id, "name": lane, "host_id": host.id}])
        opening = self._move(product, lane=lane, stands="working")
        now = datetime.now(UTC)
        name, number = str(product.name), product.ids[0]
        address = WebAddressJudged(
            web_address=web_address_of(name, lane),
            product=name,
            lane=lane,
            sends_to_container=None,
            answers=False,
            shows_back_soon_page=False,
            error=None,
            says="",
            standing=Standing.WRONG,
        )
        reading = RunningAnswer(
            read_at=now,
            instances=[],
            background_services=[],
            data_sets=[],
            networks=[],
            web_addresses=[address],
            lanes=[
                LaneAnswer(
                    product=name,
                    lane=lane,
                    condition=Condition.WRONG,
                    work=Work.MOVE,
                    a_move_is_at_work=True,
                    in_maintenance=False,
                    in_maintenance_since=None,
                    findings=[],
                    problems=[],
                    release_under_way=[],
                    left_unfinished=[],
                    parts={},
                )
            ],
            requests=[],
            cancels=[],
        )
        snapshot = Snapshot(reading.model_dump_json().encode(), {}, {(name, lane): number}, {}, {}, {})
        [first] = home.host_rows(product, host, snapshot)[0]["previews"]

        self.assertEqual((first["label"], first["reason"]), ("Deploying", ""))
        opening.record_end(Stands.REPLACED)
        opening.flush_recordset(["stands", "ended_at"])
        retry = self._move(product, lane=lane, stands="working")
        [replacement] = home.host_rows(product, host, snapshot)[0]["previews"]
        with self.subTest(step="an earlier request never opened"):
            self.assertEqual((replacement["label"], replacement["reason"]), ("Deploying", ""))

        retry.record_end(Stands.DONE, {"attempt_ids": [fields.Command.clear()]})
        retry.flush_recordset(["stands", "ended_at"])
        update = self._move(product, lane=lane, stands="working")
        [down] = home.host_rows(product, host, snapshot)[0]["previews"]
        self.assertEqual((down["label"], down["reason"]), ("Down", home.SITE_UNREACHABLE))

        update.record_end(Stands.CANCELLED)
        update.flush_recordset(["stands", "ended_at"])
        self._move(product, lane=lane, work=Work.RETIRE)
        self._move(product, lane=lane, stands="working")
        [reopened] = home.host_rows(product, host, snapshot)[0]["previews"]
        with self.subTest(step="after removal"):
            self.assertEqual((reopened["label"], reopened["reason"]), ("Deploying", ""))

    def test_paused_preview_keeps_its_wake_link_and_shows_a_stuck_wake(self) -> None:
        product = self._product("idle-preview")
        number = 7
        lane = f"preview-{number}"
        now = datetime.now(UTC)
        self._move(product, lane=lane, work=Work.BEGIN_MAINTENANCE, preview_idle_before=now.replace(tzinfo=None))
        observed = LaneAnswer(
            product=str(product.name),
            lane=lane,
            condition=Condition.GOOD,
            work=None,
            a_move_is_at_work=False,
            in_maintenance=True,
            in_maintenance_since=now,
            findings=[],
            problems=[],
            release_under_way=[],
            left_unfinished=[],
            parts={},
        )
        check = home.LaneCheck(observed, None, None, now, serving=False, paused=False)
        state = home.Observed(checks={(product.ids[0], lane): check})
        data = lane_models.DataHealth(False, "", "")
        paused = home.product_row(product, state, {}, {}, {}, {}, data, None)["previews"][0]
        self.assertEqual(paused["label"], "Paused")
        self.assertEqual(paused["reason"], "")
        self.assertEqual(paused["url"], preview_idle.preview_link(str(product.name), number))

        wake = self._move(product, lane=lane, stands="waiting", work=Work.END_MAINTENANCE, error="Worker could not wake preview.")
        wake.needs_operator = True
        stuck = home.product_row(product, state, {}, {(product.ids[0], lane): wake}, {}, {}, data, None)["previews"][0]
        self.assertEqual(stuck["label"], "Stuck")
        self.assertEqual(stuck["request"]["id"], wake.id)
        self.assertEqual(stuck["url"], paused["url"])

    def test_a_private_bot_has_no_site_link_and_says_how_long_it_has_been_down(self) -> None:
        product = self._product("private-bot")
        product.write({"description": {"single_instance": True, "health_path": "/health", "port": 8787}})
        observed = LaneAnswer(
            product=str(product.name),
            lane="testing",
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
        address = WebAddressJudged(
            web_address=web_address_of(str(product.name), "testing"),
            product=str(product.name),
            lane="testing",
            sends_to_container="fixture",
            answers=True,
            shows_back_soon_page=False,
            error=None,
            says="",
            standing=Standing.GOOD,
        )
        testing = home.LaneCheck(observed, address, None, datetime.now(UTC), serving=True, paused=False)
        state = home.Observed(checks={(product.ids[0], "testing"): testing})
        data = lane_models.DataHealth(False, "", "")
        row = home.product_row(product, state, {}, {}, {}, {}, data, None)
        self.assertFalse(row["testing"]["url"])

        now = datetime.now(UTC)
        down = replace(testing, address=address.model_copy(update={"answers": False}), at=now)
        state = home.Observed(checks={(product.ids[0], "production"): down})
        naive = now.replace(tzinfo=None, microsecond=0)
        saved = {"product_id": product.id, "address": "https://down.example", "health_path": "/", "outcome": "Down", "latest": True}
        check = self.env["launchplane.public.check"].create(
            [saved | {"observed": naive, "previous_observed": naive - timedelta(hours=9)}]
        )
        for seen, since in ((naive, naive - timedelta(hours=9)), (naive - timedelta(hours=8), now.replace(tzinfo=None))):
            check["observed"] = seen
            live = home.product_row(product, state, {}, {}, {}, {}, data, cast(home.PublicCheck, check))["production"]
            self.assertEqual(
                (live["label"], live["checked"]),
                ("Down", since.replace(tzinfo=UTC).isoformat()),
                "Only an outage still going on tells when it began.",
            )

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
        products = {name: self._product(name) for name in ("outage", "failed-update", "stale-check", "rolling-out", "testing-first")}
        outside = products["testing-first"]
        outside.public_address = "https://example.com"
        home.save_public_checks(self.env, home.public_targets(self.env), {outside.ids[0]: Result(Outcome.HEALTHY, at=now)})
        records(self.env, LaneRegistration).create({"product_id": outside.id, "name": "testing"})
        working = self._move(products["rolling-out"], stands="working")
        answer.requests.append(requests.with_history(working))
        original = self._move(products["failed-update"], ended_at=now.replace(tzinfo=None))
        failed = self._move(products["failed-update"], stands="failed", release_original="failed-update-web")
        self._move(products["failed-update"], stands="cancelled")
        for name, product in products.items():
            lane_name = "testing" if product == outside else "production"
            key = name, lane_name
            addresses = answer.web_addresses
            answering = name not in {"outage", "testing-first"}
            host = web_address_of(*key)
            generation = original.generation if name == "failed-update" else working.generation if name == "rolling-out" else name
            part = InstanceAnswer(
                container=f"{name}-web",
                product=name,
                lane=lane_name,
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
                    lane=lane_name,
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
                    lane=lane_name,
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
            rows = {row["name"]: row for row in self._read_rows()}
        read.assert_called_once()
        self.assertEqual(rows["outage"]["production"]["label"], "Down")
        self.assertEqual(rows["testing-first"]["testing"]["label"], "Down")
        card = rows["testing-first"]["production"]
        self.assertEqual((card["label"], card["url"]), ("Healthy", outside.public_address))
        self.assertEqual(rows["failed-update"]["production"]["label"], "Release failed")
        self.assertEqual(rows["failed-update"]["production"]["updated"], home.updated_line(original, now.replace(tzinfo=UTC)))
        self.assertTrue(rows["failed-update"]["production"]["updated"], "The version still up says when it went live.")
        self.assertNotIn(original.display_name, str(rows))
        self.assertEqual(rows["failed-update"]["production"]["url"], public_lane_url(web_address_of("failed-update", "production")))
        self.assertEqual(rows["failed-update"]["production"]["request"]["id"], failed.id)
        self.assertEqual(rows["stale-check"]["production"]["label"], home.UNKNOWN)
        self.assertEqual(rows["stale-check"]["production"]["checked"], (now - timedelta(minutes=4)).isoformat())
        self.assertEqual(rows["rolling-out"]["production"]["label"], "Deploying")
        self.assertNotIn("private-image-hash", str(rows))
