import argparse
import base64
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from launchplane.storage import HELPER_IMAGE
from tests.backup_fixture import DEPLOY, MISSING_PAIR, BackupPair, Bed, on_bed, verify_pair
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.watch import issue_bearer, revoke_bearer

ROOT = Path(__file__).resolve().parents[1]
PROBES = {"LAUNCHPLANE_EXECUTOR_PROOF": "1", "LAUNCHPLANE_FIRST_START_PROBE": "1", "LAUNCHPLANE_PEOPLE_PROOF": "1"}
FIXTURE_SETTINGS = (
    "LAUNCHPLANE_BED_ALLOCATION",
    "LAUNCHPLANE_FIRST_START_DESCRIPTION",
    "LAUNCHPLANE_RECORDED_GIT_HOST_PORT",
    "LAUNCHPLANE_SCRATCH_PORT",
    "LAUNCHPLANE_SELF_PROOF",
    "LAUNCHPLANE_UPGRADE_IMAGE",
    "LAUNCHPLANE_COLD_FETCH_PROOF",
    "LAUNCHPLANE_COLD_WORKER",
    "LAUNCHPLANE_TEST_ENGINE",
    "LAUNCHPLANE_SIZE_WATCH",
    "LAUNCHPLANE_ENROLLED_ATTACH_PROOF",
    "LAUNCHPLANE_SCRATCH_REBOOT_SHELL",
)


def control_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.netloc or url.username:
        raise ValueError("Set LAUNCHPLANE_URL to the assigned control bed URL.")
    authority = url.netloc.removesuffix(":8700") + ":8701" if url.port == 8700 else url.netloc
    return urlunsplit((url.scheme, authority, "", "", ""))


def registry_auth(registry: str) -> str:
    local = ROOT / "deploy/odoo/private/registry.env"
    source = local.read_text() if local.is_file() else ""
    values = dict(item.split("=", 1) for item in shlex.split(source, comments=True) if "=" in item)
    if (
        values.get("LAUNCHPLANE_REGISTRY") != registry
        or not {"LAUNCHPLANE_REGISTRY_USER", "LAUNCHPLANE_REGISTRY_PASSWORD"} <= values.keys()
    ):
        raise RuntimeError(
            f"The pinned Odoo fixtures are absent. Set the read-only {registry} credential in deploy/odoo/private/registry.env."
        )
    token = base64.b64encode(f"{values['LAUNCHPLANE_REGISTRY_USER']}:{values['LAUNCHPLANE_REGISTRY_PASSWORD']}".encode()).decode()
    return json.dumps({"auths": {registry: {"auth": token}}})


def prepare_odoo_images(control: list[str], scratch: list[str], paired: str) -> None:
    images = (build_of(RUN), build_of(LATER_RUN))
    missing = on_bed(
        scratch,
        f'for image in {shlex.join(images)}; do docker image inspect "$image" >/dev/null 2>&1 || printf \'%s\\n\' "$image"; done',
    ).splitlines()
    if not missing:
        return
    registry = images[0].partition("/")[0]
    command = f"""
set -eu
cd {DEPLOY}
umask 077
config=$(mktemp -d)
trap 'unlink "$config/config.json"; rmdir "$config"' EXIT
cat > "$config/config.json"
base=tls/hosts/{shlex.quote(paired)}
certificate="$base/current"
generation=$(basename "$(readlink -f "$certificate")")
for image in {shlex.join(missing)}; do
    docker --config "$config" --host "$(cat "$base/address")" --tlsverify \\
        --tlscacert "$certificate/ca.pem" --tlscert "$certificate/executor.pem" \\
        --tlskey "executor-tls/{shlex.quote(paired)}/$generation/key.pem" pull --quiet "$image"
done
"""
    on_bed(control, command, given=registry_auth(registry))


def prepare_storage(scratch: list[str]) -> None:
    image = shlex.quote(HELPER_IMAGE)
    on_bed(
        scratch, f"docker image inspect {image} >/dev/null 2>&1 || sh -s", given=(ROOT / "deploy/build-storage-helper").read_text()
    )


