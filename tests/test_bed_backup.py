import json
from pathlib import Path
from subprocess import CalledProcessError

import pytest

from tests.bed import needs_test_bed, odoo_exec, odoo_shell
from tests.odoo_product import TK, first_start_product
from tests.recorded_git_host import LATER_RUN, RUN, build_of

pytestmark = needs_test_bed


def test_release_overlay_and_pbs_restore_use_the_deployed_storage() -> None:
    probe = Path(__file__).with_name("bed_release_storage.py").read_text()
    try:
        odoo_exec("worker", "/venv/bin/python", "-", given=probe)
    except CalledProcessError as error:
        pytest.fail(error.stderr or error.stdout, pytrace=False)


def test_worker_loads_the_stopped_legacy_pair_on_the_same_host() -> None:
    probe = Path(__file__).with_name("bed_legacy_load.py").read_text()
    assert TK.database is not None
    try:
        odoo_exec("worker", "/venv/bin/python", "-", TK.database.image, given=probe)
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
        network = host.ensure_egress(name, (endpoint,))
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


PRIVATE_SOURCE_PROOF = """
from contextlib import closing
from time import sleep
from uuid import uuid4

from launchplane.container_host import ContainerHost
from launchplane.job_egress import EGRESS_OUTSIDE
from launchplane.test_settings import TestEndpoint

host = ContainerHost.from_environment()
name = "testing-private-source-" + uuid4().hex[:10]
image = IMAGE
with closing(host.client):
    host.ensure_network(EGRESS_OUTSIDE, quiet=False)
    source = host.client.containers.run(
        image, name=name + "-db", detach=True, network=EGRESS_OUTSIDE,
        environment={"POSTGRES_PASSWORD": "fixture-admin-password"},
    )
    try:
        setup = (
            "CREATE ROLE testing_reader LOGIN PASSWORD 'fixture-reader-password'; "
            "CREATE TABLE witness (value text); INSERT INTO witness VALUES ('fixture-account'); "
            "GRANT SELECT ON witness TO testing_reader;"
        )
        for _ in range(30):
            ready = source.exec_run(["pg_isready", "-h", "127.0.0.1", "-U", "postgres"])
            if ready.exit_code == 0:
                break
            sleep(0.3)
        made = source.exec_run(["psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-c", setup])
        assert ready.exit_code == 0 and made.exit_code == 0
        source.reload()
        address = source.attrs["NetworkSettings"]["Networks"][EGRESS_OUTSIDE]["IPAddress"]
        endpoint = TestEndpoint(hostname="private.fixture", port=5432, address=address, private=True)
        network = host.ensure_egress(name, (endpoint,))
        command = [
            "psql", "--no-password", "-d", "postgres", "-At", "-c",
            "SELECT current_user, value, has_table_privilege(current_user, 'witness', 'INSERT') FROM witness",
        ]
        env = {"PGHOST": "private.fixture", "PGUSER": "testing_reader",
               "PGPASSWORD": "fixture-reader-password", "PGCONNECT_TIMEOUT": "2"}
        seen = host.client.containers.run(image, command, network=network, environment=env, remove=True)
        assert seen.decode().strip() == "testing_reader|fixture-account|f"
        env["PGHOST"] = address
        host.client.containers.run(
            image, ["sh", "-ec", 'if psql --no-password -d postgres -At -c "SELECT 1"; then exit 1; fi'],
            network=network, environment=env, remove=True,
        )
        print("The private read-only source answered through its declaration, and the direct address was unreachable.")
    finally:
        try:
            host.retire_instance(name)
        finally:
            source.remove(force=True)
"""


def test_the_private_fixture_answers_through_its_route_and_its_direct_address_stays_closed() -> None:
    assert TK.database is not None
    proof = PRIVATE_SOURCE_PROOF.replace("image = IMAGE", f"image = {TK.database.image!r}")
    result = odoo_shell(proof, executor=True)
    assert "The private read-only source answered through its declaration, and the direct address was unreachable." in result


@pytest.mark.isolated_bed
def test_production_jobs_and_mail_run_once_through_release_restart_and_rollback() -> None:
    production_case("main()", "mail")


@pytest.mark.isolated_bed
def test_reopen_the_committed_release_after_a_form_write_and_database_restart() -> None:
    production_case("exercise_reopen()", "website_crm")


def production_case(case: str, module: str) -> None:
    probe = Path(__file__).with_name("bed_production_jobs.py").read_text() + "\n" + case + "\n"
    description = first_start_product(modules=(module,)).model_dump(mode="json")
    fixture = json.dumps([description, build_of(RUN), build_of(LATER_RUN)])
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", fixture, given=probe)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201
