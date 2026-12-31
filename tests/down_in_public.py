"""Breaks the build it runs in. It passes every check behind Back soon, changes data as it updates, and only the look at its
public page finds it down."""

from ast import literal_eval
from pathlib import Path

controller = Path("/odoo/addons/web/controllers/home.py")
source = controller.read_text()
health = "    def health(self, db_server_status=False):\n"
assert source.count(health) == 1
down = (
    '        if request.httprequest.headers.get("X-Launchplane-Probe"):\n'
    '            return request.make_response("Down on purpose.", status=503)\n'
)
controller.write_text(source.replace(health, health + down))

addon = Path("/opt/project/addons/launchplane")
manifest = addon / "__manifest__.py"
described = manifest.read_text()
earlier = literal_eval(described)["version"]
stem, _, patch = earlier.rpartition(".")
version = f"{stem}.{int(patch) + 1}"
manifest.write_text(described.replace(f'"{earlier}"', f'"{version}"', 1))
upgrade = addon / "upgrades" / version
upgrade.mkdir(parents=True)
(upgrade / "post-drill.py").write_text(
    """from odoo import SUPERUSER_ID, api

def migrate(cr, _version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    settings, file = env["ir.config_parameter"], env["ir.attachment"].search([("name", "=", "drill")])
    changed = settings.get_str("launchplane.drill") + ", changed by the update"
    settings.set_str("launchplane.drill", changed)
    file.raw = changed.encode()
"""
)
