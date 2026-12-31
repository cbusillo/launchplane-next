from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase

from launchplane.docker_answers import NO_PRIVATE_NETWORK
from launchplane.record import RELEASE_HELD
from launchplane.steps import Outcome
from launchplane.updating import COPY_REFUSED

from ..home import move_surface
from ..requests import BACKING_UP


class TestReleaseProgress(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.recovery = import_module("odoo.addons.launchplane.recovery")
        # noinspection PyUnresolvedReferences
        executor = patch("odoo.addons.launchplane.requests.executor_running", return_value=True)
        self.executor = executor.start()
        self.addCleanup(executor.stop)  # pyright: ignore[reportUnknownMemberType]
        admin = self.env.ref("base.user_admin")
        product = self.env["launchplane.product"].create(
            [{"name": "example", "client_id": admin["partner_id"].id, "responsible_id": admin.id}]
        )
        values = {"product": product["name"], "product_id": product.id, "lane": "production", "work": "moving"}
        requests = self.env["launchplane.request"]
        target, source = requests.create(
            [dict(values, stands="done", saved_release_changes="Restore holiday hours."), dict(values, stands="done")]
        )
        self.started = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=2)
        self.wait = "The backup is still running."
        self.job: Any = requests.create(
            dict(
                values,
                stands="working",
                rollback_of_id=source.id,
                rollback_to_id=target.id,
                release_backup_task="example",
                waiting_for="Launchplane",
                waiting_since=self.started,
                error=self.wait,
                attempt_ids=[fields.Command.create({})],
            )
        )

    def test_new_observations_supersede_an_old_automatic_wait(self) -> None:
        eastern, progress = self.recovery.eastern, self.recovery.progress
        job = self.job
        now = datetime.now(UTC)
        source = job.rollback_of_id
        backup = progress(job, source, now, maintenance=False)
        self.assertNotIn(job.rollback_to_id.saved_release_changes, backup)
        self.assertNotIn(self.wait, backup)
        self.assertFalse(job.overdue)
        job.release_pause_observed_at = self.started
        updating = progress(job, source, None, maintenance=True)
        self.assertIn(eastern(self.started), updating)
        self.assertEqual(job.work_progress, updating)
        self.assertNotIn(self.wait, updating)
        self.assertNotEqual(updating, backup)
        job.write({"release_switch_sent": True, "release_pause_observed_at": False})
        opening = progress(job, source, None, maintenance=False)
        self.assertEqual(job.work_progress, opening)
        self.assertNotIn(self.wait, opening)
        self.assertNotIn(eastern(self.started), opening)
        self.assertNotEqual(opening, updating)
        job.write({"stands": "done", "ended_at": now.replace(tzinfo=None), "release_verdict": "committed"})
        self.assertNotEqual(job.work_progress, opening)
        self.assertTrue(job.work_progress)
        self.assertEqual(job.saved_error, self.wait)

    def test_attempt_after_a_storage_error_or_lifted_hold_uses_its_own_step(self) -> None:
        job = self.job
        for actor, reason in (("Storage operator", self.wait), ("Control administrator", RELEASE_HELD)):
            with self.subTest(actor=actor):
                job.attempt_ids[-1].ended_at = self.started
                job.write({"waiting_for": actor, "retry_at": self.started, "error": reason, "release_pause_observed_at": False})
                self.assertTrue(job.wait_reason)
                self.assertFalse(self.recovery.planned(job))
                job.write({"retry_at": False, "attempt_ids": [fields.Command.create({})]})
                job.release_pause_observed_at = self.started
                self.assertFalse(job.wait_reason)
                self.assertIn(self.recovery.eastern(self.started), job.work_progress)
                self.assertEqual(job.waiting_for, actor)
                self.assertEqual(job.saved_error, reason)

    def test_an_ordinary_update_and_an_inherited_closure_are_visible_without_changing_actions(self) -> None:
        job = self.job
        job.write({"rollback_to_id": False, "rollback_of_id": False})
        sites = import_module("odoo.addons.launchplane.sites")
        lane: Any = self.env["launchplane.lane"].new({"product_id": job.product_id.id, "lane": "production", "product": job.product})
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
            patch.object(self.recovery.inventory, "read_snapshot", return_value=None),
        ):
            reading = lane._recovery()
            self.assertFalse(reading.pending)
            shown = sites.recovery_values(reading)
            self.assertEqual(shown["site_details"], job.id)
            self.assertFalse(shown["site_stop"])
            self.assertEqual(shown["site_progress"], job.work_progress)
            closed = replace(reading, maintenance=True, pending=job, latest=job)
            self.assertIn(self.recovery.SITE_OFFLINE, sites.recovery_values(closed)["site_progress"])
            job.release_pause_observed_at = self.started
            observed = sites.recovery_values(closed)["site_progress"]
            self.assertNotIn(self.recovery.SITE_OFFLINE, observed)
            self.assertIn(self.recovery.eastern(self.started), observed)

    def test_an_operator_wait_beats_the_last_observed_stage(self) -> None:
        self.job.attempt_ids[-1].ended_at = self.started
        self.job.write({"release_pause_observed_at": self.started, "needs_operator": True, "waiting_for": "Director"})
        self.assertIn(self.wait, self.job.work_progress)
        self.assertFalse(self.recovery.planned(self.job))
        self.assertTrue(self.job.needs_operator)

    def test_an_update_the_server_had_no_room_for_says_so_without_the_server_s_own_words(self) -> None:
        job, source = self.job, self.job.rollback_of_id
        for plain in (NO_PRIVATE_NETWORK, COPY_REFUSED):
            with self.subTest(plain=plain):
                error = f"Going back stopped: {plain} driver failed programming example-data-7"
                job.write({"stands": "failed", "error": error, "answer": {"outcome": Outcome.NOT_UPDATED, "error": error}})
                shown = self.recovery.progress(job, source, datetime.now(UTC), maintenance=False)
                self.assertIn(plain, shown)
                self.assertNotIn("example-data-7", shown)

    def test_a_backup_for_testing_reads_as_stuck_only_once_it_hangs(self) -> None:
        waits = {"stands": "waiting", "retry_at": self.started, "waiting_since": self.started, "waiting_for": "Lane worker"}
        refresh: Any = self.job.create(
            {"product": "example", "product_id": self.job.product_id.id, "lane": "testing", "work": "refreshing", **waits}
        )
        refresh.error = BACKING_UP
        self.assertIsNone(move_surface(refresh))
        self.assertEqual(refresh.work_progress, BACKING_UP)
        refresh.waiting_since = self.started - timedelta(minutes=15)
        self.assertTrue(refresh.overdue)
        refresh.waiting_since = self.started
        refresh.error = "The server did not answer."
        self.assertTrue(refresh.overdue)

    def test_an_agents_error_stays_in_details_but_still_says_who_is_needed(self) -> None:
        self.job.attempt_ids[-1].ended_at = self.started
        self.job.write({"needs_operator": True, "waiting_for": "Storage operator"})
        self.assertNotIn(self.wait, self.job.work_progress)
        self.assertIn("agent", self.job.work_progress)
        self.job.waiting_for = "Director"
        self.assertIn(self.wait, self.job.work_progress)

    def test_cancel_hold_and_stopped_worker_keep_their_own_explanations(self) -> None:
        job = self.job
        self.executor.return_value = False
        self.assertIn(job.wait_reason, job.work_progress)
        self.assertNotEqual(job.work_progress, self.wait)
        self.executor.return_value = True
        job.attempt_ids[-1].ended_at = self.started
        job.write({"error": RELEASE_HELD, "waiting_for": "Control administrator", "retry_at": self.started})
        held = job.work_progress
        self.assertTrue(held)
        self.assertFalse(self.recovery.planned(job))
        job.cancel_asked_at = self.started
        self.assertNotEqual(job.work_progress, held)
        self.assertIn(self.recovery.eastern(self.started), job.work_progress)

    def test_only_readable_request_ids_reach_the_products_client(self) -> None:
        group = self.env.ref("launchplane.group_client")
        user = self.env["res.users"].create(
            {"name": "Client", "login": "progress-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        self.job.product_id.client_id = user["partner_id"]
        self.assertNotIn("work_progress", self.job.with_user(user).fields_get())
        with patch.object(type(self.env["bus.bus"]), "_sendone") as send:
            self.job.release_pause_observed_at = self.started
            self.assertTrue(any(call.args[0] == user and call.args[-1] == self.job.ids for call in send.call_args_list))
            self.job.release_client_id = self.env.ref("base.user_admin")["partner_id"]
            self.assertNotIn(self.job.id, self.job.with_user(user).search([]).ids)
            send.reset_mock()
            self.job.release_switch_sent = True
            self.assertFalse(any(call.args[0] == user for call in send.call_args_list))

    def test_bus_notifies_after_stage_changes_without_sending_work_or_diagnostics(self) -> None:
        with patch.object(type(self.env["bus.bus"]), "_sendone") as send:
            self.job.release_pause_observed_at = self.started
            messages = [call.args for call in send.call_args_list if call.args[1] == "launchplane.progress"]
            self.assertIn(self.env.ref("base.group_system"), [recipient for recipient, _, _ in messages])
            for _, _, payload in messages:
                self.assertEqual(payload, self.job.ids)
