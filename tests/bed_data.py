import shlex

from tests.bed import ODOO_COMPOSE, on_control


def odoo_shell(source: str) -> str:
    command = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error"
    return on_control(f"{ODOO_COMPOSE} exec -T odoo sh -ec {shlex.quote(command)}", given=source)


def on_fixture_lane(product: str, lane: str, action: str) -> str:
    return odoo_shell(f"""from launchplane.act import Lanes
from launchplane.container_host import ContainerHost
from launchplane.instance import LaneBuild, new_generation
from launchplane.proxy import TraefikProxy
from launchplane.product import Product
from launchplane.telling import Witness
name, lane = {product!r}, {lane!r}
row = env["launchplane.product"].search([("name", "=", name)], limit=1)
description = Product.model_validate(row.description)
host = ContainerHost.from_environment()
lanes = Lanes(host, TraefikProxy(host), lambda _: description)
generation = new_generation()
witness = Witness(generation=generation, attempt=1)
{action}
""")


def remove_fixture_lane(product: str, lane: str) -> None:
    on_fixture_lane(
        product,
        lane,
        """lanes.retire(name, lane, witness=witness)
pairs = host.read((name, lane)).data_sets
for pair in sorted(pairs, key=lambda item: item.copy_of is None):
    lanes.retire(name, lane, pair.data_set, witness)""",
    )
