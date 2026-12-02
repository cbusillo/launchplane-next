"""Run the real cold-fetch watch with an isolated scratch engine, Odoo database and worker."""

import json
import os
import re
import runpy
import shlex
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest

from launchplane.storage import DATA, HELPER_IMAGE, STORAGE_READER
from tests import bed

PROJECT = "launchplane-cold-watch"
ENGINE = "lp-cold-watch-engine"
ROOT = "/opt/launchplane-odoo/deploy/odoo"
COMPOSE = f"cd {ROOT} && docker compose -p {PROJECT} -f compose.yaml -f cold-watch.yaml"
WEB = f"{PROJECT}-odoo-1"
PRIVATE = f"{ROOT}/cold-watch-private"
COLD_HOST = "cold-scratch"
COLD_TLS = "/run/launchplane-cold-tls"
CREDENTIALS = ("reader/app-id", "reader/installation-id", "reader/private-key.pem", "registry.env")


def stage_credentials(primary: str) -> None:
    owner = int(bed.on_control(f"docker exec {primary} id -u"))
    group = int(bed.on_control(f"docker exec {primary} id -g"))
    bed.on_control(f"install -d -m 0700 {PRIVATE}; install -d -m 0700 -o {owner} -g {group} {PRIVATE}/reader")
    for name in CREDENTIALS:
        target = f"{PRIVATE}/{name}"
        command = f"set -eu; umask 077; cat > {target}"
        if name.startswith("reader/"):
            command += f"; chown {owner}:{group} {target}"
        with (Path("deploy/odoo/private") / name).open("rb") as source:
            subprocess.run([*bed.CONTROL_SHELL, command], stdin=source, check=True)  # noqa: S603


def stage_isolated_tls(scratch: str, dataset: str, primary: str) -> None:
    with TemporaryDirectory() as directory:
        source = Path(directory)
        tool = runpy.run_path("deploy/odoo/host_access.py")
        tool["make_issuer"](source, "/CN=Launchplane isolated cold watch", 2)
        copies = {role: source / role for role in ("server", "web", "executor")}
        for role, folder in copies.items():
            folder.mkdir()
            usage = f"serverAuth\nsubjectAltName=DNS:{scratch}" if role == "server" else "clientAuth"
            tool["sign_leaf"](folder, source, f"/CN={scratch if role == 'server' else role}", 1, usage)
        host = f"{PRIVATE}/tls/hosts/{COLD_HOST}"
        executor = f"{PRIVATE}/executor-tls/{COLD_HOST}"
        bed.on_control(f"install -d -m 0755 {host}/generations/cold {executor}; ln -sfn generations/cold {host}/current")
        bed.on_scratch(f"install -d -m 0700 {COLD_TLS}")
        for role, shell, where, key, leaf in (
            ("server", bed.SCRATCH_SHELL, COLD_TLS, "key.pem", "cert.pem"),
            ("web", bed.CONTROL_SHELL, f"{host}/current", "key.pem", "cert.pem"),
            ("executor", bed.CONTROL_SHELL, f"{host}/current", "executor-key.pem", "executor.pem"),
        ):
            for file, destination in (
                (source / "issuer.pem", f"{where}/ca.pem"),
                (copies[role] / "cert.pem", f"{where}/{leaf}"),
                (copies[role] / "key.pem", f"{executor}/key.pem" if role == "executor" else f"{where}/{key}"),
            ):
                with file.open("rb") as stream:
                    subprocess.run([*shell, f"umask 077; cat > {shlex.quote(destination)}"], stdin=stream, check=True)  # noqa: S603
        owner = int(bed.on_control(f"docker exec {primary} id -u"))
        bed.on_control(
            f"chown -R {owner} {host}/generations/cold {executor}; "
            f"ln -sf /run/launchplane/executor-tls/{COLD_HOST}/key.pem {host}/current/executor-key.pem"
        )
        bed.on_control(f"cat > {host}/address", given=f"tcp://{scratch}:2477")
        bed.on_control(f"cat > {host}/storage", given=dataset)
        bed.on_scratch(f"cat > {COLD_TLS}/zfs.py", given=Path("src/launchplane/zfs_clone.py").read_text())


def odoo_shell(source: str) -> str:
    shell = 'export PGPASSWORD="$(cat /run/secrets/odoo_password)"; exec odoo shell -c /etc/odoo.conf --no-http --log-level=error'
    return bed.on_control(shlex.join(["docker", "exec", "-i", WEB, "sh", "-ec", shell]), given=source).strip()


