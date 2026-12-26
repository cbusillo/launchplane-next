from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from importlib import import_module
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase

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
        return {"volume": name, "at": at, "check": "", "data_set": ""} | values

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

    def test_a_backup_from_before_the_sites_data_folder_cannot_be_picked(self) -> None:
        self.env["launchplane.request"].create(
            [
                {
                    "product_id": self.site.id,
                    "product": self.site.name,
                    "work": Work.MOVE,
                    "lane": "production",
                    "stands": "done",
                    "ended_at": (self.now - timedelta(hours=hours)).replace(tzinfo=None),
                    "saved_answer": {"data_set": data_set},
                }
                for hours, data_set in ((60, "earlier"), (40, "kept"), (10, "kept"))
            ]
        )
        kept = [self._kept("after", 30), self._kept("before", 50), self._kept("release", 50, data_set="earlier")]
        self.assertEqual([row["too_old"] for row in self._read(kept)["rows"]], [False, True, False])

    def test_an_unreadable_server_does_not_look_like_a_site_without_backups(self) -> None:
        self.assertFalse(self._read([]).get("problem"))
        self.assertTrue(self._read(None)["problem"])

    def test_the_tab_follows_the_backup_being_opened_and_keeps_its_failure(self) -> None:
        kept = [self._kept("picked", 5)]
        self.assertFalse(self._read(kept)["status"])
        job = self._refresh(backup="picked")
        opening = self._read(kept)
        self.assertTrue(opening["opening"] and opening["rows"][0]["state"])
        self.assertIn(self.recovery.day_taken(self.now - timedelta(hours=5)), opening["status"])
        job.write({"stands": "failed", "ended_at": self.now.replace(tzinfo=None), "saved_error": "The copy was refused."})
        failed = self._read(kept)
        self.assertFalse(failed["opening"])
        self.assertIn("The copy was refused.", failed["status"])
        self._refresh()
        plain = self._read(kept)
        self.assertFalse(plain["status"] or plain["rows"][0]["state"])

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
