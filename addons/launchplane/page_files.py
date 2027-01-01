import logging
from time import monotonic
from typing import Any

from odoo import models

from launchplane.instance import is_test_copy

_logger = logging.getLogger(__name__)


class PageFiles(models.AbstractModel):
    _inherit = "ir.qweb"

    # Odoo tells open pages about an update when it makes the page files, and it leaves that to the first fresh page. The
    # end of an update is the first moment when it knows every module. A copy's messages are deleted after its update.
    def _register_hook(self) -> None:
        parent: Any = super()
        parent._register_hook()
        registry: Any = self.env.registry
        if registry.updated_modules and not is_test_copy():
            self._make_page_files()

    def _make_page_files(self) -> None:
        bundles: Any = self
        started = monotonic()
        # noinspection PyBroadException
        try:
            with self.env.cr.savepoint():
                # noinspection PyProtectedMember
                bundles._get_asset_bundle("web.assets_web", css=False).js()
        except Exception:
            _logger.warning("The page files could not be made during the update. The first fresh page makes them.", exc_info=True)
        else:
            _logger.info("The page files were ready after %.1f seconds", monotonic() - started)
