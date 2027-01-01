import os
from typing import Any
from unittest.mock import patch

from odoo.tests import TransactionCase

from launchplane.instance import SITE_LANE_VARIABLE

from .. import page_files


class TestPageFiles(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.env["ir.attachment"].sudo().search([("name", "=", "web.assets_web.min.js")]).unlink()
        self.told: list[str] = []
        bus: Any = type(self.env["bus.bus"])

        def tell(_bus: object, _to: object, kind: str, _message: object) -> None:
            self.told.append(kind)

        telling = patch.object(bus, "_sendone", tell)
        telling.start()
        self.addCleanup(telling.stop)  # pyright: ignore[reportUnknownMemberType]

    def _starts(self, *updated: str, lane: str = "prod") -> None:
        pages: Any = self.env["ir.qweb"]
        with patch.object(self.env.registry, "updated_modules", list(updated)), patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
            pages._register_hook()

    def _made(self) -> int:
        return self.env["ir.attachment"].sudo().search_count([("name", "=", "web.assets_web.min.js")])

    def test_an_update_tells_open_pages_once_and_not_again_while_the_files_stay_the_same(self) -> None:
        self._starts("web")
        self.assertEqual((self._made(), self.told), (1, ["bundle_changed"]))
        self._starts("web")
        self.assertEqual((self._made(), self.told), (1, ["bundle_changed"]))

    def test_a_plain_start_and_a_copy_leave_the_files_to_the_first_fresh_page(self) -> None:
        self._starts()
        for lane in ("testing", "preview"):
            self._starts("web", lane=lane)
        self.assertEqual((self._made(), self.told), (0, []))

    def test_an_update_goes_on_when_the_page_files_cannot_be_made(self) -> None:
        def fails(bundle: Any) -> None:  # noqa: ANN401
            bundle.env.cr.execute("SELECT no_such_column FROM ir_attachment")

        making = "odoo.addons.base.models.assetsbundle.AssetsBundle.js"
        with patch(making, fails), self.assertLogs(page_files.__name__, "WARNING"), self.cr.savepoint():
            self._starts("web")
        self.assertEqual(self._made(), 0)
