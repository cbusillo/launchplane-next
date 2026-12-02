import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from launchplane.control_release import HEALTH_PATH, ROUTE_FILE, backup_name, build_name, private_web_url, read_route, web_name

HERE = Path(__file__).resolve().parent.parent
STATE = HERE / "self-state"
OFFLINE_BACKUPS = HERE / "offline-backups"
BACKUPS = STATE / "backups"
RESULTS = STATE / "results"
ROUTES = STATE / "gate" / "routes"
PROXY = "lp-control-proxy"
NETWORK = "launchplane-odoo_default"
PROXY_IMAGE = "traefik@sha256:9c437ac4f09ce6f4980a8544902d3475fdf70a1a7c578729581d2535dfa7d635"
ROLE = "launchplane.control.role"
log = logging.getLogger(__name__)


class HostError(Exception):
    pass


class Refused(Exception):
    pass


def run(*args: str, image: str = "", slot: str = "", timeout: int = 120, given: str | None = None) -> str:
    env = os.environ | ({"LAUNCHPLANE_ODOO_IMAGE": image} if image else {})
    if slot:
        env["LAUNCHPLANE_CONTROL_SLOT"] = slot
    result = subprocess.run(  # noqa: S603
        args,
        cwd=HERE,
        env=env,
        stdin=subprocess.DEVNULL if given is None else None,
        input=given,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        action = args[3] if args[1:2] == ("--host",) else args[1]
        raise HostError(f"{Path(args[0]).name} {action} exited {result.returncode}.")
    return result.stdout.strip()


def docker(*args: str, image: str = "", slot: str = "") -> str:
    if args[:1] == ("compose",):
        files = [HERE / name for name in ("compose.yaml", "compose.override.yaml", "compose.bed-tests.yaml", "self/compose.yaml")]
        config = [value for path in files if path.is_file() for value in ("-f", str(path))]
        args = ("compose", *config, *args[1:])
    return run("docker", "--host", "unix:///var/run/docker.sock", *args, image=image, slot=slot)


def containers(role: str, *, running: bool = False) -> list[str]:
    selection = ["ps"] if running else ["ps", "-a"]
    return docker(*selection, "--filter", f"label={ROLE}={role}", "--format", "{{.Names}}").splitlines()


def approved(build: str) -> None:
    tag = f"launchplane-approved:{build_name(build)}"
    found = docker("image", "ls", "--no-trunc", "--filter", f"reference={tag}", "--format", "{{.ID}}")
    if not found:
        raise Refused("This immutable build is absent from the control host's published Launchplane images.")
    if found != build:
        raise Refused("The published Launchplane image does not match the exact requested build.")


@cache
def worker_restart_policy(build: str) -> str:
    window = docker("image", "inspect", "-f", '{{index .Config.Labels "launchplane.executor.crash-window"}}', build)
    return "on-failure" if window == "enabled" else "on-failure:10"


def worker_shut_down_before_boot(slot: str, finished: str) -> bool:
    property_value = run(
        "busctl",
        "get-property",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "UserspaceTimestamp",
    )
    boot = int(property_value.removeprefix("t ")) / 1_000_000
    if datetime.fromisoformat(finished).timestamp() >= boot:
        return False
    check = """
from odoo.tools import config
config.parse_config(["-c", "/etc/odoo.conf"], setup_logging=False)
from odoo.addons.launchplane.executor import crash_file, read_window
path = crash_file()
window = read_window(path)
print("clean" if path.is_file() and not (window.running or window.stopped) else "stopped")
"""
    return docker("exec", "-w", "/odoo", web_name(slot), "/venv/bin/python", "-c", check) == "clean"


def worker_should_stay_stopped(slot: str, exit_code: str, retries: str, limit: str, finished: str) -> bool:
    if 0 < int(limit) <= int(retries):
        return True
    return exit_code == "0" and not worker_shut_down_before_boot(slot, finished)


def ensure_slot(role: str, slot: str, build: str) -> str:
    name = web_name(slot) if role == "web" else f"lp-worker-{UUID(slot).hex}"
    policy = worker_restart_policy(build) if role == "worker" else "unless-stopped"
    if name in containers(role):
        details = docker(
            "inspect",
            "-f",
            "{{.Image}}|{{.State.Status}}|{{.State.ExitCode}}|{{.RestartCount}}|"
            "{{.HostConfig.RestartPolicy.Name}}|{{.HostConfig.RestartPolicy.MaximumRetryCount}}|{{.State.FinishedAt}}",
            name,
        )
        actual, state, exit_code, retries, restart, limit, finished = details.split("|")
        if (
            role == "worker"
            and state == "exited"
            and restart == "on-failure"
            and worker_should_stay_stopped(slot, exit_code, retries, limit, finished)
        ):
            raise HostError(f"{name} stopped. Read the request queue and its worker log before starting it.")
        if actual != build:
            raise HostError(f"The {name} container does not match the checked image.")
        configured = f"{restart}:{limit}" if restart == "on-failure" and int(limit) else restart
        if configured != policy:
            docker("update", "--restart", policy, name)
        if state not in ("running", "restarting"):
            docker("start", name)
        return name
    service = "odoo" if role == "web" else "worker"
    docker(
        "compose",
        "run",
        "--pull",
        "never",
        "--no-deps",
        "-d",
        "--name",
        name,
        "--label",
        f"{ROLE}={role}",
        "-e",
        f"LAUNCHPLANE_CONTROL_BUILD={build}",
        "-e",
        f"LAUNCHPLANE_CONTROL_SLOT={slot}",
        service,
        image=build,
    )
    docker("update", "--restart", policy, name)
    return name


def private_health(name: str, build: str) -> None:
    until = time.monotonic() + 45
    while time.monotonic() < until:
        try:
            body = docker("exec", name, "curl", "-fsS", "--max-time", "3", private_web_url("127.0.0.1") + HEALTH_PATH)
            if json.loads(body).get("build") == build:
                return
        except (HostError, ValueError) as error:
            log.debug("Waiting for private control health: %s", error)
        time.sleep(0.5)
    docker("inspect", "-f", "{{.State.Status}}", name)
    raise Refused("The candidate Odoo did not serve its expected control build.")


def loaded_build(web: str) -> str | None:
    try:
        reply = docker("exec", web, "curl", "-fsS", "--max-time", "3", private_web_url(PROXY) + HEALTH_PATH)
        return json.loads(reply).get("build")
    except (HostError, ValueError) as error:
        log.debug("Control proxy has not answered: %s", error)
        return None


def active_web() -> str:
    return read_route(ROUTES / ROUTE_FILE).web


def stop_old_worker(name: str) -> None:
    docker("update", "--restart", "no", name)
    docker("stop", "-t", "3", name)


def workers_to_stop(target: str) -> list[str]:
    others = [name for name in containers("worker") if name != target]
    if not others:
        return []
    states = docker("inspect", "-f", "{{.Name}}|{{.State.Status}}|{{.HostConfig.RestartPolicy.Name}}", *others)
    stopping: list[str] = []
    for line in states.splitlines():
        name, status, restart = line.split("|")
        if status != "exited" or restart != "no":
            stopping.append(name.removeprefix("/"))
    return stopping


def align_worker() -> None:
    web = active_web()
    if web not in containers("web"):
        raise HostError("The committed web container is missing from the deployment.")
    build = docker("inspect", "-f", "{{.Image}}", web)
    slot = str(UUID(web.removeprefix("lp-web-")))
    ensure_slot("web", slot, build)
    if loaded_build(web) != build:
        return
    ensure_reader(build, slot)
    target = f"lp-worker-{UUID(slot).hex}"
    previous = workers_to_stop(target)
    if previous or target not in containers("worker", running=True):
        docker(
            "exec",
            web,
            "/venv/bin/python",
            "-c",
            "from launchplane.control_gate import gate; from launchplane.control_release import ADDRESS, web_name; "
            "from launchplane.gate import Answer; from launchplane.instance import Verdict; import sys; "
            "slot=sys.argv[1]; sys.exit(0 if gate().verdict(ADDRESS,slot)==Answer(Verdict.COMMITTED,web_name(slot)) else 1)",
            slot,
        )
    for old in previous:
        stop_old_worker(old)
    ensure_slot("worker", slot, build)
    old_webs = {old.replace("lp-worker-", "lp-web-", 1) for old in containers("worker") if old != target}
    for old in set(containers("web", running=True)) - {web}:
        if old in old_webs or retired_in_odoo(old):
            docker("stop", "-t", "3", old)


def ensure_reader(build: str, slot: str) -> None:
    reader = docker("compose", "ps", "-q", "reader")
    if reader:
        seen = docker("inspect", "-f", "{{.Image}} {{.State.Health.Status}} {{json .Config.Env}}", reader)
        selected, health, settings = seen.split(" ", 2)
        if selected == build and health == "healthy" and f"LAUNCHPLANE_CONTROL_SLOT={slot}" in json.loads(settings):
            return
    docker("compose", "up", "--no-build", "--pull", "never", "--no-deps", "-d", "--wait", "reader", image=build, slot=slot)


def retired_in_odoo(name: str) -> bool:
    try:
        status = docker(
            "exec",
            name,
            "curl",
            "-s",
            "--max-time",
            "3",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            private_web_url("127.0.0.1") + HEALTH_PATH,
        )
    except HostError:
        return False
    return status == "410"


def write_result(path: Path, result: dict[str, Any]) -> None:
    temp = path.with_suffix(".tmp")
    with temp.open("w") as stream:
        json.dump(result, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify(archive: Path, generation: str, build: str) -> dict[str, Any]:
    approved(build)
    sealed = STATE / "sealed" / archive.name
    actor = BACKUPS.stat()
    if not sealed.exists():
        partial = sealed.with_suffix(".partial")
        with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source, partial.open("wb") as dest:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise Refused("The control backup is not a regular file.")
            # noinspection PyTypeChecker
            shutil.copyfileobj(source, dest)
            os.fchown(dest.fileno(), 0, actor.st_gid)
            os.fchmod(dest.fileno(), 0o440)
            dest.flush()
            os.fsync(dest.fileno())
        partial.replace(sealed)
        fd = os.open(sealed.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    if not archive.samefile(sealed):
        link = BACKUPS / f".{uuid4()}.link"
        os.link(sealed, link)
        link.replace(archive)
    for abandoned in BACKUPS.glob(f".{archive.stem}.*.partial"):
        abandoned.unlink(missing_ok=True)
    with sealed.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    previous = active_web()
    source_build = docker("inspect", "-f", "{{.Image}}", previous)
    result = run(
        str(HERE / "self" / "verify-copy"),
        generation,
        build,
        archive.name,
        str(sealed.parent),
        f"{actor.st_uid}:{actor.st_gid}",
        source_build,
        timeout=180,
    )
    checked = json.loads(result)
    if reason := checked.get("refused"):
        raise Refused(reason)
    if (
        not all(isinstance(checked.get(name), int) for name in ("request", "requests", "attachments", "worker_attempt"))
        or checked["request"] <= 0
    ):
        raise Refused("The candidate supplied no verified Odoo restore result.")
    return dict(checked, archive_sha256=checksum, build=build, source_build=source_build, source_web=previous)


def prepare(archive: Path, generation: str, build: str) -> None:
    receipt = RESULTS / f"{archive.stem}.json"
    if receipt.exists():
        return
    try:
        checked = verify(archive, generation, build)
        if working_release() != (generation, build):
            raise Refused("Odoo no longer has a working request for this control candidate.")
        name = ensure_slot("web", generation, build)
        private_health(name, build)
    except Refused as error:
        name = web_name(generation)
        if name != active_web() and name in containers("web", running=True):
            docker("stop", "-t", "3", name)
        write_result(receipt, {"build": build, "refused": str(error)})
    else:
        write_result(receipt, checked)


def working_release() -> tuple[str, str] | None:
    program = """
import json
from launchplane.control_release import LANE, PRODUCT
requests = env["launchplane.request"]
row = requests.search([("product","=",PRODUCT),("lane","=",LANE),("stands","=","working"),("cancel_asked_at","=",False)], limit=1)
print(json.dumps([row.generation, row.build] if row else None))
"""
    result = run(
        "docker",
        "--host",
        "unix:///var/run/docker.sock",
        "exec",
        "-i",
        active_web(),
        "sh",
        "-ec",
        "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error",
        given=program,
    )
    answer = json.loads(result)
    if not answer:
        return None
    generation, build = answer
    return str(UUID(generation)), str(build)


def reconcile() -> None:
    if any((OFFLINE_BACKUPS / name).exists() for name in ("pending", "activating")):
        return
    ensure_proxy()
    align_worker()
    pending = {
        p.stem: p
        for p in BACKUPS.glob("*.zip")
        if re.fullmatch(r"[0-9a-f-]{36}\.[0-9a-f]{64}", p.stem)
        and not p.is_symlink()
        and p.is_file()
        and not (RESULTS / f"{p.stem}.json").exists()
    }
    if not pending:
        return
    requested = working_release()
    expected = backup_name(*requested) if requested else None
    for key, archive in pending.items():
        if key == expected and requested:
            prepare(archive, *requested)
        else:
            write_result(RESULTS / f"{key}.json", {"refused": "No working Odoo request needs this backup."})


def ensure_proxy() -> None:
    proxy = docker("ps", "-a", "--filter", f"name=^/{PROXY}$", "--format", "{{.Names}} {{.State}}")
    if proxy:
        if proxy != f"{PROXY} running":
            docker("start", PROXY)
        return
    [binding] = json.loads(docker("compose", "config", "--format", "json"))["services"]["odoo"]["ports"]
    address = binding.get("host_ip", "127.0.0.1")
    if ":" in address:
        address = f"[{address}]"
    docker(
        "run",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        PROXY,
        "--network",
        NETWORK,
        "-p",
        f"{address}:{binding['published']}:8069",
        "-v",
        f"{ROUTES}:/routes:ro",
        PROXY_IMAGE,
        "--entrypoints.web.address=:8069",
        "--providers.file.directory=/routes",
        "--providers.file.watch=true",
        "--providers.providersThrottleDuration=100ms",
        "--log.level=ERROR",
    )


def bootstrap(build: str, uid: int, gid: int) -> None:
    if (ROUTES / ROUTE_FILE).exists():
        active_web()
        return
    approved(build)
    docker("pull", PROXY_IMAGE)
    decisions = STATE / "gate" / "gate"
    if decisions.is_dir() and any(decisions.iterdir()):
        raise HostError("The initial control gate is incomplete. Inspect it before attempting recovery.")
    for folder in (STATE, STATE / "gate", RESULTS):
        folder.mkdir(exist_ok=True)
    for folder in (BACKUPS, ROUTES, decisions):
        folder.mkdir(exist_ok=True)
        os.chown(folder, uid, gid)
    sealed = STATE / "sealed"
    sealed.mkdir(exist_ok=True)
    os.chown(sealed, 0, gid)
    sealed.chmod(0o750)
    BACKUPS.chmod(0o700)
    slot = str(uuid4())
    name = ensure_slot("web", slot, build)
    private_health(name, build)
    docker(
        "compose",
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "--pull",
        "never",
        "--entrypoint",
        "/venv/bin/python",
        "worker",
        "-m",
        "launchplane.control_gate",
        slot,
        image=build,
    )
    docker("update", "--restart", "no", "launchplane-odoo-worker-1", "launchplane-odoo-odoo-1")
    docker("stop", "launchplane-odoo-worker-1", "launchplane-odoo-odoo-1")
    ensure_proxy()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--active", action="store_true")
    parser.add_argument("--bootstrap")
    parser.add_argument("--resume-upgrade")
    parser.add_argument("--uid", type=int, default=1000)
    parser.add_argument("--gid", type=int, default=1000)
    args = parser.parse_args()
    if args.active:
        sys.stdout.write(active_web() + "\n")
        return
    if args.resume_upgrade:
        if (OFFLINE_BACKUPS / "pending").exists():
            raise HostError("The offline upgrade can still restore its backup. Finish it before starting Odoo.")
        build = args.resume_upgrade
        approved(build)
        slot = str(UUID(active_web().removeprefix("lp-web-")))
        web = ensure_slot("web", slot, build)
        private_health(web, build)
        ensure_proxy()
        until = time.monotonic() + 45
        while loaded_build(web) != build:
            if time.monotonic() >= until:
                raise HostError("The control proxy did not serve the upgraded web.")
            time.sleep(1)
        align_worker()
        worker = web.replace("lp-web-", "lp-worker-", 1)
        if docker("inspect", "-f", "{{.Image}} {{.State.Status}}", worker) != f"{build} running":
            raise HostError("The worker for the upgraded control site did not start.")
        return
    if args.bootstrap:
        bootstrap(args.bootstrap, args.uid, args.gid)
        return
    while True:
        try:
            reconcile()
        except (HostError, OSError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
            log.warning("Control deployment will look again: %s", error)
        time.sleep(1)


if __name__ == "__main__":
    main()