def prepare_control(scratch: str, dataset: str) -> None:
    primary = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
    user = bed.on_control(f"docker inspect --format '{{{{.Config.User}}}}' {primary}").strip()
    image = bed.on_control(f"docker inspect --format '{{{{.Image}}}}' {primary}").strip()
    bed.on_control(f"docker image tag {shlex.quote(image)} {PROJECT}:observed")
    override = f"""x-watch: &watch
  image: {PROJECT}:observed
  pull_policy: never
  user: {json.dumps(user)}
  environment:
    HOME: /volumes/data
    LAUNCHPLANE_STORAGE_DATASET: {json.dumps(dataset)}
    LAUNCHPLANE_CONTAINER_HOST: {json.dumps(f"tcp://{scratch}:2477")}
    LAUNCHPLANE_DEFAULT_HOST: {COLD_HOST}
    LAUNCHPLANE_PUBLIC_ORIGIN: {json.dumps(urlunsplit(("http", f"{scratch}:8845", "", "", "")))}
services:
  odoo:
    <<: *watch
    volumes:
      - ./cold-watch-private/reader:/run/launchplane/reader:ro
      - ./cold-watch-private/tls:/run/launchplane/tls:ro
    ports: !override ["8876:8069"]
  worker:
    <<: *watch
    volumes:
      - ./cold-watch-private/tls:/run/launchplane/tls:ro
      - ./cold-watch-private/executor-tls:/run/launchplane/executor-tls:ro
    env_file: !override
      - path: ./cold-watch-private/registry.env
        required: false
"""
    bed.on_control(f"cd {ROOT} && cat >cold-watch.yaml", given=override)
    bed.on_control(f"{COMPOSE} down --volumes --remove-orphans")
    stage_credentials(primary)
    stage_isolated_tls(scratch, dataset, primary)


def fresh_engine(dataset: str) -> None:
    bed.on_scratch(
        f"set -eu; if docker container inspect {ENGINE} >/dev/null 2>&1; then "
        f"""test "$(docker inspect -f '{{{{index .Config.Labels "launchplane.proof"}}}}' {ENGINE})" = {PROJECT}; """
        f"docker rm -fv {ENGINE} >/dev/null; fi; "
        f"zfs create -o mountpoint=none -o launchplane:proof={PROJECT} {shlex.quote(dataset)}; "
        f"docker run -d --name {ENGINE} --label launchplane.proof={PROJECT} --privileged -e DOCKER_TLS_CERTDIR= "
        f"-p 2477:2376 -p 8845:80 -v {COLD_TLS}:/bed-tls:ro -v {DATA}:{DATA}:rshared docker:29-dind dockerd "
        "-H unix:///var/run/docker.sock -H tcp://0.0.0.0:2376 --tlsverify --tlscacert=/bed-tls/ca.pem "
        "--tlscert=/bed-tls/cert.pem --tlskey=/bed-tls/key.pem --bip=10.252.0.1/24 --default-address-pool=base=10.251.0.0/16,size=24"
    )
    bed.on_scratch(
        f"for n in $(seq 60); do docker exec {ENGINE} docker --host unix:///var/run/docker.sock info >/dev/null 2>&1 "
        "&& exit 0; sleep 1; done; exit 1"
    )
    bed.on_scratch(
        f"docker image save {HELPER_IMAGE} | docker exec -i {ENGINE} docker --host unix:///var/run/docker.sock image load"
    )
    bed.on_scratch(
        f"docker exec {ENGINE} docker run -d --name {STORAGE_READER} --network none --read-only --cap-drop ALL "
        f"--device /dev/zfs:/dev/zfs:rw -v /bed-tls/zfs.py:/launchplane-zfs.py:ro -v {DATA}:{DATA}:ro,rslave "
        f"{HELPER_IMAGE} sleep infinity"
    )


def start_control() -> None:
    bed.on_control(f"{COMPOSE} up -d --no-build --wait db")
    owner = bed.on_control(f"{COMPOSE} run --rm -T --no-deps --entrypoint id odoo -u").strip()
    group = bed.on_control(f"{COMPOSE} run --rm -T --no-deps --entrypoint id odoo -g").strip()
    permissions = (
        f"chown {int(owner)}:{int(group)} /volumes/data && "
        f"install -d -o {int(owner)} -g {int(group)} -m 0700 /volumes/data/sessions /volumes/data/filestore"
    )
    bed.on_control(f"{COMPOSE} run --rm -T --no-deps --user 0:0 --entrypoint sh odoo -ec {shlex.quote(permissions)}")
    bed.on_control(
        f"{COMPOSE} run --rm -T --no-deps odoo odoo -c /etc/odoo.conf -i launchplane --without-demo --no-http --stop-after-init"
    )
    bed.on_control(f"{COMPOSE} up -d --no-build --wait odoo worker")
    odoo_shell(f"env['launchplane.host'].with_user(env.ref('base.user_admin')).create({{'name': {COLD_HOST!r}}})\nenv.cr.commit()")


