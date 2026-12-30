import argparse
import base64
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from launchplane.proxy import PRODUCT_HTTPS_PORT, PROXY_NAME
from launchplane.storage import DATA
from tests.backup_fixture import (
    BED_ALLOCATION,
    BED_BEARER_FILE,
    BED_CONTROL_IP,
    BED_SCRATCH_IP,
    DEPLOY,
    MANAGED_BED,
    Bed,
    on_bed,
    people_site,
    require_clean_bed,
)
from tests.bed_dns import BED_DNS_SERVER
from tests.nightly_results import shard_report_args
from tests.odoo_probe.bed_proxmox import BED_ORIGIN, BED_REPORT
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.watch import issue_bearer, revoke_bearer

ROOT = Path(__file__).resolve().parents[1]
PROBES = {"LAUNCHPLANE_EXECUTOR_PROOF": "1", "LAUNCHPLANE_FIRST_START_PROBE": "1", "LAUNCHPLANE_PEOPLE_PROOF": "1"}
FIXTURE_SETTINGS = (
    BED_ALLOCATION,
    BED_CONTROL_IP,
    BED_SCRATCH_IP,
    BED_DNS_SERVER,
    "LAUNCHPLANE_FIRST_START_DESCRIPTION",
    "LAUNCHPLANE_RECORDED_GIT_HOST_PORT",
    "LAUNCHPLANE_SCRATCH_PORT",
    "LAUNCHPLANE_UPGRADE_IMAGE",
    "LAUNCHPLANE_COLD_FETCH_PROOF",
    "LAUNCHPLANE_COLD_WORKER",
    "LAUNCHPLANE_TEST_ENGINE",
    "LAUNCHPLANE_SIZE_WATCH",
    "LAUNCHPLANE_FRESH_ATTACH_PROOF",
    "LAUNCHPLANE_SCRATCH_REBOOT_SHELL",
)


def control_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.netloc or url.username:
        raise ValueError("Set LAUNCHPLANE_URL to the assigned control bed URL.")
    authority = url.netloc.removesuffix(":8700") + ":8701" if url.port == 8700 else url.netloc
    return urlunsplit((url.scheme, authority, "", "", ""))


def registry_auth(registry: str) -> str:
    local = Path(os.environ.get("LAUNCHPLANE_BED_REGISTRY_ENV") or ROOT / "deploy/odoo/private/registry.env")
    source = local.read_text() if local.is_file() else ""
    values = dict(item.split("=", 1) for item in shlex.split(source, comments=True) if "=" in item)
    if (
        values.get("LAUNCHPLANE_REGISTRY") != registry
        or not {"LAUNCHPLANE_REGISTRY_USER", "LAUNCHPLANE_REGISTRY_PASSWORD"} <= values.keys()
    ):
        raise RuntimeError(f"The pinned Odoo fixtures are absent. Supply the existing read-only {registry} credential file.")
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


def write_bed_file(control: list[str], path: str, value: str) -> None:
    command = """import sys
from pathlib import Path

from host_access import atomic

atomic(Path(sys.argv[1]), sys.stdin.buffer.read())
"""
    on_bed(control, f"cd {DEPLOY} && {shlex.join(['python3', '-c', command, path])}", given=value)


def show_overlap(control: list[str], slug: str, verify: str) -> None:
    unit = "launchplane-host-renewal.service"
    root = f"{DEPLOY}/tls/hosts/{slug}"
    look = (
        f"stat -c 'folder %a' {root}/generations; cat {root}/renewal.json 2>&1; echo; "
        f"docker exec launchplane-odoo-odoo-1 sh -c 'id -u; cat /run/launchplane/tls/hosts/{slug}/current/cert.pem' 2>&1 | head -3; "
        f"({verify}) 2>&1; echo verify=$?"
    )
    said = on_bed(
        control,
        f"systemctl stop launchplane-host-renewal.timer; mkdir -p /run/systemd/system/{unit}.d; "
        f"printf '[Service]\\nExecStartPost=/bin/sleep 20\\n' > /run/systemd/system/{unit}.d/hold.conf; systemctl daemon-reload; "
        f"systemctl start --no-block {unit}; until [ $(systemctl show -P SubState {unit}) = start-post ]; do sleep 0.2; done; "
        f"echo A-running-renewal-has-read-its-servers; cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py attach {slug}; "
        f"systemctl start {unit}; echo B-joined; {look}; "
        f"rm -r /run/systemd/system/{unit}.d; systemctl daemon-reload; systemctl start {unit}; echo C-next-renewal; {look}; "
        f"journalctl -u {unit} -n 12 -o short-iso --no-pager",
    )
    raise RuntimeError("OVERLAP\n" + said)


