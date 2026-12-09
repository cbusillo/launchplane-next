from pathlib import Path
from subprocess import CalledProcessError

import pytest

from tests.bed import needs_test_bed, odoo_exec, odoo_shell

pytestmark = needs_test_bed


def test_release_overlay_and_pbs_restore_use_the_deployed_storage() -> None:
    probe = Path(__file__).with_name("bed_release_storage.py").read_text()
    try:
        odoo_exec("worker", "/venv/bin/python", "-", given=probe)
    except CalledProcessError as error:
        pytest.fail(error.stderr or error.stdout, pytrace=False)


EGRESS_PROOF = """
from contextlib import closing, suppress
from ipaddress import IPv4Address
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

from docker.errors import NotFound
from launchplane.container_host import ContainerHost

from launchplane.job_egress import EGRESS_OUTSIDE, egress_name
from launchplane.test_settings import TestEndpoint

name = "step38-" + uuid4().hex[:10] + "-background-service"
image = {image!r}
serve = (
    "openssl req -nodes -x509 -newkey rsa:2048 -subj /CN=allowed.fixture "
    "-addext subjectAltName=DNS:allowed.fixture -keyout /tmp/key -out /tmp/cert >/dev/null 2>&1; "
    "printf allowed >/tmp/proof; "
    "exec python3 -m http.server --directory /tmp --tls-cert /tmp/cert --tls-key /tmp/key 9443"
)
host = ContainerHost.from_environment()
with closing(host.client):
    host.ensure_network(EGRESS_OUTSIDE, quiet=False)
    fixture = host.client.containers.run(
        image, [serve], entrypoint=["sh", "-ec"], name=name + "-target", network=EGRESS_OUTSIDE, detach=True,
    )
    try:
        for attempt in range(20):
            cert = fixture.exec_run(["cat", "/tmp/cert"])
            if cert.exit_code == 0:
                break
            sleep(0.3)
        assert cert.exit_code == 0, fixture.logs().decode()
        fixture.reload()
        address = fixture.attrs["NetworkSettings"]["Networks"][EGRESS_OUTSIDE]["IPAddress"]
        endpoint = TestEndpoint(hostname="allowed.fixture", address=IPv4Address(address), port=9443)
        network = host.ensure_testing_egress(name, (endpoint,))
        probe = '''
import socket
import ssl
import sys
import time
from urllib.request import urlopen

context = ssl.create_default_context(cadata=sys.argv[1])
for attempt in range(20):
    try:
        with urlopen("https://allowed.fixture:9443/proof", context=context, timeout=1) as response:
            assert response.read() == b"allowed"
        break
    except OSError:
        time.sleep(0.25)
else:
    raise RuntimeError("The declared endpoint never answered.")
try:
    with socket.create_connection((sys.argv[2], 9443), timeout=1):
        raise RuntimeError("A direct connection bypassed the approved endpoint.")
except OSError:
    print("The declared endpoint answered. Its direct address was unreachable.")
'''
        result = host.client.containers.run(
            image, ["-c", probe, cert.output.decode(), address], entrypoint=["python3"], network=network, remove=True,
        )
        print(result.decode())
    finally:
        with suppress(NotFound):
            host.client.containers.get(egress_name(name)).remove(force=True)
        with suppress(NotFound):
            host.client.networks.get(egress_name(name)).remove()
        fixture.remove(force=True)
"""


def test_testing_jobs_can_reach_a_declared_endpoint_but_cannot_connect_to_its_direct_address() -> None:
    dockerfile = Path(__file__).resolve().parents[1] / "deploy/odoo/Dockerfile"
    image = next(line.split()[1] for line in dockerfile.read_text().splitlines() if line.startswith("FROM "))
    output = odoo_shell(EGRESS_PROOF.format(image=image), executor=True)
    assert "The declared endpoint answered. Its direct address was unreachable." in output
