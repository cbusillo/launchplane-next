import os
import re
import struct
from pathlib import Path
from typing import Any
from unittest.mock import patch

from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import file_path
from odoo.tools.binary import BinaryBytes
from odoo.tools.image import image_data_uri
from requests import Response

from launchplane.instance import SITE_LANE_VARIABLE

MANIFEST = "/web/manifest.webmanifest"
OPAQUE = 2


class TestAppIcon(HttpCase):
    def _get(self, address: str) -> Response:
        answer = self.url_open(address)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(answer.status_code, 200, address)
        return answer

    def _png(self, address: str) -> tuple[int, int, int]:
        """Read the width, height and kind of color from a PNG's own header."""
        width, height, _depth, colors = struct.unpack(">IIBB", self._get(address).content[16:26])
        return width, height, colors

    def test_a_phone_that_is_not_signed_in_gets_our_name_and_icons_and_no_menus(self) -> None:
        manifest = self._get(MANIFEST).json()
        self.assertEqual((manifest["name"], manifest["shortcuts"]), ("Launchplane", []))
        self.assertEqual({icon["purpose"] for icon in manifest["icons"]}, {"any", "maskable"})
        for icon in manifest["icons"]:
            width, height, colors = self._png(icon["src"])
            self.assertEqual(f"{width}x{height}", icon["sizes"])
            self.assertTrue(icon["purpose"] == "any" or colors == OPAQUE, "a masked icon has no see-through part")

    def test_the_iphone_icon_named_in_the_page_has_no_see_through_part(self) -> None:
        new_test_user(self.env, login="app-icon-user", groups="base.group_user")
        self.authenticate("app-icon-user", "app-icon-user")  # pyright: ignore[reportUnknownMemberType]
        for lane in ("prod", "testing"):
            with self.subTest(lane=lane), patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
                page = self._get("/odoo").text
                self.assertNotIn("odoo-icon", page)
                address = page.partition('rel="apple-touch-icon" href="')[2].partition('"')[0]
                self.assertEqual(address, "/launchplane/app/icon-180.png", "The front door lets out only our own icons.")
                self.assertEqual(self._png(address)[2], OPAQUE)

    def test_the_icons_number_still_replaces_the_one_odoo_would_count(self) -> None:
        new_test_user(self.env, login="app-icon-user", groups="base.group_user")
        self.authenticate("app-icon-user", "app-icon-user")  # pyright: ignore[reportUnknownMemberType]
        ours = Path(file_path("launchplane/static/worker/waiting_count.js")).read_text()
        worker = self._get("/web/service-worker.js").text
        self.assertIn(ours, worker)
        for replaced in re.findall(r"^(\w+) = ", ours, re.MULTILINE):
            self.assertRegex(worker, rf"(?m)^(async )?function {replaced}\(")

    def test_screens_show_our_logo_and_papers_show_the_companys(self) -> None:
        company = self.env.ref("base.main_company")
        company["logo"] = BinaryBytes(Path(file_path("web/static/img/logo.png")).read_bytes())
        ours = self._get("/launchplane/app/icon-192.png").content
        for address in ("/web/binary/company_logo", f"/logo.png?company={company.id}"):
            self.assertEqual(self._get(address).content, ours, address)
        pages: Any = self.env["ir.qweb"]
        header = pages._render("web.external_layout_standard", {"company": company, "o": company})
        self.assertIn(image_data_uri(company["logo"]), str(header))

    def test_a_copy_never_looks_like_the_live_site(self) -> None:
        seen: set[tuple[str, bytes]] = set()
        for lane in ("prod", "testing", "preview"):
            with patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
                manifest = self._get(MANIFEST).json()
                seen |= {(manifest["name"], self._get(icon["src"]).content) for icon in manifest["icons"]}
        self.assertEqual(len({name for name, _icon in seen}), 3)
        self.assertEqual(len({icon for _name, icon in seen}), 9)