def prepare_paired_host(control: list[str], scratch: list[str], address: str, name: str) -> str:
    slug = shlex.quote(name)
    verify = f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py verify {slug}"
    root = f"{DEPLOY}/tls/hosts/{slug}"
    ready = on_bed(control, f"if test -e {root}/approved; then echo approved; fi")
    if ready != "approved":
        if len(control) != 1 or len(scratch) != 1:
            raise ValueError("Use the assigned single-command test-bed helpers to prepare an attachment.")
        subprocess.run([ROOT / "scripts/prepare-bed-host", control[0], scratch[0], name, address, "30"], check=True)  # noqa: S603
        on_bed(control, f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py attach {slug}")
        on_bed(control, "systemctl start launchplane-host-renewal.service")
    on_bed(control, verify)
    return on_bed(control, f"cat {root}/address")


def deploy(env: dict[str, str]) -> dict[str, str]:
    deployed = subprocess.check_output([ROOT / "scripts/deploy-control"], env=env | PROBES, stderr=sys.stderr, text=True)  # noqa: S603
    sys.stderr.write(deployed)
    names = dict(
        line.split("=", 1)
        for line in deployed.splitlines()
        if line.startswith(("LAUNCHPLANE_CONTROL_CONTAINER=", "LAUNCHPLANE_WORKER_CONTAINER="))
    )
    return names


def deployed_settings(
    control: list[str], scratch: list[str], env: dict[str, str], *, public_fixtures: bool = False
) -> dict[str, str]:
    if not env.get("LAUNCHPLANE_URL") or not env.get("LAUNCHPLANE_SCRATCH_ADDRESS"):
        raise ValueError("Set the assigned control URL and scratch address before setting up the bed tests.")
    names = deploy(env)
    for role in ("LAUNCHPLANE_CONTROL_CONTAINER", "LAUNCHPLANE_WORKER_CONTAINER"):
        command = shlex.join(["docker", "exec", names[role], "printenv", "LAUNCHPLANE_FIRST_START_PROBE"])
        if on_bed(control, command) != "1":
            raise RuntimeError(f"The test probe was not enabled in {names[role]}.")
    worker = names["LAUNCHPLANE_WORKER_CONTAINER"]
    paired = on_bed(control, shlex.join(["docker", "exec", worker, "printenv", "LAUNCHPLANE_DEFAULT_HOST"]))
    docker_address = prepare_paired_host(control, scratch, env["LAUNCHPLANE_SCRATCH_ADDRESS"], paired)
    if urlsplit(docker_address).hostname != env["LAUNCHPLANE_SCRATCH_ADDRESS"]:
        raise RuntimeError("The existing paired attachment does not point to the assigned scratch host.")
    storage = on_bed(control, shlex.join(["docker", "exec", worker, "printenv", "LAUNCHPLANE_STORAGE_DATASET"]))
    if not storage:
        raise RuntimeError("Set LAUNCHPLANE_STORAGE_DATASET to the scratch bed's delegated filesystem before running the suite.")
    prepare_storage(scratch)
    if not public_fixtures:
        prepare_odoo_images(control, scratch, paired)
    url = control_url(env["LAUNCHPLANE_URL"])
    visitor = env.get("LAUNCHPLANE_VISITOR_URL") or urlunsplit(("http", f"{env['LAUNCHPLANE_SCRATCH_ADDRESS']}:80", "", "", ""))
    return (
        {key: env[key] for key in FIXTURE_SETTINGS if key in env}
        | names
        | PROBES
        | {
            "LAUNCHPLANE_URL": url,
            "LAUNCHPLANE_ODOO_URL": url,
            "LAUNCHPLANE_CONTROL_SHELL": shlex.join(control),
            "LAUNCHPLANE_SCRATCH_SHELL": shlex.join(scratch),
            "LAUNCHPLANE_SCRATCH_ADDRESS": env["LAUNCHPLANE_SCRATCH_ADDRESS"],
            "LAUNCHPLANE_ODOO_DEPLOY": DEPLOY,
            "LAUNCHPLANE_VISITOR_URL": visitor,
            "LAUNCHPLANE_STORAGE_DATASET": storage,
            "LAUNCHPLANE_TEST_DOCKER_PORT": str(urlsplit(docker_address).port),
            "LAUNCHPLANE_TEST_WEBSITE": env.get("LAUNCHPLANE_TEST_WEBSITE") or "people-watch-site",
            "LAUNCHPLANE_ATTACHED_HOST": env.get("LAUNCHPLANE_ATTACHED_HOST", paired),
            "LAUNCHPLANE_ATTACHED_SCRATCH_SHELL": env.get("LAUNCHPLANE_ATTACHED_SCRATCH_SHELL", shlex.join(scratch)),
            "LAUNCHPLANE_ATTACHED_SCRATCH_ADDRESS": env.get(
                "LAUNCHPLANE_ATTACHED_SCRATCH_ADDRESS", env["LAUNCHPLANE_SCRATCH_ADDRESS"]
            ),
            "LAUNCHPLANE_HOST_REBOOT_PROOF": env.get("LAUNCHPLANE_HOST_REBOOT_PROOF", "0"),
            "LAUNCHPLANE_DOCKER_RESTART_PROOF": env.get("LAUNCHPLANE_DOCKER_RESTART_PROOF", "1"),
        }
    )


def prepare_backup_pair(pair: BackupPair, env: dict[str, str], *, public_fixtures: bool) -> dict[str, str]:
    pair.acquire()
    image = next(line.split()[1] for line in (ROOT / "deploy/odoo/Dockerfile").read_text().splitlines() if line.startswith("FROM "))
    deployed: dict[int, dict[str, str]] = {}
    for bed in pair.beds:
        settings = deployed_settings([bed.control], [bed.scratch], env | bed.environment(), public_fixtures=public_fixtures)
        if settings["LAUNCHPLANE_STORAGE_DATASET"] != bed.root:
            raise RuntimeError(f"Bed {bed.number} is not using its allocated scratch root.")
        deployed[bed.number] = settings
        on_bed(
            [bed.scratch], f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1 || docker pull --quiet {shlex.quote(image)}"
        )
    pair.certificates()
    for bed, other in (pair.beds, pair.beds[::-1]):
        pair.verify_listener(bed)
        pair.configure(bed, other, deployed[bed.number]["LAUNCHPLANE_WORKER_CONTAINER"])
        deployed[bed.number].update(deploy(env | bed.environment()))
        verify_worker(bed, other, deployed[bed.number])
    return deployed[pair.primary.number] | {
        "LAUNCHPLANE_REPLICA_ADDRESS": pair.peer.address,
        "LAUNCHPLANE_REPLICA_STORAGE_DATASET": pair.peer.root,
        "LAUNCHPLANE_REPLICA_SCRATCH_SHELL": pair.peer.scratch,
        "LAUNCHPLANE_BACKUP_ODOO_IMAGE": image,
        "LAUNCHPLANE_BACKUP_FIXTURE_DIR": str(pair.directory),
        "LAUNCHPLANE_BACKUP_PEER": shlex.join(
            [pair.peer.url, pair.peer.control, pair.peer.scratch, pair.peer.address, pair.peer.label]
        ),
        "LAUNCHPLANE_BACKUP_PRIMARY_CA": str(pair.directory / f"{pair.primary.number}.pem"),
        "LAUNCHPLANE_BACKUP_PEER_CA": str(pair.directory / f"{pair.peer.number}.pem"),
    }


def verify_worker(bed: Bed, other: Bed, settings: dict[str, str]) -> None:
    worker, web = settings["LAUNCHPLANE_WORKER_CONTAINER"], settings["LAUNCHPLANE_CONTROL_CONTAINER"]
    code = f"""
import os
from pathlib import Path
from launchplane.container_host import ContainerHost
address = os.environ['LAUNCHPLANE_BACKUP_SOURCE']
root = os.environ['LAUNCHPLANE_BACKUP_SOURCE_DATASET']
assert address == {other.endpoint!r} and root == {other.root!r}
host = ContainerHost.connect(address, Path(os.environ['LAUNCHPLANE_BACKUP_SOURCE_CREDENTIALS']), storage_root=root)
assert host.client.ping()
assert root in host.lane_storage().inventory()
host.client.close()
"""
    on_bed([bed.control], shlex.join(["docker", "exec", worker, "python3", "-c", code]))
    on_bed(
        [bed.control], shlex.join(["docker", "exec", web, "sh", "-ec", "test ! -r /run/launchplane/executor-tls/production/key.pem"])
    )
    sys.stderr.write(f"Bed {bed.number}: worker verified {other.root} via {other.endpoint}\n")


def prepare_people_site(environment: dict[str, str]) -> None:
    os.environ.update(environment)
    from tests.bed import move_lane, register_bed_website
    from tests.website_builds import WEBSITE_A, prepare_websites

    product = environment["LAUNCHPLANE_TEST_WEBSITE"]
    register_bed_website(product)
    prepare_websites()
    status, _ = move_lane(product, "website", WEBSITE_A)
    if status != 200:
        raise RuntimeError(f"The bed test website {product} did not start. Read its request in Odoo.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy and prepare an assigned bed for Launchplane tests.")
    parser.add_argument("--backup-peer", help="Second row from the allocated bed file.")
    parser.add_argument(
        "--discard-beds", action="store_true", help="Both beds will be retired; do not reactivate their previous configuration."
    )
    parser.add_argument("--revoke", action="store_true", help="Revoke the bearer named in the exported test settings.")
    parser.add_argument("--public-fixtures", action="store_true", help="Skip prewarming the private TK test images.")
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="Run this command with the test settings and revoke its bearer on exit."
    )
    args = parser.parse_args()
    env = os.environ.copy()
    control = shlex.split(env.get("LAUNCHPLANE_CONTROL_SHELL", "lp-control"))
    scratch = shlex.split(env.get("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch"))
    pair: BackupPair | None = None
    peer_row = env.get("LAUNCHPLANE_BACKUP_PEER") if args.revoke else args.backup_peer
    if args.discard_beds and (not peer_row or not args.command or args.revoke):
        parser.error("--discard-beds requires a paired command run.")
    if peer_row:
        primary, peer = Bed.from_env(env), Bed(*shlex.split(peer_row))
        verify_pair(primary, peer)
        directory = Path(env["LAUNCHPLANE_BACKUP_FIXTURE_DIR"]) if args.revoke else Path(mkdtemp(prefix="launchplane-backup-"))
        pair = BackupPair(primary, peer, directory, args.discard_beds)
    elif not args.revoke:
        if any(
            "lp-tb" in value or "lp-control-tb" in value or "lp-scratch-tb" in value
            for value in (env.get("LAUNCHPLANE_URL", ""), env.get("LAUNCHPLANE_SCRATCH_ADDRESS", ""), *control, *scratch)
        ):
            bed = Bed.from_env(env)
            bed.verify(control_zfs=False)
            env.update(bed.environment())
        env = {key: value for key, value in env.items() if not key.startswith(("LAUNCHPLANE_REPLICA_", "LAUNCHPLANE_BACKUP_"))}
        sys.stderr.write(MISSING_PAIR + "\n")

    def restore(bed: Bed) -> dict[str, str]:
        return deploy(env | bed.environment())

    if args.revoke:
        try:
            revoke_bearer(
                control,
                env.get("LAUNCHPLANE_ODOO_DEPLOY", DEPLOY),
                env["LAUNCHPLANE_CONTROL_CONTAINER"],
                env["LAUNCHPLANE_TEST_KEY_NAME"],
            )
        finally:
            if path := env.get("LAUNCHPLANE_TEST_BEARER_FILE"):
                Path(path).unlink(missing_ok=True)
            if pair:
                pair.clean(restore)
        return 0

    keep = False
    try:
        settings = (
            prepare_backup_pair(pair, env, public_fixtures=args.public_fixtures)
            if pair
            else deployed_settings(control, scratch, env, public_fixtures=args.public_fixtures)
        )
        status = run_tests(control, env, settings, args.command)
        keep = not args.command and status == 0
        return status
    finally:
        if pair and not keep:
            pair.clean(restore, partial=True)


