from typing import Any
from unittest.mock import patch

from odoo.tests import TransactionCase

from .. import page_files


class TestPageFiles(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.files: Any = self.env["ir.attachment"].sudo().search([("name", "=", "web.assets_web.min.js")])
        self.files.unlink()
        self.pages: Any = self.env["ir.qweb"]

    def _made(self) -> int:
        return self.env["ir.attachment"].sudo().search_count([("name", "=", "web.assets_web.min.js")])

    def test_an_update_with_new_page_files_tells_open_pages_and_one_without_does_not(self) -> None:
        told: list[str] = []
        bus: Any = type(self.env["bus.bus"])

        def tell(_bus: object, _to: object, kind: str, _message: object) -> None:
            told.append(kind)

        with patch.object(bus, "_sendone", tell):
            self.pages._make_page_files()
            self.assertEqual((self._made(), told), (1, ["bundle_changed"]))
            self.pages._make_page_files()
        self.assertEqual((self._made(), told), (1, ["bundle_changed"]))

    def test_an_update_goes_on_when_the_page_files_cannot_be_made(self) -> None:
        def fails(bundle: Any) -> None:  # noqa: ANN401
            bundle.env.cr.execute("SELECT no_such_column FROM ir_attachment")

        making = "odoo.addons.base.models.assetsbundle.AssetsBundle.js"
        with patch(making, fails), self.assertLogs(page_files.__name__, "WARNING"), self.cr.savepoint():
            self.pages._make_page_files()
        self.assertEqual(self._made(), 0)