def prepare_paired_host(control: list[str], scratch: list[str], address: str, name: str, scratch_ip: str = "") -> str:
    slug = shlex.quote(name)
    verify = f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py verify {slug}"
    root = f"{DEPLOY}/tls/hosts/{slug}"
    ready = on_bed(control, f"if test -e {root}/approved; then echo approved; fi")
    if ready != "approved":
        if len(control) != 1 or len(scratch) != 1:
            raise ValueError("Use the assigned single-command test-bed helpers to prepare an attachment.")
        command = [ROOT / "scripts/prepare-bed-host", control[0], scratch[0], name, address, "30"]
        if scratch_ip:
            command.extend(["30", scratch_ip])
        subprocess.run(command, stdout=sys.stderr, check=True)  # noqa: S603
        if name == "testing-server":
            show_overlap(control, slug, verify)
        on_bed(control, f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py attach {slug}")
        on_bed(control, "systemctl start launchplane-host-renewal.service")
    on_bed(control, verify)
    docker_address = on_bed(control, f"cat {root}/address")
    if urlsplit(docker_address).hostname != address:
        raise RuntimeError("The existing paired attachment does not point to the assigned scratch host.")
    if ready == "approved":
        subprocess.run([ROOT / "scripts/prepare-bed-storage", *scratch], stdout=sys.stderr, check=True)  # noqa: S603
    if on_bed(control, f"cat {root}/storage") != str(DATA):
        write_bed_file(control, f"{root}/storage", str(DATA))
    return docker_address


def map_scratch_in_control(control: list[str], bed: Bed) -> None:
    host = f"{bed.address}={bed.scratch_ip}"
    services = {service: {"extra_hosts": [host]} for service in ("odoo", "reader", "worker")}
    source = json.dumps({"services": services})
    on_bed(control, f"umask 022; mkdir -p {DEPLOY}; cat > {DEPLOY}/compose.override.yaml", given=source)


def deploy(env: dict[str, str]) -> dict[str, str]:
    deployed = subprocess.check_output([ROOT / "scripts/deploy-control"], env=env | PROBES, stderr=sys.stderr, text=True)  # noqa: S603
    sys.stderr.write(deployed)
    names = dict(
        line.split("=", 1)
        for line in deployed.splitlines()
        if line.startswith(("LAUNCHPLANE_CONTROL_CONTAINER=", "LAUNCHPLANE_WORKER_CONTAINER="))
    )
    return names


def record_bed_proxmox(control: list[str], scratch: list[str], env: dict[str, str], address: str) -> None:
    if not env.get(BED_ALLOCATION):
        return
    hostname = on_bed(scratch, "docker info --format '{{.Name}}'")
    source = on_bed(scratch, f"findmnt -n -o SOURCE --target {shlex.quote(str(DATA))}")
    disk = source.partition("[")[0].rsplit("/", 1)[-1]
    guest = {
        "origin": BED_ORIGIN,
        "node": "bed",
        "storage": "pbs",
        "vmid": Bed.from_env(env).number + 1,
        "hostname": hostname,
    }
    report = json.dumps({"address": address, "guest": guest, "config": {"hostname": hostname, "rootfs": f"bed:{disk}"}})
    write_bed_file(control, f"holds/{BED_REPORT}", report)


def replace_legacy_bed_proxy(scratch: list[str]) -> None:
    names = on_bed(scratch, f'docker ps --all --filter name=^/{PROXY_NAME}$ --format "{{{{.Names}}}}"')
    if names != PROXY_NAME:
        return
    ports = on_bed(scratch, "docker inspect --format '{{json .HostConfig.PortBindings}}' " + PROXY_NAME)
    if "80/tcp" in (json.loads(ports) or {}):
        on_bed(scratch, f"docker rm --force {PROXY_NAME}")


def deployed_settings(
    control: list[str], scratch: list[str], env: dict[str, str], *, bed: Bed | None = None, public_fixtures: bool = False
) -> dict[str, str]:
    if not env.get("LAUNCHPLANE_URL") or not env.get("LAUNCHPLANE_SCRATCH_ADDRESS"):
        raise ValueError("Set the assigned control URL and scratch address before setting up the bed tests.")
    peer = shlex.split(env.get("LAUNCHPLANE_ATTACHED_SCRATCH_SHELL", ""))
    scratches = [scratch, peer] if peer and peer != scratch else [scratch]
    website = people_site()
    require_clean_bed(control, scratches, website)
    if bed is not None:
        bed.recover_pending_upgrade()
        if bed.scratch_ip:
            map_scratch_in_control(control, bed)

    names = deploy(env)
    for role in ("LAUNCHPLANE_CONTROL_CONTAINER", "LAUNCHPLANE_WORKER_CONTAINER"):
        command = shlex.join(["docker", "exec", names[role], "printenv", "LAUNCHPLANE_FIRST_START_PROBE"])
        if on_bed(control, command) != "1":
            raise RuntimeError(f"The test probe was not enabled in {names[role]}.")
    worker = names["LAUNCHPLANE_WORKER_CONTAINER"]
    paired = on_bed(control, shlex.join(["docker", "exec", worker, "printenv", "LAUNCHPLANE_DEFAULT_HOST"]))
    docker_address = prepare_paired_host(
        control,
        scratch,
        env["LAUNCHPLANE_SCRATCH_ADDRESS"],
        paired,
        bed.scratch_ip if bed else "",
    )
    for host in scratches:
        replace_legacy_bed_proxy(host)
    record_bed_proxmox(control, scratch, env, docker_address)
    storage = on_bed(control, shlex.join(["docker", "exec", worker, "printenv", "LAUNCHPLANE_STORAGE_DATASET"]))
    if not storage:
        raise RuntimeError("Set LAUNCHPLANE_STORAGE_DATASET to the scratch bed's delegated filesystem before running the suite.")
    if not public_fixtures:
        prepare_odoo_images(control, scratch, paired)
    url = control_url(env["LAUNCHPLANE_URL"])
    authority = f"{env['LAUNCHPLANE_SCRATCH_ADDRESS']}:{env.get('LAUNCHPLANE_SCRATCH_PORT', str(PRODUCT_HTTPS_PORT))}"
    visitor = env.get("LAUNCHPLANE_VISITOR_URL") or urlunsplit(("https", authority, "", "", ""))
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
            "LAUNCHPLANE_TEST_WEBSITE": website,
            "LAUNCHPLANE_ATTACHED_HOST": env.get("LAUNCHPLANE_ATTACHED_HOST", paired),
            "LAUNCHPLANE_ATTACHED_SCRATCH_SHELL": env.get("LAUNCHPLANE_ATTACHED_SCRATCH_SHELL", shlex.join(scratch)),
            "LAUNCHPLANE_ATTACHED_SCRATCH_ADDRESS": env.get(
                "LAUNCHPLANE_ATTACHED_SCRATCH_ADDRESS", env["LAUNCHPLANE_SCRATCH_ADDRESS"]
            ),
            "LAUNCHPLANE_HOST_REBOOT_PROOF": env.get("LAUNCHPLANE_HOST_REBOOT_PROOF", "0"),
            "LAUNCHPLANE_DOCKER_RESTART_PROOF": env.get("LAUNCHPLANE_DOCKER_RESTART_PROOF", "1"),
        }
    )


