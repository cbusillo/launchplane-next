import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from launchplane.proxy import PRODUCT_HTTPS_PORT

PEOPLE_TESTS = [
    "tests/test_odoo_running.py",
    "tests/test_bed_requests.py::test_database_outage_refuses_a_move_and_preserves_the_serving_build",
    "tests/test_bed_what_is_running.py",
    "tests/test_bed_people.py",
]
CONTROL_READ_LOCK_SECONDS = 30


def control_data_command(directory: str, *args: str) -> str:
    guard = shlex.join(["./upgrade-offline", "--guard", *args])
    return f"cd {shlex.quote(directory)} && LAUNCHPLANE_UPGRADE_LOCK_WAIT={CONTROL_READ_LOCK_SECONDS:d} {guard}"


def odoo_shell(control: list[str], directory: str, container: str, code: str) -> str:
    shell = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --log-level=error"
    command = control_data_command(directory, "docker", "exec", "-i", container, "sh", "-ec", shell)
    return subprocess.run([*control, command], input=code, text=True, stdout=subprocess.PIPE, check=True).stdout.strip()  # noqa: S603


def issue_bearer(control: list[str], directory: str, container: str, name: str, *, hours: int = 1) -> str:
    token = odoo_shell(
        control,
        directory,
        container,
        f"""
from datetime import timedelta
from odoo.fields import Datetime
keys = env["res.users.apikeys"].with_user(env.ref("base.user_admin"))
token = keys._generate("launchplane", {name!r}, Datetime.now() + timedelta(hours={hours:d}))
env.cr.commit()
print(token)
""",
    )
    if len(token.split()) != 1:
        raise RuntimeError("Odoo did not issue the scoped watch bearer.")
    return token


def revoke_bearer(control: list[str], directory: str, container: str, name: str) -> None:
    odoo_shell(
        control,
        directory,
        container,
        f"""
keys = env["res.users.apikeys"]
keys.search([("name", "=", {name!r}), ("user_id", "=", env.ref("base.user_admin").id)])._remove()
env.cr.commit()
""",
    )


@contextmanager
def bearer(control: list[str], directory: str, container: str) -> Generator[str]:
    name = f"launchplane-watch-{uuid4()}"
    try:
        yield issue_bearer(control, directory, container, name)
    finally:
        revoke_bearer(control, directory, container, name)


@contextmanager
def forward(helper: str, address: str, port: int, *, scheme: str = "http") -> Generator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        local_port = listener.getsockname()[1]
    mapping = f"127.0.0.1:{local_port}:{address}:{port}"
    with subprocess.Popen([helper, "-N", "-o", "ExitOnForwardFailure=yes", "-L", mapping]) as process:  # noqa: S603
        try:
            deadline = time.monotonic() + 15
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"{helper} could not forward port {port}.")
                try:
                    with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
            yield f"{scheme}://127.0.0.1:{local_port}"
        finally:
            process.terminate()


def watch() -> int:
    parser = argparse.ArgumentParser(description="Watch Odoo reads on a disposable Launchplane bed.")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--bed", type=int)
    choice.add_argument("--local-http", action="store_true", help="Check the local Compose HTTP service in CI.")
    parser.add_argument("--project", default="launchplane-odoo")
    args = parser.parse_args()
    env = os.environ.copy()
    container = f"{args.project}-odoo-1"
    control = ["bash", "-c"] if args.local_http else [f"lp-control-{args.bed}"]
    with ExitStack() as stack:
        if args.local_http:
            directory = str(Path(__file__).resolve().parents[1] / "deploy/odoo")
            env["LAUNCHPLANE_ODOO_URL"] = "http://127.0.0.1:8701"
            targets = ["tests/test_odoo_running.py"]
        else:
            label = '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'
            project = shlex.join(["docker", "inspect", "--format", label, f"{args.project}-db-1"])
            directory = subprocess.check_output([*control, project], text=True).strip()  # noqa: S603
            subprocess.run([*control, control_data_command(directory, "true")], check=True)  # noqa: S603
            template = '{{json (index .NetworkSettings.Ports "8069/tcp")}}'
            command = shlex.join(["docker", "inspect", "--format", template, container])
            published = subprocess.check_output([*control, command], text=True).strip()  # noqa: S603
            binding = json.loads(published)[0]
            host = binding["HostIp"]
            url = stack.enter_context(forward(control[0], "127.0.0.1" if host == "0.0.0.0" else host, int(binding["HostPort"])))  # noqa: S104
            scratch = f"lp-scratch-{args.bed}"
            address_file = 'cat "$LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS/hosts/$LAUNCHPLANE_DEFAULT_HOST/address"'
            scratch_uri = subprocess.check_output(  # noqa: S603
                [*control, shlex.join(["docker", "exec", container, "sh", "-ec", address_file])], text=True
            ).strip()
            env.update(
                LAUNCHPLANE_URL=url,
                LAUNCHPLANE_ODOO_URL=url,
                LAUNCHPLANE_CONTROL_CONTAINER=container,
                LAUNCHPLANE_CONTROL_SHELL=control[0],
                LAUNCHPLANE_SCRATCH_SHELL=scratch,
                LAUNCHPLANE_SCRATCH_ADDRESS=urlsplit(scratch_uri).hostname or "",
                LAUNCHPLANE_VISITOR_URL=stack.enter_context(forward(scratch, "127.0.0.1", PRODUCT_HTTPS_PORT, scheme="https")),
                LAUNCHPLANE_ODOO_DEPLOY=directory,
                LAUNCHPLANE_PEOPLE_PROOF="1",
                LAUNCHPLANE_TEST_WEBSITE="people-watch-site",
            )
            product = env["LAUNCHPLANE_TEST_WEBSITE"]
            odoo_shell(
                control,
                directory,
                container,
                f"""
model = env["launchplane.product"]
admin = env.ref("base.user_admin")
if not model.search_count([("name", "=", {product!r})]):
    model.create({{"name": {product!r}, "client_id": admin.partner_id.id, "responsible_id": admin.id}})
env.cr.commit()
""",
            )
            targets = PEOPLE_TESTS
        requests.get(env["LAUNCHPLANE_ODOO_URL"] + "/web/health", timeout=15).raise_for_status()
        env["LAUNCHPLANE_TEST_BEARER"] = stack.enter_context(bearer(control, directory, container))
        return subprocess.run(  # noqa: S603
            [sys.executable, "-m", "pytest", "-v", "--tb=short", *targets],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(watch())