def watch(dataset: str) -> int:
    control = urlsplit(bed.LAUNCHPLANE_URL).hostname
    if not control or not os.environ.get("LAUNCHPLANE_SCRATCH_ADDRESS") or os.environ.get("LAUNCHPLANE_TEST_ENGINE"):
        raise ValueError("Supply the assigned control URL, outer scratch address and the two bed shells for the cold watch.")
    scratch = bed.SCRATCH_ADDRESS
    prepare_control(scratch, dataset)
    fresh_engine(dataset)
    start_control()
    key_name = f"cold-watch-{uuid4()}"
    expires = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    try:
        token = odoo_shell(
            'from datetime import datetime\nkeys = env["res.users.apikeys"].with_user(env.ref("base.user_admin"))\n'
            f'key = keys._generate("launchplane", {key_name!r}, datetime.fromisoformat({expires!r}))\nenv.cr.commit()\nprint(key)\n'
        )
        environment = {
            "LAUNCHPLANE_COLD_FETCH_PROOF": "1",
            "LAUNCHPLANE_TEST_ENGINE": ENGINE,
            "LAUNCHPLANE_CONTROL_CONTAINER": WEB,
            "LAUNCHPLANE_COLD_WORKER": f"{PROJECT}-worker-1",
            "LAUNCHPLANE_TEST_BEARER": token,
            "LAUNCHPLANE_URL": urlunsplit(("http", f"{control}:8876", "", "", "")),
            "LAUNCHPLANE_SCRATCH_ADDRESS": f"{scratch}:8845",
            "LAUNCHPLANE_VISITOR_URL": urlunsplit(("http", f"{scratch}:8845", "", "", "")),
        }
        with pytest.MonkeyPatch.context() as patch:
            for name, value in environment.items():
                patch.setenv(name, value)
            patch.setattr(bed, "LAUNCHPLANE_URL", environment["LAUNCHPLANE_URL"])
            patch.setattr(bed, "SCRATCH_ADDRESS", environment["LAUNCHPLANE_SCRATCH_ADDRESS"])
            return pytest.main(["-qs", "--tb=short", "tests/test_bed_cold_fetch.py"])

    finally:
        odoo_shell(f'env["res.users.apikeys"].search([("name", "=", {key_name!r})])._remove()\nenv.cr.commit()\n')


@contextmanager
def custody(shell: list[str], cleanup: str) -> Generator[None]:
    script = f"echo locked; cat >/dev/null; {{ {cleanup}; }} >/dev/null"
    lock = shlex.join(["flock", "-n", "/run/lock/launchplane-cold-replay.lock", "sh", "-ec", script])
    with subprocess.Popen([*shell, lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:  # noqa: S603
        if not process.stdout or process.stdout.readline().strip() != "locked":
            raise RuntimeError("Another cold replay is using the isolated watch.")
        yield
    if process.returncode:
        raise RuntimeError("The isolated cold-watch cleanup failed.")


def replay() -> int:
    root = bed.odoo_exec("odoo", "printenv", "LAUNCHPLANE_STORAGE_DATASET").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)+", root):
        raise ValueError("The cold watch needs a delegated scratch ZFS dataset.")
    dataset = f"{root}/{PROJECT}"
    files = " ".join(f"{PRIVATE}/{name}" for name in CREDENTIALS)
    control_cleanup = (
        f"if test -f {ROOT}/cold-watch.yaml; then {COMPOSE} down --volumes --remove-orphans; fi; "
        f"rm -f -- {files}; rm -rf -- {PRIVATE}/tls {PRIVATE}/executor-tls"
    )
    engine_cleanup = (
        f"if docker container inspect {ENGINE} >/dev/null 2>&1; then "
        f"""test "$(docker inspect -f '{{{{index .Config.Labels "launchplane.proof"}}}}' {ENGINE})" = {PROJECT}; """
        f"docker rm -fv {ENGINE}; fi; "
        f"if zfs list -H -o name {dataset} >/dev/null 2>&1; then "
        f'test "$(zfs get -H -o value launchplane:proof {dataset})" = {PROJECT} && zfs destroy -r {dataset}; fi; '
        f"rm -rf -- {COLD_TLS}"
    )
    with custody(bed.CONTROL_SHELL, control_cleanup), custody(bed.SCRATCH_SHELL, engine_cleanup):
        return watch(dataset)


if __name__ == "__main__":
    raise SystemExit(replay())
