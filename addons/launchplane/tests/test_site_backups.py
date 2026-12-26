from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from importlib import import_module
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase

from launchplane.instance import Verdict
from launchplane.judge import Work

DESCRIPTION = {
    "health_path": "/",
    "database": {"image": "postgres:18"},
    "odoo": {
        "repository": "example/site",
        "workflow": ".github/workflows/build.yml",
        "image": "ghcr.io/example/site",
        "addons_path": ["/odoo/addons"],
        "modules": ["web"],
    },
}


class TestSiteBackups(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.module = import_module("odoo.addons.launchplane.site_backups")
        self.recovery = import_module("odoo.addons.launchplane.recovery")
        self.operations = import_module("odoo.addons.launchplane.operations")
        self.site: Any = self.env["launchplane.product"].create(
            {
                "name": "backup-site",
                "client_id": self.env.user["partner_id"].id,
                "responsible_id": self.env.user.id,
                "description": DESCRIPTION,
            }
        )
        self.now = datetime.now(UTC).replace(microsecond=0)

    def _kept(self, name: str, hours: int, **values: object) -> dict[str, object]:
        at = int((self.now - timedelta(hours=hours)).timestamp())
        return {"volume": name, "at": at, "check": "", "data_set": None} | values

    def _read(self, kept: list[dict[str, object]] | None, *, shown: datetime | None = None) -> dict[str, Any]:
        status = HTTPStatus.SERVICE_UNAVAILABLE if kept is None else HTTPStatus.OK
        snapshot = MagicMock(production_subjects={self.site.id: "/srv/data/kept"})
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
            patch.multiple(
                self.module,
                call_operation=MagicMock(return_value=self.operations.Reply(status=status, body=kept)),
                data_health=MagicMock(return_value={self.site.id: MagicMock(backup_at=shown)}),
            ),
            patch.object(self.module.inventory, "read_snapshot", return_value=snapshot),
        ):
            return self.site.read_backups()

    def _refresh(self, **values: object) -> Any:  # noqa: ANN401
        common = {"product_id": self.site.id, "product": self.site.name, "work": Work.REFRESH, "lane": "testing"}
        return self.env["launchplane.request"].create([common | values])

    def test_every_backup_is_listed_with_its_check_and_whether_testing_shows_it(self) -> None:
        kept = [self._kept("new", 1), self._kept("checked", 20, check="ok"), self._kept("damaged", 30, check="failed")]
        rows = self._read(kept, shown=self.now - timedelta(hours=20))["rows"]
        self.assertEqual([row["volume"] for row in rows], ["new", "checked", "damaged"])
        self.assertEqual(len({row["check"] for row in rows}), len(rows))
        self.assertEqual([row["shown"] for row in rows], [False, True, False])
        self.assertFalse(any(row["too_old"] for row in rows))

    def _release(self, hours: int, data_set: str | None, stands: str = "done") -> None:
        [row] = self.env["launchplane.request"].create(
            [
                {
                    "product_id": self.site.id,
                    "product": self.site.name,
                    "work": Work.MOVE,
                    "lane": "production",
                    "stands": stands,
                    "release_verdict": Verdict.COMMITTED,
                    "saved_answer": {"data_set": data_set} if data_set else False,
                }
            ]
        )
        asked = (self.now - timedelta(hours=hours)).replace(tzinfo=None)
        self.env.cr.execute("UPDATE launchplane_request SET create_date = %s WHERE id = %s", [asked, row.id])  # pyright: ignore[reportUnknownMemberType]
        row.invalidate_recordset(["create_date"])

    def test_only_a_backup_without_the_live_data_folder_is_too_old(self) -> None:
        self._release(60, "earlier")
        self._release(40, None, "replaced")
        self._release(10, "kept")
        kept = [
            self._kept("scheduled", 5),
            self._kept("before-the-release-that-finished", 30),
            self._kept("before-the-folder", 50),
            self._kept("release-of-this-folder", 5, data_set="kept"),
            self._kept("release-of-an-earlier-folder", 5, data_set="earlier"),
            self._kept("release-of-an-empty-server", 5, data_set=""),
        ]
        self.assertEqual([row["too_old"] for row in self._read(kept)["rows"]], [False, False, True, False, True, True])

    def test_an_unreadable_server_does_not_look_like_a_site_without_backups(self) -> None:
        self.assertFalse(self._read([])["problem"])
        self._refresh(backup="picked", stands="working")
        unread = self._read(None)
        self.assertTrue(unread["problem"] and unread["status"])

    def test_the_tab_follows_the_backup_being_opened_and_keeps_its_failure(self) -> None:
        kept = [self._kept("picked", 5)]
        self.assertFalse(self._read(kept)["status"])
        job = self._refresh(backup="picked", stands="working")
        opening = self._read(kept)
        self.assertTrue(opening["busy"])
        self.assertIn(self.recovery.day_taken(self.now - timedelta(hours=5)), opening["status"])
        self._refresh()
        queued = self._read(kept)
        self.assertEqual((queued["status"], queued["rows"][0]["state"]), (opening["status"], opening["rows"][0]["state"]))
        self.env["launchplane.request"].search([("product_id", "=", self.site.id), ("backup", "=", False)]).write(
            {"stands": "replaced"}
        )
        job.write({"stands": "waiting", "waiting_for": "Tester", "saved_error": "Staff testing."})
        held = self._read(kept)
        self.assertNotEqual(held["rows"][0]["state"], opening["rows"][0]["state"])
        job.write({"stands": "failed", "ended_at": self.now.replace(tzinfo=None), "saved_error": "The copy was refused."})
        job.search([("product_id", "=", self.site.id), ("id", "!=", job.id)]).unlink()
        failed = self._read(kept)
        self.assertFalse(failed["busy"])
        self.assertIn("The copy was refused.", failed["status"])
        self._refresh(stands="done")
        plain = self._read(kept)
        self.assertFalse(plain["status"] or plain["rows"][0]["state"])

    def test_a_release_preparing_testing_is_shown_and_not_replaced(self) -> None:
        release = {"saved_release_changes": "Faster checkout", "build": "ghcr.io/example/site@sha256:release"}
        for work in (Work.REFRESH, Work.MOVE):
            job = self._refresh(work=work, stands="working", **release)
            self.assertTrue(self._read([])["status"])
            with (
                patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
                patch.object(self.module.Moves, "_admit") as admit,
            ):
                with cast(TestCase, self).assertRaises(UserError):
                    self.site.open_backup("picked")
                admit.assert_not_called()
            job.write({"stands": "done"})
            job.flush_recordset()

    def test_opening_a_backup_uses_the_ordinary_refresh_and_leaves_a_hold_in_charge(self) -> None:
        response = MagicMock(status_code=HTTPStatus.ACCEPTED)
        with cast(TestCase, self).assertRaises(AccessError):
            self.site.open_backup("picked")
        with (
            patch.multiple(self.recovery, request=True, signed_in_director=lambda: True),
            patch.object(self.module.Moves, "_admit", return_value=response) as admit,
        ):
            self.site.open_backup("picked")
            asked = admit.call_args.args[0]
            self.assertEqual((asked.product, asked.lane, asked.work), (self.site.name, "testing", Work.REFRESH))
            self.assertEqual(asked.backup, "picked")
            self.assertIsNone(asked.override_reason)
            for blank in ("", " "):
                with cast(TestCase, self).assertRaises(ValueError):
                    self.site.open_backup(blank)
            response.status_code = HTTPStatus.CONFLICT
            response.get_json.return_value = {"error": "held"}
            with cast(TestCase, self).assertRaises(UserError):
                self.site.open_backup("picked")

    def test_only_a_site_whose_backups_can_open_in_testing_shows_the_tab(self) -> None:
        production = MagicMock(address="tcp://live:2376")
        testing = MagicMock(address="tcp://testing:2376")
        with patch.multiple(
            self.module,
            lane_host=MagicMock(return_value=testing),
            ProductionStorage=MagicMock(for_registration=MagicMock(return_value=production)),
        ):
            self.assertTrue(self.module.opens_backups(self.site))
            self.site.description = {"health_path": "/"}
            self.assertFalse(self.module.opens_backups(self.site))
            self.site.description = DESCRIPTION
            production.attached.guest = None
            self.assertFalse(self.module.opens_backups(self.site))
