import hashlib
import hmac
import json
import os
import secrets
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import HttpCase, tagged  # pyright: ignore[reportUnknownVariableType]

from launchplane.event_hint import EVENT_PATH
from launchplane.git_host import PreviewChange, PreviewChanges, Publication
from launchplane.host_secrets import HostSecrets
from launchplane.judge import Work
from launchplane.record import Gate, Stands

from .. import event_intake
from ..reports import Product
from ..requests import MoveRequest, records
from ..store import PreviewPaused, RequestStore


@tagged("post_install", "-at_install")  # pyright: ignore[reportUntypedClassDecorator]
class TestSourceEvents(HttpCase):
    def test_a_second_source_event_can_be_processed_while_housekeeping_is_blocked(self) -> None:
        from .. import (
            client_email,
            executor,
            home,
            hosts,
            key_files,
            late_releases,
            operations,
            preview_idle,
            proxy_updates,
            snapshot_retention,
        )
        from ..cli import lane_worker

        stopped, first_seen, next_seen = Event(), Event(), Event()
        housekeeping_started, allow_second = Event(), Event()
        first = event_intake.Wake("owner/first", 12, "first")
        second = event_intake.Wake("owner/second", 13, "second")

        def pending_wakes(_registry: object) -> list[event_intake.Wake]:
            if not first_seen.is_set():
                first_seen.set()
                return [first]
            allow_second.wait()
            return [second]

        def reconcile(_registry: object, wake: event_intake.Wake, _stopped: Event) -> str:
            if wake == second:
                next_seen.set()
                stopped.set()
            return ""

        def wait_for_end(_registry: object, ended: Event) -> None:
            ended.wait()

        def wait_for_housekeeping(*_args: object) -> None:
            housekeeping_started.set()
            allow_second.set()
            stopped.wait()

        def stop_worker() -> None:
            stopped.set()
            allow_second.set()

        watchdog = Timer(10, stop_worker)
        # The other threads can't open a database connection while this test holds its own.
        for module in (client_email, home):
            cast(TestCase, self).enterContext(patch.object(module, "open_own", return_value=""))
        cast(TestCase, self).enterContext(patch.object(key_files, "take_over_keys"))
        with (
            patch.object(lane_worker, "Event", return_value=stopped),
            patch.object(lane_worker, "Registry", return_value=self.env.registry),
            patch.object(lane_worker.signal, "signal"),
            patch.object(executor, "running_executor", side_effect=nullcontext),
            patch.object(hosts, "discover_hosts", return_value=[]),
            patch.object(client_email, "OTHER_SENDERS", []),
            patch.object(home, "run_public_checks") as public_checks,
            patch.object(operations, "serve_private_settings") as private_settings,
            patch.object(event_intake, "run_testing_updates", side_effect=wait_for_end),
            patch.object(event_intake, "WAKE_INTERVAL", 0),
            patch.object(event_intake, "pending_wakes", side_effect=pending_wakes),
            patch.object(event_intake, "reconcile", side_effect=reconcile),
            patch.object(event_intake, "waits_to_merge", return_value=False),
            patch.object(event_intake, "finish_wake"),
            patch.object(late_releases, "set_aside_late_releases"),
            patch.object(proxy_updates, "update_proxies"),
            patch.object(preview_idle, "refresh_idle_previews", side_effect=wait_for_housekeeping),
            patch.object(snapshot_retention, "prune_snapshots"),
            patch.object(event_intake, "refresh_idle_previews", side_effect=wait_for_housekeeping, create=True),
            patch.object(event_intake, "prune_snapshots", create=True),
        ):
            watchdog.start()
            try:
                lane_worker.LaneWorker.serve(self.env.registry.db_name)
            finally:
                stop_worker()
                watchdog.cancel()
                watchdog.join()
        self.assertTrue(housekeeping_started.is_set(), "The lane worker did not start housekeeping.")
        self.assertTrue(next_seen.is_set(), "Housekeeping blocked the next source event.")
        public_checks.assert_called_once()
        private_settings.assert_called_once()

    def test_private_worker_does_not_start_public_checks_or_serve_production_settings(self) -> None:
        from .. import executor, home, key_files, operations
        from ..cli import lane_worker

        cancelled = Event()
        cancelled.set()

        def wait_for_shutdown(_registry: object, stopped: Event) -> None:
            stopped.wait()

        cast(TestCase, self).enterContext(patch.object(key_files, "take_over_keys"))
        with (
            patch.dict(os.environ, {"LAUNCHPLANE_PRIVATE_WORKER_CHECK": "1"}),
            patch.object(lane_worker, "Registry", return_value=self.env.registry),
            patch.object(executor, "running_executor", side_effect=nullcontext) as running,
            patch.object(event_intake, "run_wakes", side_effect=wait_for_shutdown),
            patch.object(event_intake, "run_housekeeping", side_effect=wait_for_shutdown),
            patch.object(event_intake, "run_testing_updates") as testing_updates,
            patch.object(home, "run_public_checks") as public_checks,
            patch.object(operations, "serve_private_settings") as private_settings,
        ):
            lane_worker.LaneWorker.serve(self.env.registry.db_name, cancelled)

        running.assert_called_once()
        public_checks.assert_not_called()
        private_settings.assert_not_called()
        testing_updates.assert_not_called()

    def test_receiver_strips_key_file_whitespace_keeps_one_wake_and_rejects_unrelated_workflows(self) -> None:
        admin = self.env.ref("base.user_admin")
        product = records(self.env, Product).create(
            {
                "name": "event-site",
                "client_id": admin["partner_id"].id,
                "responsible_id": admin.id,
                "description": {
                    "publisher": {
                        "repository": "owner/event",
                        "workflow": ".github/workflows/build.yml",
                        "image": "ghcr.io/owner/event",
                    }
                },
            }
        )
        payload = {
            "action": "completed",
            "repository": {"id": 12, "full_name": "owner/event"},
            "workflow_run": {"path": ".github/workflows/build.yml", "event": "push"},
        }
        secret = secrets.token_hex(32).encode("ascii")
        wakes = records(self.env, event_intake.SourceWake)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "webhook"
            path.write_bytes(b" \t" + secret + b"\r\n")
            with patch.object(event_intake, "SECRET", path):
                body = json.dumps(payload).encode()
                headers = {"Content-Type": "application/json", "X-GitHub-Event": "workflow_run"}
                self.assertEqual(self.url_open(EVENT_PATH, data=body, headers=headers).status_code, 401)  # pyright: ignore[reportUnknownMemberType]
                self.assertFalse(wakes.search([]))
                for candidate in (payload | {"workflow_run": {"path": "other.yml", "event": "push"}}, payload, payload):
                    body = json.dumps(candidate).encode()
                    signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
                    reply = self.url_open(EVENT_PATH, data=body, headers=headers | {"X-Hub-Signature-256": signature})  # pyright: ignore[reportUnknownMemberType]
                    self.assertEqual(reply.status_code, 202 if candidate == payload else 200)
                wake = wakes.search([])
                self.assertEqual(len(wake), 1)
                self.assertEqual(wake.repository, "owner/event")
                with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
                    [first] = event_intake.pending_wakes(self.env.registry)
                    event_intake.finish_wake(self.env.registry, first, "Waiting for source")
                    self.assertFalse(event_intake.pending_wakes(self.env.registry))
                replay = self.url_open(EVENT_PATH, data=body, headers=headers | {"X-Hub-Signature-256": signature})  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(replay.status_code, 202)
                with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
                    [second] = event_intake.pending_wakes(self.env.registry)
                    event_intake.finish_wake(self.env.registry, first, "")
                    self.assertEqual(event_intake.pending_wakes(self.env.registry), [second])
                    changed = Publication(124, 1, "ghcr.io/owner/event")
                    previews = PreviewChanges([PreviewChange(7, "a" * 40, True)], set(), set())
                    client = Mock()
                    repository = client.rest.repos.get.return_value.parsed_data
                    repository.configure_mock(id=second.repository_id, full_name=second.repository, default_branch="main")
                    with (
                        patch.object(event_intake.git_host, "reader", return_value=nullcontext(client)),
                        patch.object(event_intake.EventSource, "previews", return_value=previews),
                        patch.object(event_intake, "open_preview_publication", return_value=changed),
                        patch.object(event_intake, "admit_event", side_effect=PreviewPaused(True)),
                        patch.object(event_intake, "WAKE_RETRY", timedelta()),
                    ):
                        reason = event_intake.reconcile(self.env.registry, second, Event())
                        event_intake.finish_wake(self.env.registry, second, reason)
                        self.assertFalse(event_intake.pending_wakes(self.env.registry))
                    wake = records(self.env, MoveRequest).create(
                        {"product": product.name, "product_id": product.id, "lane": "preview-7", "work": Work.END_MAINTENANCE}
                    )
                    store = RequestStore(self.env.registry, Gate(HostSecrets()))
                    with patch.object(store, "transaction", side_effect=lambda: nullcontext(self.env)):
                        taken = store.take_up(wake.ids[0])
                        if taken is None:
                            raise AssertionError("The preview wake was not taken up.")
                        self.assertTrue(store.end(taken.attempt, Stands.DONE, None, None))
                    event_intake.finish_wake(self.env.registry, second, "The earlier read still saw the pause")
                    [third] = event_intake.pending_wakes(self.env.registry)
                    self.assertEqual(third.repository, second.repository)
                    self.assertNotEqual(third.version, second.version)
                self.assertEqual(self.url_open("/requests").status_code, 401)  # pyright: ignore[reportUnknownMemberType]