def prepare_people_site(environment: dict[str, str]) -> None:
    os.environ.update(environment)
    from tests.bed import move_lane, register_bed_website
    from tests.website_builds import WEBSITE_A, prepare_websites

    product = environment["LAUNCHPLANE_TEST_WEBSITE"]
    register_bed_website(product)
    prepare_websites()
    status, answer = move_lane(product, "website", WEBSITE_A)
    if status != 200:
        raise RuntimeError(f"The bed test website {product} did not start: {answer.get('error') or answer.get('outcome')}.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy and prepare an assigned bed for Launchplane tests.")
    parser.add_argument("--revoke", action="store_true", help="Revoke the bearer named in the exported test settings.")
    parser.add_argument("--public-fixtures", action="store_true", help="Skip prewarming TK images for tests that do not need them.")
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="Run this command with the test settings and revoke its bearer on exit."
    )
    args = parser.parse_args()
    env = os.environ.copy()
    nightly_reports = env.pop("LAUNCHPLANE_NIGHTLY_REPORTS", None) == "1"
    command = shard_report_args(args.command, enabled=nightly_reports and not args.revoke)
    control = shlex.split(env.get("LAUNCHPLANE_CONTROL_SHELL", "lp-control"))
    scratch = shlex.split(env.get("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch"))
    allocated = any(
        "lp-tb" in value or "lp-control-tb" in value or "lp-scratch-tb" in value
        for value in (env.get("LAUNCHPLANE_URL", ""), env.get("LAUNCHPLANE_SCRATCH_ADDRESS", ""), *control, *scratch)
    )

    if args.revoke:
        try:
            if allocated:
                Bed.from_env(env).verify()
            revoke_bearer(
                control,
                env.get("LAUNCHPLANE_ODOO_DEPLOY", DEPLOY),
                env["LAUNCHPLANE_CONTROL_CONTAINER"],
                env["LAUNCHPLANE_TEST_KEY_NAME"],
            )
        finally:
            if path := env.get(BED_BEARER_FILE):
                Path(path).unlink(missing_ok=True)
        return 0

    bed = Bed.from_env(env) if allocated else None
    addresses = bed.verify() if bed is not None else {}
    if bed is not None:
        env.update(bed.environment())
    settings = deployed_settings(control, scratch, env, bed=bed, public_fixtures=args.public_fixtures)
    if not addresses:
        return run_tests(control, env, settings, command)

    from tests.bed import resolve_bed_clients

    with resolve_bed_clients(addresses):
        return run_tests(control, env, settings, command)


