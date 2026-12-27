import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from launchplane.odoo import PUBLIC_PICTURES, TESTING_CHECK
from launchplane.refreshing import private_import_command


def test_only_the_sites_active_style_and_its_public_font_are_kept(tmp_path: Path) -> None:
    env = MagicMock()
    urls = ["/web/content/2/google-font-Example", "https://fonts.example.invalid/"]
    site = Mock(id=1, env=env, _get_font_urls=Mock(return_value=urls))
    site.with_context.return_value = site
    target = "/example/static/palette.scss"
    path = "/_custom/web.assets_frontend" + target
    model = env.__getitem__.return_value
    model.search.return_value = [SimpleNamespace(target=target, path=path)]
    base = {
        "website_id": site,
        "res_model": False,
        "res_id": False,
        "res_field": False,
        "type": "binary",
        "public": True,
        "_name": "ir.attachment",
    }
    family = SimpleNamespace(**base, id=2, mimetype="text/css", raw=b"@font-face{src:url(/web/content/example.face/font.woff2)}")
    face = SimpleNamespace(**base, id=3, mimetype="font/woff2", original_id=family, raw=b"wOF2 sample")
    env.ref.return_value = face
    styles = [
        SimpleNamespace(**(base | attrs), id=number, name="palette.scss", mimetype="text/scss", raw=b"$ink: blue;")
        for number, attrs in enumerate(
            [
                {"url": path, "public": False},
                {"url": path, "res_model": "crm.lead", "res_id": 12},
                {"url": path, "res_model": "res.partner", "res_id": 13},
                {"url": path, "website_id": Mock(id=2)},
                {"url": "/_custom/unused" + target},
                {"url": path},
            ],
            start=4,
        )
    ]

    def selected(paths: list[str], _operator: str) -> list[SimpleNamespace]:
        return [style for style in styles if style.url in paths]

    model.configure_mock(_get_custom_attachment=Mock(side_effect=selected))
    env.cr.fetchall.side_effect = [[(styles[-1].id,)], []]
    attachments = Mock()
    attachments.search.return_value = []

    def browse(numbers: Iterable[int] = ()) -> Mock:
        found = Mock(ids=list(numbers))
        found.exists.return_value = [family] if family.id in numbers else []
        found.mapped.return_value = []
        return found

    attachments.browse.side_effect = browse
    scope: dict[str, Any] = {
        "env": env,
        "SQL": MagicMock(),
        "rows": MagicMock(),
        "store": tmp_path / "files",
        "attachments": attachments,
        "image_detail": "/sample",
        "initial_picture_scrub": True,
        "public_websites": lambda: [site],
        "website_company_contacts": Mock(return_value=()),
        "photo_rules": {},
        "json": json,
        "hashlib": hashlib,
        "re": re,
    }
    exec(PUBLIC_PICTURES, scope)  # noqa: S102 the worker runs this same code
    assert scope["observed"] == {str(item.id): hashlib.sha256(item.raw).hexdigest() for item in (family, face, styles[0])}

    # An update can add an app icon, but the font can no longer be kept if it now belongs to a private record.
    image = b"example icon"
    owner = Mock(web_icon="example,static/icon.png", _compute_web_icon_data=Mock(return_value=image))
    env.__contains__.side_effect = {"ir.ui.menu"}.__contains__
    model.with_context().browse().exists.return_value = owner
    env.cr.fetchall.side_effect = [[(styles[-1].id,)], []]
    face.res_model, face.res_id = "crm.lead", 13
    icon = SimpleNamespace(
        **(base | {"res_model": "ir.ui.menu", "res_id": 14, "res_field": "web_icon_data"}),
        id=15,
        raw=image,
        checksum=hashlib.sha256(image).hexdigest(),
        store_fname=False,
    )
    attachments.search.return_value = [icon]
    scope.update(initial_picture_scrub=False, guess_mimetype=Mock(return_value="image/png"))
    exec(PUBLIC_PICTURES, scope)  # noqa: S102 the update is scrubbed a second time
    assert set(scope["observed"]) == {str(item.id) for item in (family, styles[0], icon)}


@pytest.mark.parametrize("legacy", [False, True])
def test_a_css_error_stops_the_copy_even_when_odoo_returns_a_stylesheet(*, legacy: bool) -> None:
    setup = """
from unittest.mock import MagicMock
env = MagicMock()
env['ir.config_parameter'].sudo().get_str.return_value = 'True'
site = MagicMock()
public_websites = lambda: [site]
bundle = site.with_context().env['ir.qweb']._get_asset_bundle()
bundle.css_errors = []
def compile_styles():
    bundle.css_errors.append('private compiler output')
    return 'body { color: black; }'
bundle.preprocess_css = compile_styles
"""
    command = (sys.executable, "-c", setup + TESTING_CHECK)
    if legacy:
        command = private_import_command("testing-check", command)
    result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 local test fixture
    assert result.returncode != 0
    assert "web.assets_frontend" in result.stdout + result.stderr
    assert "private compiler output" not in result.stdout + result.stderr
