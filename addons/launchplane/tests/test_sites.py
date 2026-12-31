from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase

from launchplane.down_alert import Outcome
from launchplane.guest_backup import Archive, Verification
from launchplane.instance import BACK_SOON
from launchplane.judge import Work

from ..home import PAUSED_CHECK, WORK_UNDER_WAY
from ..reports import LIVE, PRELAUNCH
from ..requests import LaneRegistration, records
from . import test_home


class TestSites(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.sites = import_module("odoo.addons.launchplane.sites")
        self.recovery = import_module("odoo.addons.launchplane.recovery")
        self.admin = self.env.ref("base.user_admin")
        group = self.env.ref("launchplane.group_client")
        self.client = self.env["res.users"].create(
            {"name": "Client", "login": "site-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        self.site: Any = self.env["launchplane.product"].create(
            [
                {
                    "name": "example",
                    "client_id": self.client["partner_id"].id,
                    "responsible_id": self.admin.id,
                    "public_address": "https://site.example.com",
                    "description": {"health_path": "/", "production_settings": {"MAIL_KEY": "mail-key"}},
                }
            ]
        )
        self.now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)

    def _own_server(self) -> models.BaseModel:
        host = test_home.TestHome._external_host(cast(test_home.TestHome, self), "own-server")  # pyright: ignore[reportPrivateUsage]
        records(self.env, LaneRegistration).create([{"product_id": self.site.id, "name": "production", "host_id": host.id}])
        return host

    def test_initial_read_is_local_and_does_not_present_old_success_as_current(self) -> None:
        site = self.site.with_user(self.admin)
        check: Any = self.env["launchplane.public.check"].create(
            [
                {
                    "product_id": site.id,
                    "address": site.public_address,
                    "health_path": "/",
                    "observed": self.now,
                    "checked": self.now,
                    "latest": True,
                    "outcome": Outcome.HEALTHY,
                }
            ]
        )
        worker = MagicMock()
        with (
            patch.multiple(self.sites, request=True, signed_in_director=lambda: True, call_operation=worker),
            patch.object(self.sites.inventory, "read_snapshot") as read,
        ):
            row = site.read(["site_read", "site_check", "site_keys", "site_updates", "site_live", "site_update"])[0]
            self.assertTrue(row["site_check"])
            self.assertEqual(row["site_keys"], "mail-key")
            self.assertFalse(row["site_read"])
            self.assertFalse(row["site_live"])
            self.assertIn(self.recovery.eastern(self.now).removesuffix(" ET"), row["site_check"])
            up = row["site_check"].split()[0]
            check.write({"outcome": Outcome.STUCK, "reason": "Server didn't answer."})
            unread = site._last_check()
            for reason in (self.sites.SHOWS_BACK_SOON, self.sites.NEEDS_YOU):
                check.reason = reason
                self.assertIn(site._last_check().partition(" ·")[0], reason)
            # A paused site shows visitors nothing, and a restart is no update.
            for reason in (PAUSED_CHECK, WORK_UNDER_WAY):
                check.reason = reason
                self.assertEqual(site._last_check(), unread)
            check.outcome = Outcome.HEALTHY
            check.observed = self.now - timedelta(days=1)
            self.assertNotIn(up, site._last_check())
            check.observed = self.now
            check.address = "https://former.example.com"
            self.assertNotIn(up, site._last_check())
            read.assert_not_called()
            worker.assert_not_called()

    def test_client_reads_own_activity_without_getting_the_directors_operations(self) -> None:
        site = self.site.with_user(self.client).with_context(site_reading=self.site.id)
        job: Any = self.env["launchplane.request"].create(
            {"product_id": site.id, "product": site.name, "work": Work.MOVE, "lane": "production"}
        )
        self.assertEqual(site.site_updates.ids, job.ids)
        self.assertTrue({"site_check", "site_keys", "public_address", "testing_address"}.isdisjoint(site.fields_get()))
        self.assertFalse(site.site_return or site.site_retry or site.site_refresh or site.site_backup)
        for action in (
            site.action_pause,
            site.action_resume,
            site.action_end_testing_hold,
            site.action_refresh,
            job.with_user(self.client).action_back,
        ):
            with cast(TestCase, self).assertRaises(AccessError):
                action()

    def test_only_the_existing_signed_in_decision_belongs_to_the_client(self) -> None:
        tested: Any = self.env["launchplane.request"].create(
            {
                "product_id": self.site.id,
                "product": self.site.name,
                "work": Work.MOVE,
                "lane": "testing",
                "stands": "done",
                "build": "candidate",
            }
        )
        review: Any = self.env["launchplane.release.review"].create(
            [
                {
                    "product_id": self.site.id,
                    "client_id": self.client["partner_id"].id,
                    "testing_id": tested.id,
                    "changes": "Open on Saturdays",
                    "build": tested.build,
                    "invited_at": self.now,
                }
            ]
        )
        site = self.site.with_user(self.client).with_context(site_reading=self.site.id)
        self.assertTrue(site.site_decide)
        self.assertEqual(site.site_updates.site_note, review.changes)
        with patch.multiple(self.sites, request=True, signed_in_director=lambda: True):
            state = tested.with_user(self.admin).site_state
            self.assertIn(self.client["partner_id"]["name"], state)
            self.assertNotEqual(state, site.site_updates.site_state)
        self.assertEqual(site.site_updates.ids, tested.ids)
        self.assertEqual(tested.with_user(self.client).action_review()["res_id"], 2 * review.ids[0] + 1)
        self.assertFalse(review.decision)
        review.invited_at = self.now - timedelta(days=7)
        with cast(TestCase, self).assertRaises(UserError):
            tested.with_user(self.client).action_review()
        review.invited_at = self.now
        review.decision = "accept"
        with cast(TestCase, self).assertRaises(UserError):
            tested.with_user(self.client).action_review()

    def test_go_back_rechecks_the_row_and_only_opens_a_confirmation(self) -> None:
        jobs: Any = self.env["launchplane.request"].create(
            [
                {
                    "product_id": self.site.id,
                    "product": self.site.name,
                    "work": Work.MOVE,
                    "lane": "production",
                    "stands": "done",
                    "saved_release_changes": title,
                    "build": title,
                }
                for title in ("First release", "Current release")
            ]
        )
        old, live = jobs
        reading = SimpleNamespace(live=live, pending=jobs.browse(), rollback=old, confirmed=self.now, maintenance=False)
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True, current=MagicMock()),
            patch.object(type(self.env["launchplane.lane"]), "_recovery", return_value=reading),
        ):
            dialog = old.action_back()["params"]
            self.assertEqual(dialog["number"], live.id)
            self.assertEqual(dialog["target"], self.recovery.version(old))
            self.assertEqual(dialog["live"], self.recovery.version(live))
            reading.rollback = jobs.browse()
            with cast(TestCase, self).assertRaises(UserError):
                old.action_back()
        self.assertEqual(self.env["launchplane.request"].search_count([("product_id", "=", self.site.id)]), len(jobs))

    def test_the_newest_backup_counts_before_the_server_has_verified_it(self) -> None:
        source = MagicMock()
        guest = source.attached.connect.return_value.open_guest_backup.return_value
        now = int(datetime.now(UTC).timestamp())
        old = Archive(vmid=1, volid="example", ctime=now - 3 * 86_400, size=12, verification=Verification(state="ok"))
        newest = old.model_copy(update={"ctime": now - 60, "verification": None})
        unfinished = old.model_copy(update={"ctime": now, "size": 0})
        guest.archives.return_value = [old, newest, unfinished]
        with patch.object(self.sites.ProductionStorage, "for_registration", return_value=source) as binding:
            self.assertEqual(self.sites.site_backups(self.env(user=self.client.ids[0]), self.site.id).status, HTTPStatus.FORBIDDEN)
            binding.assert_not_called()
            with patch.multiple(self.sites, is_director=MagicMock(return_value=True)):
                found = self.sites.site_backups(self.env, self.site.id)
                self.assertEqual(found.status, HTTPStatus.OK)
                guest.archives.return_value = [old, newest.model_copy(update={"verification": Verification(state="failed")})]
                failed = self.sites.site_backups(self.env, self.site.id)
                guest.archives.return_value = [old]
                overdue = self.sites.site_backups(self.env, self.site.id)
                guest.archives.return_value = []
                empty = self.sites.site_backups(self.env, self.site.id)
                guest.archives.side_effect = self.sites.GuestBackupError("No answer")
                unread = self.sites.site_backups(self.env, self.site.id)
                source.attached.connect.return_value.close.assert_called()
        self.site.production_use = LIVE
        host = self._own_server()
        lines: list[str] = []
        warned: list[bool] = []
        for reply in (found, failed, overdue, empty, unread):
            with patch.multiple(
                self.sites,
                call_operation=MagicMock(return_value=reply),
                is_director_session=MagicMock(return_value=True),
                default_host_record=MagicMock(return_value=host.browse()),
            ):
                lines.append(self.sites.last_backup(self.site, None))
                [shown] = self.site.home_backups(host.id).values()
            self.assertEqual(shown["backup_reason"], f"{lines[-1]}.", "Home and the site's page disagree.")
            warned.append(bool(shown["backup_status"]))
        self.assertEqual(warned, [False, True, True, True, True])
        at = datetime.fromtimestamp(newest.ctime, UTC)
        self.assertIn(self.recovery.eastern(at).removesuffix(" ET"), lines[0])
        self.assertEqual(len({line.split(" at ")[0].split(" today")[0] for line in lines}), len(lines))

    def test_home_asks_for_backups_only_for_the_director_a_live_site_and_a_server_of_its_own(self) -> None:
        own, main = self._own_server(), self.env["launchplane.host"]
        asked = MagicMock(return_value={"backup_status": "", "backup_reason": "Backed up today"})
        shown: list[bool] = []
        for director, live, default in ((True, True, main), (False, True, main), (True, False, main), (True, True, own)):
            self.site.production_use = LIVE if live else PRELAUNCH
            with patch.multiple(
                self.sites,
                read_guest_backup=asked,
                is_director_session=MagicMock(return_value=director),
                default_host_record=MagicMock(return_value=default),
            ):
                shown.append(self.site.id in self.site.home_backups(own.id))
        self.assertEqual(shown, [True, False, False, False])

    def test_practice_refresh_uses_normal_admission_and_preserves_the_hold(self) -> None:
        job = self.env["launchplane.request"].create(
            {"product": self.site.name, "product_id": self.site.id, "work": Work.REFRESH, "lane": "testing"}
        )
        response = MagicMock(status_code=HTTPStatus.ACCEPTED)
        response.get_json.return_value = {"id": job.id}
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
            patch.object(self.sites.Moves, "_admit", return_value=response) as admit,
        ):
            self.site.action_pause()
            self.assertTrue(self.site.releases_held)
            result = self.site.action_refresh()
            self.assertEqual(result["res_id"], job.id)
            asked = admit.call_args.args[0]
            self.assertEqual((asked.product, asked.lane, asked.work), (self.site.name, "testing", Work.REFRESH))
            self.assertFalse(asked.override_reason)
            self.assertTrue(self.site.releases_held)
            self.site.action_resume()
            self.assertFalse(self.site.releases_held)
            response.status_code = HTTPStatus.CONFLICT
            response.get_json.return_value = {"error": "held"}
            with cast(TestCase, self).assertRaises(UserError):
                self.site.action_refresh()

    def test_the_site_page_shows_each_hold_and_the_director_ends_it_there(self) -> None:
        set_testing_hold = import_module("odoo.addons.launchplane.store").set_testing_hold
        site = self.site.with_user(self.admin)

        def shown() -> tuple[str, str]:
            site.invalidate_recordset(["site_hold", "site_testing_hold"])
            row = site.read(["site_hold", "site_testing_hold"])[0]
            return row["site_hold"] or "", row["site_testing_hold"] or ""

        with patch.multiple(self.recovery, request=True, signed_in_director=lambda: True):
            self.assertEqual(shown(), ("", ""))
            site.action_pause()
            self.assertIn(self.admin["name"], shown()[0])
            self.assertFalse(shown()[1])
            set_testing_hold(self.env(user=self.admin.ids[0]), site, True)
            site.action_resume()
            self.assertFalse(shown()[0])
            self.assertIn(self.admin["name"], shown()[1])
            site.action_end_testing_hold()
            self.assertEqual(shown(), ("", ""))

    def test_home_does_not_attribute_another_servers_missing_report_to_the_guest(self) -> None:
        home = import_module("odoo.addons.launchplane.home")
        self.site.backup_binding = "example"
        empty = home.observe(None)
        health = home.DataHealth(held=False, status="", backup_age="")

        def card(server: str) -> dict[str, Any]:
            return home.product_row(self.site, empty, {"production": server}, {}, {}, {}, health, None)

        with (
            patch.dict("os.environ", {"LAUNCHPLANE_DEFAULT_HOST": "local"}),
            patch.multiple(home, read_status=MagicMock(return_value=None)),
        ):
            self.assertTrue(card("local")["backup_status"])
            self.assertFalse(card("elsewhere")["backup_status"])

    def test_missing_inventory_does_not_hide_a_guest_backup_or_claim_to_know_the_version(self) -> None:
        site = self.site.with_user(self.admin).with_context(site_reading=self.site.id)
        unavailable = self.sites.inventory.InventoryUnavailable("Read failed")
        with (
            patch.multiple(
                self.sites,
                request=True,
                signed_in_director=lambda: True,
                call_operation=MagicMock(return_value=self.sites.Reply(status=HTTPStatus.OK, body={"at": 1720000000})),
            ),
            patch.object(self.sites.inventory, "read_snapshot", side_effect=unavailable),
        ):
            self.assertFalse(site.site_live)
            self.assertEqual(site.site_progress, self.recovery.LIVE_UNKNOWN)
            self.assertTrue(site.site_backup)

    def test_the_running_and_rollback_rows_survive_a_run_of_newer_failed_attempts(self) -> None:
        jobs: Any = self.env["launchplane.request"].create(
            [
                {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production", "stands": state}
                for state in ("done", "done", *["failed"] * 41)
            ]
        )
        target, live = jobs[:2]
        reading = MagicMock(return_value={"site_return": target.id, "site_running": live.id})
        site = self.site.with_user(self.admin).with_context(site_reading=self.site.id)
        with (
            patch.multiple(self.sites, request=True, signed_in_director=lambda: True, last_backup=MagicMock(return_value="")),
            patch.object(self.sites.inventory, "read_snapshot", return_value=None),
            patch.object(type(site), "_director_reading", reading),
        ):
            self.assertLessEqual({target.id, live.id}, set(site.site_updates.ids))
            self.assertEqual(site.site_return, target.id)

    def test_a_step_is_finished_only_once_its_own_route_change_is_confirmed(self) -> None:
        box = import_module("odoo.addons.launchplane.release_box")
        job: Any = self.env["launchplane.request"].create(
            {
                "product_id": self.site.id,
                "product": self.site.name,
                "work": Work.MOVE,
                "stands": "working",
                "lane": "production",
                "attempt_ids": [fields.Command.create({"ended_at": self.now}), fields.Command.create({})],
                "release_original": "old",
            }
        )
        first, current = job.attempt_ids

        def sent(attempt: models.BaseModel, destination: str, minute: int | None) -> models.BaseModel:
            answer = {"made": True, "at": (self.now + timedelta(minutes=minute)).isoformat()} if minute is not None else {}
            values = {"attempt_id": attempt.id, "did": "Route", "action": {"web_address": "example", "to": destination}}
            return self.env["launchplane.event"].create([values | {"outcome": answer}])

        def shown() -> tuple[str, list[int]]:
            step, _, finished = box.release_steps(job)
            clocks = {self.recovery.eastern(self.now + timedelta(minutes=n), show_seconds=True): n for n in range(9)}
            return step, [n for part in finished.split(" · ") for clock, n in clocks.items() if part.endswith(clock)]

        self.assertEqual(shown(), ("backup", []))
        sent(first, BACK_SOON, 1)
        sent(first, "old", 2)
        self.assertEqual(shown(), ("backup", []), "The old version came back to wait for a new backup.")
        closing = sent(first, BACK_SOON, None)
        self.assertEqual(shown(), ("backup", []))
        closing.write({"outcome": {"read_back_at": (self.now + timedelta(minutes=3)).isoformat()}})
        self.assertEqual(shown(), ("update", [3]))
        job.release_switch_sent = True
        opening = sent(current, "new", None)
        self.assertEqual(shown(), ("update", [3]))
        opening.write({"outcome": {"made": True, "at": (self.now + timedelta(minutes=5)).isoformat()}})
        self.assertEqual(shown(), ("checks", [3, 5]))
        job.write({"attempt_ids": [fields.Command.create({})]})
        latest = job.attempt_ids[-1:]
        self.assertEqual(shown(), ("checks", [3, 5]), "A new attempt keeps what the last one finished.")
        sent(latest, BACK_SOON, 6)
        self.assertEqual(shown(), ("update", [3]), "The new version closed again.")
        sent(latest, "old", 7)
        self.assertEqual(shown(), ("update", []), "The old version is back, so the update never finished.")

    def _live_odoo_site(self) -> models.BaseModel:
        odoo = {
            "repository": "example/site",
            "workflow": ".github/workflows/build.yml",
            "image": "ghcr.io/example/site",
            "addons_path": ["/odoo/addons"],
            "modules": ["web"],
        }
        self.site.write(
            {"production_use": "live", "description": {"health_path": "/", "database": {"image": "postgres:18"}, "odoo": odoo}}
        )
        self.env["launchplane.lane.registration"].create([{"product_id": self.site.id, "name": "production"}])
        parameters: Any = self.env["ir.config_parameter"].sudo()
        parameters.set_int("launchplane.production_admin", self.admin.id)
        attached = patch.multiple(self.sites, production_backup_host=MagicMock(return_value=True))
        attached.start()
        requests = import_module("odoo.addons.launchplane.requests")
        working = patch.multiple(requests, executor_running=MagicMock(return_value=True))
        working.start()
        self.addCleanup(working.stop)  # pyright: ignore[reportUnknownMemberType]
        self.addCleanup(attached.stop)  # pyright: ignore[reportUnknownMemberType]
        return self.site.with_user(self.admin)

    def _restart(self, site: models.BaseModel, **values: object) -> Any:  # noqa: ANN401
        common = {"product_id": site.ids[0], "product": site["name"], "work": Work.RESTART, "lane": "production"}
        return self.env["launchplane.request"].create([common | values])

    def test_each_restart_outcome_offers_only_what_can_be_done_next(self) -> None:
        site: Any = self._live_odoo_site()
        with (
            patch.multiple(self.sites, request=True, signed_in_director=lambda: True),
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
        ):
            self.assertTrue(site.site_can_restart)
            self.assertFalse(site.site_restart or site.site_restart_state)
            site.action_restart()
            job: Any = site._last_restart().sudo()
            for change, state in (
                ({}, "running"),
                ({"stands": "working", "needs_operator": True}, "stuck"),
                ({"stands": "failed", "needs_operator": False, "ended_at": self.now}, "failed"),
                ({"stands": "done"}, ""),
            ):
                job.write(change)
                site.invalidate_recordset()
                self.assertEqual(site.site_restart_state, state)
                self.assertTrue(site.site_restart)
            self.assertEqual(site.action_restart_details()["res_id"], job.id)
            self.site.production_use = "prelaunch"
            site.invalidate_recordset()
            self.assertFalse(site.site_can_restart)

    def test_a_restart_never_hides_that_the_site_is_closed_or_the_worker_is_stopped(self) -> None:
        site: Any = self._live_odoo_site()
        job = self._restart(site, stands="working")
        reading = MagicMock(latest=job, maintenance=True, maintenance_next_step="", retry_label="", confirmed=None)
        reading.live = reading.rollback = job.browse()
        self.assertIn(self.recovery.SITE_OFFLINE, self.sites.recovery_values(reading)["site_progress"])
        job.release_pause_observed_at = self.now
        closed = self.recovery.restart_stage(job)
        self.assertNotIn(self.recovery.SITE_OFFLINE, self.sites.recovery_values(reading)["site_progress"])
        job.release_pause_observed_at = self.now - timedelta(minutes=5)
        self.assertNotEqual(self.recovery.restart_stage(job), closed)
        stopped = MagicMock(
            wait_reason="The lane worker is stopped.", error=False, overdue=False, next_actor="Control administrator"
        )
        for paused in (False, self.now):
            stopped.release_pause_observed_at = paused
            stage = self.recovery.restart_stage(stopped)
            self.assertIn(stopped.wait_reason, stage)
            self.assertEqual("Back soon" in stage, bool(paused))

    def test_restarts_are_listed_for_the_director_and_a_check_from_before_one_is_not_current(self) -> None:
        site: Any = self._live_odoo_site()
        job = self._restart(site, stands="done", ended_at=self.now)
        client = self.site.with_user(self.client).with_context(site_reading=self.site.id)
        self.assertNotIn(job.id, client.site_updates.ids)
        target = self.sites.production_targets(self.env)[site.id]
        check: Any = self.env["launchplane.public.check"].create(
            [
                {
                    "product_id": site.id,
                    "address": target.address,
                    "health_path": target.health_path,
                    "observed": self.now - timedelta(seconds=10),
                    "checked": self.now,
                    "latest": True,
                    "outcome": Outcome.HEALTHY,
                }
            ]
        )
        with patch.multiple(self.sites, request=True, signed_in_director=lambda: True):
            self.assertIn(job.id, site._activity()["site_updates"].ids)
            before = site.site_check
            check.observed = self.now
            site.invalidate_recordset()
            self.assertNotEqual(site.site_check, before)
            self.assertIn(self.recovery.eastern(self.now).removesuffix(" ET"), site.site_check)

    def test_only_the_running_row_is_marked_and_finished_rows_say_nothing(self) -> None:
        jobs: Any = self.env["launchplane.request"].create(
            [
                {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production", "stands": state}
                for state in ("done", "done", "failed")
            ]
        )
        old, live, failed = jobs
        shown = live.id, failed.id
        site = self.site.with_user(self.admin).with_context(site_reading=self.site.id)
        with (
            patch.multiple(self.sites, request=True, signed_in_director=lambda: True, last_backup=MagicMock(return_value="")),
            patch.object(self.sites.inventory, "read_snapshot", return_value=None),
            patch.object(type(site), "_director_reading", MagicMock(return_value={"site_running": live.id})),
        ):
            states = {row.id: row.site_state for row in site.site_updates}
            self.assertTrue(site.site_has_states)
            failed.unlink()
            with patch.object(type(site), "_director_reading", MagicMock(return_value={})):
                site.invalidate_recordset()
                self.assertFalse(site.site_has_states, "The column has nothing to say.")
        self.assertFalse(states[old.id])
        self.assertTrue(all(states[number] for number in shown))
        self.assertNotEqual(*(states[number] for number in shown))

    def test_a_release_that_waits_for_a_person_says_so_in_the_list(self) -> None:
        job: Any = self.env["launchplane.request"].create(
            {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production", "stands": "working"}
        )
        cast(Any, self.env["ir.config_parameter"].sudo()).set_str("launchplane.production_admin", str(self.admin.id))

        def readable(_row: object, values: dict[str, object], _checks: object) -> dict[str, object]:
            return values

        director, client = job.with_user(self.admin), job.with_user(self.client)
        with (
            patch("odoo.addons.launchplane.requests.executor_running", return_value=True),
            patch("odoo.addons.launchplane.boundary.mask_history", side_effect=readable),
        ):
            running = director.site_state
            job.write({"needs_operator": True, "waiting_for": "Director", "error": "The previous version couldn't start."})
            job.invalidate_recordset()
            self.assertNotEqual(director.site_state, running)
            self.assertIn(director.site_state, self.recovery.waiting_line(director))
            self.assertEqual(client.site_state, running)

    def test_a_bots_progress_never_talks_about_a_site_or_visitors(self) -> None:
        self.site.description = {"single_instance": True, "health_path": "/health"}
        job: Any = self.env["launchplane.request"].create(
            {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production", "stands": "working"}
        )
        with patch.multiple(self.recovery, planned=MagicMock(return_value=True)):
            lines = [self.recovery.work_line(job, serving=True)]
            for change in ({"release_backup_task": "UPID"}, {"release_switch_sent": True}, {"release_pause_observed_at": self.now}):
                job.write(change)
                lines += [self.recovery.work_line(job), self.recovery.work_line(job, serving=True)]
        for line in lines:
            self.assertNotRegex(line, r"(?i)\bsite\b|visitors")

    def test_more_power_applies_the_size_it_showed_and_offers_nothing_when_the_server_is_full(self) -> None:
        site: Any = self._live_odoo_site()
        powered = import_module("odoo.addons.launchplane.site_power")
        power = {"workers": 1, "memory_mib": 2048, "used_mib": 900, "cpu_millis": 4000, "cpu_count": 4, "room_mib": 8192}
        reader = MagicMock(return_value=self.sites.Reply(status=HTTPStatus.OK, body=power))
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
            patch.multiple(powered, call_operation=reader),
        ):
            dialogs: Any = self.env["launchplane.site.power"].with_user(self.admin)
            dialog = dialogs.browse(site.action_power()["res_id"])
            dialog.action_apply()
            job: Any = self.env["launchplane.request"].search([("product_id", "=", site.id), ("work", "=", Work.RESTART)])
            self.assertEqual(job.applied_settings["memory_mib"], dialog["memory_mib"])
            self.assertEqual(job.applied_settings["workers"], dialog["workers"])
            self.assertGreater(dialog["memory_mib"], power["memory_mib"])
            self.assertIn(powered.plain_memory(dialog["memory_mib"]), dialog["suggestion"])
            self.assertIn(powered.plain_pages(dialog["workers"]), dialog["suggestion"])
            job.sudo().stands = "done"
            with cast(TestCase, self).assertRaises(UserError):
                dialog.action_apply()
            for reply in (
                self.sites.Reply(status=HTTPStatus.OK, body=power | {"room_mib": 1024}),
                self.sites.Reply(status=HTTPStatus.SERVICE_UNAVAILABLE, body=None),
            ):
                reader.return_value = reply
                refused = dialogs.browse(site.action_power()["res_id"])
                self.assertTrue(refused["blocked"])
                with cast(TestCase, self).assertRaises(UserError):
                    refused.action_apply()
        reads = powered.read_serving_web(self.env(user=self.client.ids[0]), site.id, MagicMock())
        self.assertEqual(reads.status, HTTPStatus.FORBIDDEN)

    def test_why_is_it_slow_names_the_period_it_saw_and_keeps_the_hour_before_a_restart(self) -> None:
        site: Any = self._live_odoo_site()
        slow = import_module("odoo.addons.launchplane.site_slow")
        now = datetime.now(UTC)
        traffic = slow.Traffic(requests=10, slow=4, slow_elapsed=20_000, slow_sql=18_000)
        started = now - timedelta(minutes=20)
        reading = slow.Slowness(read_at=now, since=started, hour=traffic, day=traffic, worst_at=started, worst=traffic)
        before = slow.Restart(before={"since": now - timedelta(hours=1), "traffic": traffic})
        self.env["launchplane.request"].create(
            [
                {
                    "product_id": site.id,
                    "product": site.name,
                    "work": Work.RESTART,
                    "lane": "production",
                    "stands": "done",
                    "applied_settings": before.model_dump(mode="json"),
                }
            ]
        )

        def opened(body: object, status: HTTPStatus = HTTPStatus.OK) -> dict[str, str]:
            reader = MagicMock(return_value=self.sites.Reply(status=status, body=body))
            with (
                patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
                patch.multiple(slow, call_operation=reader),
            ):
                context = site.action_slow()["context"]
            return {name.removeprefix("default_"): text for name, text in context.items()}

        shown = opened(reading.model_dump(mode="json"))
        self.assertIn(self.recovery.eastern(started), shown["hour"])
        self.assertNotIn("day", shown)
        self.assertTrue(shown["worst"] and shown["before"])
        whole = opened(reading.model_copy(update={"since": now - timedelta(days=2)}).model_dump(mode="json"))
        self.assertTrue(whole["day"])
        self.assertNotIn("seen", whole)
        self._restart(site, stands="failed")
        unread = opened(None, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(unread["before"], shown["before"])
        self.assertNotIn("hour", unread)
        self.assertFalse(self.env["launchplane.site.slow"].search_count([]))

    def test_the_answer_offers_power_only_to_a_full_site_and_never_calls_errors_fine(self) -> None:
        slow = import_module("odoo.addons.launchplane.site_slow")
        now = datetime.now(UTC)

        def answer(**counts: int) -> str:
            traffic = slow.Traffic(**counts)
            worst = traffic if traffic.slow else None
            return slow.answer(
                slow.Slowness(read_at=now, since=now - timedelta(days=2), hour=traffic, day=traffic, worst_at=now, worst=worst)
            )

        full = answer(requests=80, slow=80, elapsed=290_000, slow_elapsed=290_000)
        heavy = answer(requests=80, slow=1, elapsed=9_000, slow_elapsed=5_000)
        self.assertNotEqual(full, heavy)
        self.assertIn("Resize can help", full)
        self.assertNotIn("Resize can help", heavy)
        calm = answer(requests=80)
        self.assertIn("Fine", calm)
        self.assertNotIn("Fine", answer(requests=80, server_errors=80))
        self.assertIn("restart", answer())
        self.assertNotIn("restart", answer(unreadable=80))
