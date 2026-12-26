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
            row = site.read(["site_read", "site_check", "site_keys", "site_updates", "site_live"])[0]
            self.assertTrue(row["site_check"])
            self.assertEqual(row["site_keys"], "mail-key")
            self.assertFalse(row["site_read"])
            self.assertFalse(row["site_live"])
            check.observed = self.now - timedelta(days=1)
            self.assertNotEqual(self.sites.visitor(site)[0].split(" · ")[0], row["site_check"].split(" · ")[0])
            check.observed = self.now
            check.address = "https://former.example.com"
            self.assertNotEqual(self.sites.visitor(site)[0].split(" · ")[0], row["site_check"].split(" · ")[0])
            read.assert_not_called()
            worker.assert_not_called()

    def test_client_reads_own_activity_without_getting_the_directors_operations(self) -> None:
        site = self.site.with_user(self.client).with_context(site_reading=self.site.id)
        job: Any = self.env["launchplane.request"].create(
            {"product_id": site.id, "product": site.name, "work": Work.MOVE, "lane": "production"}
        )
        self.assertEqual(site.site_updates.ids, job.ids)
        self.assertTrue({"site_check", "site_keys", "public_address", "testing_address"}.isdisjoint(site.fields_get()))
        self.assertFalse(site.site_return or site.site_retry or site.site_refresh or site.site_backups)
        for action in (site.action_pause, site.action_resume, site.action_refresh, job.with_user(self.client).action_back):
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
        self.assertEqual(site.site_updates.site_title, review.changes)
        with patch.multiple(self.sites, request=True, signed_in_director=lambda: True):
            state = tested.with_user(self.admin).site_state
            self.assertIn(self.client["partner_id"]["name"], state)
            self.assertNotEqual(state, site.site_updates.site_state)
        self.assertEqual(site.site_updates.ids, tested.ids)
        self.assertIn(str(review.id), tested.with_user(self.client).action_review()["url"])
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

    def test_guest_backups_are_read_from_the_bound_guest_and_require_verification(self) -> None:
        source = MagicMock()
        guest = source.attached.connect.return_value.open_guest_backup.return_value
        source.attached.guest.storage = "example-store"
        good = Archive(vmid=1, volid="example", ctime=1720000000, size=12, verification=Verification(state="ok"))
        guest.archives.return_value = [good, good.model_copy(update={"verification": None}), good.model_copy(update={"size": 0})]
        with patch.object(self.sites.ProductionStorage, "for_registration", return_value=source) as binding:
            self.assertEqual(self.sites.site_backups(self.env(user=self.client.ids[0]), self.site.id).status, HTTPStatus.FORBIDDEN)
            binding.assert_not_called()
            with patch.multiple(self.sites, is_director=MagicMock(return_value=True)):
                result = self.sites.site_backups(self.env, self.site.id)
                self.assertEqual(result.status, HTTPStatus.OK)
                self.assertEqual(
                    result.body.count(self.recovery.eastern(datetime.fromtimestamp(good.ctime, UTC), show_date=True)), 1
                )
                self.assertNotIn(source.attached.guest.storage, result.body)
                guest.archives.return_value = []
                self.assertFalse(self.sites.site_backups(self.env, self.site.id).body)
                source.attached.connect.return_value.close.assert_called()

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
                call_operation=MagicMock(return_value=self.sites.Reply(status=HTTPStatus.OK, body="Verified backup")),
            ),
            patch.object(self.sites.inventory, "read_snapshot", side_effect=unavailable),
        ):
            self.assertFalse(site.site_live)
            self.assertEqual(site.site_progress, self.recovery.LIVE_UNKNOWN)
            self.assertEqual(site.site_backups, "Verified backup")

    def test_rollback_row_survives_a_run_of_newer_failed_attempts(self) -> None:
        jobs: Any = self.env["launchplane.request"].create(
            [
                {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production", "stands": state}
                for state in ("done", *["failed"] * 41)
            ]
        )
        target = jobs[0]
        reading = MagicMock(return_value={"site_return": target.id})
        site = self.site.with_user(self.admin).with_context(site_reading=self.site.id)
        with (
            patch.multiple(self.sites, request=True, signed_in_director=lambda: True, backups=MagicMock(return_value="")),
            patch.object(self.sites.inventory, "read_snapshot", return_value=None),
            patch.object(type(site), "_director_reading", reading),
        ):
            self.assertIn(target.id, site.site_updates.ids)
            self.assertEqual(site.site_return, target.id)

    def test_a_resumed_update_cannot_show_an_earlier_or_unanswered_opening(self) -> None:
        job: Any = self.env["launchplane.request"].create(
            {
                "product_id": self.site.id,
                "product": self.site.name,
                "work": Work.MOVE,
                "stands": "working",
                "lane": "production",
                "attempt_ids": [fields.Command.create({"ended_at": self.now}), fields.Command.create({})],
                "release_switch_sent": True,
            }
        )
        first, current = job.attempt_ids

        def sent(attempt: models.BaseModel, destination: str, *, confirmed: bool) -> models.BaseModel:
            return self.env["launchplane.event"].create(
                [
                    {
                        "attempt_id": attempt.id,
                        "did": "Route change",
                        "action": {"web_address": "example", "to": destination},
                        "outcome": {"made": True} if confirmed else {},
                    }
                ]
            )

        with patch.multiple(self.recovery, planned=MagicMock(return_value=True)):
            baseline = self.sites.steps(job)
            sent(first, BACK_SOON, confirmed=True)
            sent(first, "earlier", confirmed=True)
            self.assertEqual(self.sites.steps(job), baseline)
            sent(current, BACK_SOON, confirmed=True)
            closed = self.sites.steps(job)
            self.assertNotEqual(closed, baseline)
            opening = sent(current, "new", confirmed=False)
            self.assertEqual(self.sites.steps(job), closed)
            opening.write({"outcome": {"made": True}})
            self.assertNotEqual(self.sites.steps(job), closed)
