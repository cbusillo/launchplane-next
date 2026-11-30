import os
import shlex
import socket
import subprocess
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from tests import bed
from tests.bed import odoo_compose, on_control

STORAGE_ROOT = PurePosixPath("/opt/launchplane-storage-watch")


def odoo_shell(source: str) -> str:
    command = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error"
    return on_control(f"{odoo_compose()} exec -T odoo sh -ec {shlex.quote(command)}", given=source)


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


@contextmanager
def storage_control() -> Generator[None]:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        yield
        return
    with socket.socket() as local:
        local.bind(("127.0.0.1", 0))
        port = local.getsockname()[1]
    remote_port = int(on_control(f"{odoo_compose()} port odoo 8069").strip().rsplit(":", 1)[1])
    url = f"http://127.0.0.1:{port}"
    forward = [*bed.CONTROL_SHELL, "-N", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{port}:127.0.0.1:{remote_port}"]
    with subprocess.Popen(forward) as tunnel:  # noqa: S603
        name = f"storage-watch-{uuid4().hex}"
        try:

            def ready() -> bool:
                if tunnel.poll() is not None:
                    raise RuntimeError("The control tunnel closed before the storage watch could start.")
                try:
                    with urllib.request.urlopen(f"{url}/web/health", timeout=2) as response:  # noqa: S310
                        return response.status == 200
                except OSError:
                    return False

            bed.wait_for(ready, seconds=30)
            token = odoo_shell(f"""from datetime import datetime, timedelta
keys = env["res.users.apikeys"].with_user(env.ref("base.user_admin"))
print(keys._generate("launchplane", {name!r}, datetime.now() + timedelta(hours=2)))
env.cr.commit()""").strip()
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(bed, "LAUNCHPLANE_URL", url)
                patch.setenv("LAUNCHPLANE_CONTROL_CONTAINER", on_control(f"{odoo_compose()} ps -q odoo").strip())
                patch.setenv("LAUNCHPLANE_TEST_BEARER", token)
                yield
        finally:
            tunnel.terminate()
            odoo_shell(
                f'domain = [("name", "=", {name!r}), ("user_id", "=", env.ref("base.user_admin").id)]\n'
                'env["res.users.apikeys"].search(domain)._remove()\nenv.cr.commit()'
            )
