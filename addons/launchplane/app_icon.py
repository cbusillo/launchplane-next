import os
from pathlib import Path
from typing import Any, Final, cast

from odoo import api, http, models
from odoo.addons.web.controllers.binary import Binary
from odoo.addons.web.controllers.webmanifest import WebManifest
from odoo.tools import file_path

from launchplane.instance import SITE_LANE_VARIABLE

from .controllers import current
from .people import has_group

DARK_BLUE: Final = "#193348"
# A copy is made from the live site's data, so what it is called comes from which site it is, not from a saved setting.
COPIES: Final = {"testing": "LP Testing", "preview": "LP Preview"}


def app_folder() -> str:
    lane = os.environ.get(SITE_LANE_VARIABLE, "")
    return f"launchplane/static/app/{lane if lane in COPIES else 'live'}"


class OwnApp(models.AbstractModel):
    _inherit = "ir.http"

    # The shared add-ons would take the live site's name and icon from the company.
    @api.model
    def _pwa_has_company_icon(self) -> bool:
        return False

    @api.model
    def _pwa_name(self, _default: str) -> str:
        return COPIES.get(os.environ.get(SITE_LANE_VARIABLE, ""), "Launchplane")


class AppManifest(WebManifest):
    def _icon_path(self) -> str:  # pyright: ignore[reportIncompatibleMethodOverride] Odoo's own one names a fixed file
        return f"{app_folder()}/icon-192.png"

    def _get_webmanifest(self) -> dict[str, Any]:
        icons = [(size, size, "any") for size in ("192", "512")] + [("mask", "512", "maskable")]
        # The whole site is in the app, so coming back from the sign-in stays in it.
        return cast(dict[str, Any], super()._get_webmanifest()) | {
            "start_url": "/",
            "scope": "/",
            "background_color": DARK_BLUE,
            "theme_color": DARK_BLUE,
            "icons": [
                {"src": f"/launchplane/app/icon-{name}.png", "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
                for name, size, purpose in icons
            ],
        }

    def _get_service_worker_content(self) -> str:
        parent: Any = super()
        # noinspection PyProtectedMember
        worker = str(parent._get_service_worker_content())
        # Odoo gives its part on alerts to the same people.
        if not has_group(current.env, "base.group_user"):
            return worker
        return worker + Path(file_path("launchplane/static/worker/waiting_count.js")).read_text()

    @http.route(
        "/launchplane/app/<any('icon-180.png','icon-192.png','icon-512.png','icon-mask.png'):name>",
        type="http",
        auth="none",
        methods=["GET"],
        save_session=False,
    )
    def app_icon(self, name: str) -> http.Response:
        icon = Path(file_path(f"{app_folder()}/{name}")).read_bytes()
        return http.Response(icon, content_type="image/png")


class OwnLogo(Binary):
    # The company's logo is for its papers, which read it from the company. Screens ask here, and show Launchplane's own.
    @http.route()
    def company_logo(self, dbname: str | None = None, **_asked: str) -> http.Response:
        icon = Path(file_path(f"{app_folder()}/icon-192.png")).read_bytes()
        return http.Response(icon, content_type="image/png")