def run_tests(control: list[str], env: dict[str, str], settings: dict[str, str], command: list[str]) -> int:
    web = settings["LAUNCHPLANE_CONTROL_CONTAINER"]
    name = f"launchplane-watch-bed-{uuid4()}"
    settings["LAUNCHPLANE_TEST_KEY_NAME"] = name
    settings["LAUNCHPLANE_TEST_BEARER"] = issue_bearer(control, DEPLOY, web, name, hours=4)
    keep_bearer = False
    bearer_file: Path | None = None
    try:
        if "LAUNCHPLANE_BACKUP_FIXTURE_DIR" not in settings:
            prepare_people_site(settings)
        if command[:1] == ["--"]:
            command = command[1:]
        if command:
            return subprocess.run(command, env=env | settings, check=False).returncode  # noqa: S603
        token = settings.pop("LAUNCHPLANE_TEST_BEARER")
        with NamedTemporaryFile(mode="w", prefix="launchplane-bed-", delete=False) as stream:
            bearer_file = Path(stream.name)
            stream.write(token + "\n")
        settings["LAUNCHPLANE_TEST_BEARER_FILE"] = str(bearer_file)
        for key, value in settings.items():
            print(f"export {key}={shlex.quote(value)}")  # noqa: T201
        print('export LAUNCHPLANE_TEST_BEARER="$(cat -- "$LAUNCHPLANE_TEST_BEARER_FILE")"')  # noqa: T201
        keep_bearer = True
        return 0
    finally:
        if not keep_bearer:
            if bearer_file is not None:
                bearer_file.unlink(missing_ok=True)
            revoke_bearer(control, DEPLOY, web, name)


if __name__ == "__main__":
    sys.exit(main())