def run_tests(control: list[str], env: dict[str, str], settings: dict[str, str], command: list[str]) -> int:
    env.pop(BED_BEARER_FILE, None)
    os.environ.pop(BED_BEARER_FILE, None)
    web = settings["LAUNCHPLANE_CONTROL_CONTAINER"]
    name = f"launchplane-watch-bed-{uuid4()}"
    settings["LAUNCHPLANE_TEST_KEY_NAME"] = name
    settings["LAUNCHPLANE_TEST_BEARER"] = issue_bearer(control, DEPLOY, web, name, hours=4)
    keep_bearer = False
    bearer_file: Path | None = None
    try:
        prepare_people_site(settings)
        if command[:1] == ["--"]:
            command = command[1:]
        if command:
            result = subprocess.run(command, env=env | settings | {MANAGED_BED: "1"}, check=False)  # noqa: S603
            if result.returncode == 0:
                from tests.bed import read_running

                read_running(complete=True)
            return result.returncode
        token = settings.pop("LAUNCHPLANE_TEST_BEARER")
        with NamedTemporaryFile(mode="w", prefix="launchplane-bed-", delete=False) as stream:
            bearer_file = Path(stream.name)
            stream.write(token + "\n")
        settings[BED_BEARER_FILE] = str(bearer_file)
        for key, value in settings.items():
            print(f"export {key}={shlex.quote(value)}")  # noqa: T201
        print(f'export LAUNCHPLANE_TEST_BEARER="$(cat -- "${BED_BEARER_FILE}")"')  # noqa: T201
        keep_bearer = True
        return 0
    finally:
        if not keep_bearer:
            if bearer_file is not None:
                bearer_file.unlink(missing_ok=True)
            revoke_bearer(control, DEPLOY, web, name)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, AssertionError) as error:
        sys.exit(str(error))
