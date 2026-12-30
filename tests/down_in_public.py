"""Breaks the build it runs in: it passes every check behind Back soon, and only the look at its public page finds it down."""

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
