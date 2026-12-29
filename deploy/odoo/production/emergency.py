"""Puts a known-good Launchplane build on today's data, by hand, when Launchplane can't release itself or go back."""

import fcntl
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, NoReturn

type Facts = dict[str, Any]

CLOSED: Final = Path("private/release-status/closed")
SAVED: Final = Path("private/control-release.json")
SET_ASIDE: Final = Path("private/control-release.set-aside.json")
DATA: Final = Path("/srv/launchplane/data")
DRIVER: Final = "launchplane-control-move"
SERVICE: Final = f"{DRIVER}.service"
PROXY: Final = "launchplane-proxy"
ADDRESS: Final = "production.launchplane.test"
ROUTES: Final = "/etc/traefik/launchplane"
ROUTE: Final = f"{ROUTES}/routes/{ADDRESS}.yml"
PORT: Final = 8069
EVENTS_PORT: Final = 8072
TEMPLATE: Final = "-before-emergency"
NO_BACKUP: Final = "There is no checked outside backup, so nothing was changed."
HALF_MERGED: Final = (
    "A release may have been cut off while its changes were going into the main data, so nothing was changed. "
    "Leave Back soon up. If the release can't finish by itself, Chris decides what happens to the data."
)
SERVER: Final = "/odoo/odoo-bin"
# Each background part: the end of its container's name, the installed service whose access it has, and its command.
ROLES: Final[Mapping[str, tuple[str, str, tuple[str, ...]]]] = {
    "worker": ("-background-service", "worker", (SERVER, "lane_worker")),
    "reader": ("-host-reader", "reader", (SERVER, "lane_worker", "--host-operations")),
    "jobs": ("-scheduled-jobs", "odoo", (SERVER, "--no-http", "--max-cron-threads=1")),
}
# Read from the build itself, as every release checks it: each stored field where the build expects it, and the files.
CHECK: Final = """
import json
from launchplane.odoo import CHECK, CURRENT_SCHEMA
exec(CURRENT_SCHEMA + CHECK.format(want=json.dumps({"modules": ["launchplane"]})))
"""
END_STUCK_RELEASE: Final = """
from odoo import fields
rows = env["launchplane.request"].search([
    ("product", "=", "launchplane"), ("lane", "=", "production"), ("work", "=", "moving"),
    ("asked_by", "=", "Launchplane control host"), ("stands", "in", ("working", "waiting")),
])
rows.write({
    "stands": "failed", "ended_at": fields.Datetime.now(), "waiting_for": False,
    "error": "This release got stuck. A person put a known-good build back by hand on the server.",
})
env.cr.commit()
"""


class EmergencyError(Exception):
    pass


def refuse(reason: str) -> NoReturn:
    raise EmergencyError(reason)


def run(*command: str, given: str | None = None) -> str:
    result = subprocess.run(command, input=given, capture_output=True, text=True, check=False)  # noqa: S603
    if result.returncode:
        # The image's Python ends with profiling lines that say nothing about the failure.
        said = [line for line in result.stderr.splitlines() if line.strip() and not line.startswith("profiling:")]
        refuse(f"{' '.join(command[:3])} failed: {said[-1] if said else f'exit {result.returncode}'}")
    return result.stdout.strip()


def docker(*command: str, given: str | None = None) -> str:
    return run("docker", *command, given=given)


def wait_for(what: str, ready: Callable[[], bool], seconds: int = 90) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if ready():
                return
        except EmergencyError:
            pass
        if time.monotonic() > deadline:
            refuse(f"Waited {seconds} seconds for {what}.")
        time.sleep(1)


def write(path: Path, content: str, mode: int = 0o600) -> None:
    pending = path.with_name(path.name + ".new")
    pending.write_text(content)
    pending.chmod(mode)
    pending.replace(path)
    run("sync", "-f", str(path.parent))


# Finding the build


def passed_build(revision: str) -> tuple[str, dict[str, str]]:
    repository = os.environ.get("LAUNCHPLANE_RELEASE_REPOSITORY", "cbusillo/launchplane-next")
    origin = os.environ.get("LAUNCHPLANE_RELEASE_GIT", f"https://github.com/{repository}.git")
    registry = os.environ.get("LAUNCHPLANE_RELEASE_IMAGE", f"ghcr.io/{repository}")
    source = Path("private/control-release-source.git")
    if not source.is_dir():
        run("git", "init", "--bare", "-q", str(source))
    marker = "refs/heads/bed-suite-passed"
    try:
        run("git", "-C", str(source), "fetch", "--no-tags", origin, f"+{marker}:{marker}")
    except EmergencyError as error:
        sys.stderr.write(f"Using the suite results already on this server. {error}\n")
    said = run(sys.executable, "production/bed_pass.py", "--passed-build", str(source), registry, revision)
    run_number, attempt, image = said.split()
    labels = {
        "org.opencontainers.image.revision": revision,
        "launchplane.run-id": run_number,
        "launchplane.run-attempt": attempt,
    }
    return image, labels


def fetch(image: str, labels: dict[str, str]) -> Facts:
    try:
        docker("image", "inspect", image)
    except EmergencyError:
        docker("pull", "--quiet", image)
    [found] = json.loads(docker("image", "inspect", image))
    if not labels.items() <= (found["Config"]["Labels"] or {}).items():
        refuse("The image does not match the build that passed the full suite.")
    # The next release runs this from the build that serves, so a build without it can't be released from.
    driver = "import launchplane.control_entry"
    docker("run", "--rm", "--network", "none", "--entrypoint", "/venv/bin/python", image, "-c", driver)
    return found


# Reading the server


def containers(*filters: str) -> list[Facts]:
    options = [word for name in filters for word in ("--filter", name)]
    names = docker("ps", "-aq", *options).split()
    return json.loads(docker("inspect", *names)) if names else []


def lane(part: str = "") -> list[Facts]:
    marks = ["launchplane.product=launchplane", "launchplane.lane=production", *([f"launchplane.part={part}"] if part else [])]
    return containers(*(f"label={mark}" for mark in marks))


def name_of(container: Facts) -> str:
    return container["Name"].removeprefix("/")


def label(container: Facts, name: str) -> str:
    return container["Config"]["Labels"].get(f"launchplane.{name}", "")


# The earlier web is the one the stuck release did not make. Once that is gone, the switched one is the site.
def site_to_restore(webs: list[Facts], route: str, copies: list[str]) -> Facts:
    if kept := [web for web in webs if name_of(web).endswith(TEMPLATE)]:
        webs = kept
    webs = [web for web in webs if f"launchplane-data-{label(web, 'data-set')}-database" not in copies]
    releasing = route.partition("\n")[0].removeprefix("# ").partition(" ")[0]
    found = [web for web in webs if label(web, "generation") != releasing] or webs
    if len(found) != 1:
        refuse(f"Found {len(found)} web containers that could be the site. Nothing was replaced.")
    return found[0]


def may_be_half_merged(copy: Path) -> bool:
    if not (copy / "sealed").exists():
        return False
    try:
        return not all(json.loads((copy / part / "merge.json").read_text())["finished"] for part in ("database", "files"))
    except (OSError, ValueError, KeyError):
        return True


# Stopping what is under way


def stop_driver() -> None:
    # Until this is enabled again, control-move refuses and a reboot does not start the release.
    run("systemctl", "disable", "--now", SERVICE)
    for driver in containers(f"name=^/{DRIVER}$"):
        docker("rm", "--force", driver["Id"])
    # Each step on the storage is its own container, and outlives the driver that started it.
    for helper in containers("label=launchplane.storage-paths"):
        docker("wait", helper["Id"])
        docker("rm", "--force", helper["Id"])


@contextmanager
def stuck_release_stopped() -> Generator[None]:
    try:
        stop_driver()
        yield
    finally:
        run("systemctl", "enable", SERVICE)
        if SAVED.exists():
            run("systemctl", "start", "--no-block", SERVICE)
            sys.stderr.write(f"The unfinished release was started again. Follow it with journalctl -u {SERVICE}.\n")


def refuse_half_merged_data() -> None:
    if any(may_be_half_merged(copy) for copy in DATA.iterdir() if copy.is_dir()):
        refuse(HALF_MERGED)


def back_up(image: str, image_id: str, serving: str) -> None:
    device = run("findmnt", "-n", "-o", "SOURCE", "--target", str(DATA))
    settings = run("sha256sum", "private/production-sign-in.json").split()[0]
    generation, task = secrets.token_hex(12), ""
    script = Path("production/control-backup.py").read_text()
    deploy = Path.cwd()
    command = ["docker", "run", "--rm", "--interactive", "--pull", "never", "--entrypoint", "/venv/bin/python"]
    for needed in ("proxmox.token", "control"):
        command += ["--mount", f"type=bind,source={deploy}/executor-tls/{needed},target=/run/launchplane/{needed},readonly"]
    command += ["--env", "LAUNCHPLANE_PROXMOX_TOKEN_FILE=/run/launchplane/proxmox.token", image, "-"]
    command.append(socket.gethostname().partition(".")[0])
    while True:
        arguments = [serving, image_id, settings, device, device, generation, task, ""]
        result = subprocess.run([*command, *arguments], input=script, capture_output=True, text=True, check=False)  # noqa: S603
        if started := re.search(r"^PBS task (UPID:\S+)$", result.stdout, re.MULTILINE):
            task = started[1]
        said = (result.stdout if result.returncode == 0 else result.stderr).strip().splitlines()[-1:]
        sys.stdout.write("".join(f"{line}\n" for line in said))
        if result.returncode == 0:
            return
        if result.returncode != os.EX_TEMPFAIL:
            refuse(NO_BACKUP)
        time.sleep(10)


def close_door() -> None:
    if SAVED.exists():
        SAVED.replace(SET_ASIDE)
    write(CLOSED, "emergency\n", 0o644)
    docker("compose", "up", "-d", "--no-deps", "--wait", "door")


def stop_everything() -> None:
    docker("stop", *(part["Id"] for part in lane()))
    # A command the stuck release sent to the gate ends with the proxy it runs in.
    docker("restart", PROXY)


# Replacing the build


# What Launchplane itself gave the container. The rest came from the old image, and the new one brings its own.
def without_image(container: Facts, image: Facts) -> Facts:
    config, supplied = container["Config"], image["Config"]
    given_labels: dict[str, str] = supplied["Labels"] or {}
    own = {key: value for key, value in config.items() if value != supplied.get(key) and key not in ("Hostname", "Image")}
    return own | {
        "Env": [entry for entry in config["Env"] if entry not in supplied["Env"]],
        "Labels": {key: value for key, value in config["Labels"].items() if given_labels.get(key) != value},
    }


def installed_services() -> Facts:
    return json.loads(docker("compose", "-f", "compose.yaml", "-f", "production/compose.yaml", "config", "--format", "json"))


def web_body(site: Facts, supplied: Facts, image: str) -> Facts:
    own = without_image(site, supplied)
    return own | {
        "Image": image,
        "Labels": own["Labels"] | {"launchplane.build": image},
        "HostConfig": site["HostConfig"],
        "NetworkingConfig": {"EndpointsConfig": {network: {} for network in site["NetworkSettings"]["Networks"]}},
    }


# A background part has the web's data and login with its own service's access, never the web's.
def role_body(web: Facts, name: str, role: str, installed: Facts) -> Facts:
    _, service_name, command = ROLES[role]
    service, web_service = installed["services"][service_name], installed["services"]["odoo"]
    given = {key: value.replace("$$", "$") for key, value in service["environment"].items() if value is not None}
    # Every part is told which site it is. Anything else the web's own service gave it stays with the web.
    of_web = web_service["environment"].keys() - {"PLATFORM_INSTANCE"}
    shared = dict(entry.split("=", 1) for entry in web["Env"] if entry.partition("=")[0] not in of_web)
    environment = given | shared
    labels = {key: value for key, value in web["Labels"].items() if key not in ("launchplane.events", "launchplane.sizing")}
    labels |= {"launchplane.part": "background-service", "launchplane.instance": name}
    if environment.get("LAUNCHPLANE_REGISTRY_PASSWORD"):
        hidden = {*labels["launchplane.secret-variables"].split(","), "LAUNCHPLANE_REGISTRY_PASSWORD"}
        labels["launchplane.secret-variables"] = ",".join(sorted(hidden))
    mounts = [
        {
            "Type": mount["type"],
            "Source": installed["volumes"][mount["source"]]["name"] if mount["type"] == "volume" else mount["source"],
            "Target": mount["target"],
            "ReadOnly": mount.get("read_only", False),
        }
        for mount in service["volumes"]
        if mount["target"] not in ("/etc/odoo.conf", "/var/run/postgresql") and not mount["target"].startswith("/volumes/data")
    ]
    data_network = f"launchplane-data-{labels['launchplane.data-set']}"
    networks = [data_network, *(installed["networks"][network]["name"] for network in service["networks"])]
    host = web["HostConfig"] | {"Mounts": mounts, "RestartPolicy": {"Name": service["restart"]}, "NetworkMode": data_network}
    return web | {
        "Env": [f"{key}={value}" for key, value in environment.items()],
        "Cmd": list(command),
        "Labels": labels,
        "HostConfig": host,
        "NetworkingConfig": {"EndpointsConfig": {network: {} for network in networks}},
    }


def start(name: str, body: Facts) -> None:
    create = ["curl", "-fsS", "--unix-socket", "/var/run/docker.sock", "-H", "Content-Type: application/json", "--data-binary", "@-"]
    run(*create, f"http://localhost/containers/create?name={name}", given=json.dumps(body))
    docker("start", name)


def open_database(site: Facts) -> None:
    [database] = [part["Id"] for part in lane("database") if label(part, "data-set") == label(site, "data-set")]
    docker("start", database)
    wait_for("the database", lambda: bool(docker("exec", database, "pg_isready", "-U", "postgres")))
    allow = "ALTER DATABASE app WITH ALLOW_CONNECTIONS true"
    docker("exec", database, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres", "-c", allow)


def in_odoo(web: str, script: str) -> None:
    docker("exec", "--interactive", web, SERVER, "shell", "--no-http", "--log-level=error", given=script)


def start_web(site: Facts, image: str) -> Facts:
    name = name_of(site).removesuffix(TEMPLATE)
    [supplied] = json.loads(docker("image", "inspect", site["Image"]))
    body = web_body(site, supplied, image)
    # Kept until the site is open, so a run that was cut off starts again from the same container.
    if name == name_of(site):
        docker("rename", name, name + TEMPLATE)
    for part in lane():
        if label(part, "part") != "database" and part["Id"] != site["Id"]:
            docker("rm", "--force", part["Id"])
    start(name, body)
    try:
        health = f"http://127.0.0.1:{PORT}/web/health"
        wait_for("the build to answer", lambda: bool(docker("exec", name, "curl", "-fsS", health)))
        in_odoo(name, CHECK)
    except EmergencyError as error:
        docker("stop", name)
        problem = error
    else:
        return body
    refuse(
        f"This build can't run on today's data, so Back soon stays up. {problem} No old data was put back. "
        "Chris decides what happens next. You can also run this command again with another build."
    )


def start_roles(name: str, web: Facts) -> None:
    installed = installed_services()
    for role, (ending, _, _) in ROLES.items():
        start(name + ending, role_body(web, name, role, installed))
    wait_for_roles(name, installed)


def wait_for_roles(name: str, installed: Facts) -> None:
    for role, (ending, service, _) in ROLES.items():
        # The jobs only have to run. The installed services say how to ask the other two.
        kind, *test = ["CMD", "true"] if role == "jobs" else installed["services"][service]["healthcheck"]["test"]
        check = ["sh", "-ec", *test] if kind == "CMD-SHELL" else test
        wait_for(f"the {role}", healthy(name + ending, check))


def healthy(container: str, check: list[str]) -> Callable[[], bool]:
    def answers() -> bool:
        docker("exec", container, *check)
        return True

    return answers


# Opening the site


# The file Launchplane writes for this web, under the first line of the release that closed the site.
# noinspection HttpUrlsUsage
def route_for(name: str, first_line: str, hostname: str) -> str:
    service = first_line.removeprefix("# ").partition(" ")[0]
    host = f"(Host(`{ADDRESS}`) || Host(`{hostname}`))"
    web = {"rule": host, "entryPoints": ["web"], "service": service, "middlewares": [ADDRESS]}
    events = web | {"rule": f"{host} && PathPrefix(`/websocket`)", "service": f"{service}-events"}
    servers: dict[str, int] = {service: PORT, f"{service}-events": EVENTS_PORT}
    http = {
        "routers": {ADDRESS: web, f"{ADDRESS}-events": events},
        "services": {key: {"loadBalancer": {"servers": [{"url": f"http://{name}:{port}"}]}} for key, port in servers.items()},
        "middlewares": {ADDRESS: {"headers": {"customResponseHeaders": {"X-Launchplane-Instance": name}}}},
    }
    return f"{first_line}\n{json.dumps({'http': http}, indent=2)}"


# noinspection HttpUrlsUsage
def send_visitors_to(name: str, route: str, hostname: str, revision: str) -> None:
    if f"http://{name}:{PORT}" not in route:
        put = f"cat > {ROUTES}/gate/emergency && sync && mv {ROUTES}/gate/emergency {ROUTE} && sync"
        text = route_for(name, route.partition("\n")[0], hostname)
        docker("exec", "--interactive", PROXY, "flock", ROUTES, "sh", "-ec", put, given=text)
    port = docker("inspect", "--format", '{{(index (index .HostConfig.PortBindings "443/tcp") 0).HostPort}}', PROXY)
    address = f"https://{hostname}:{port}/launchplane/release-status?revision=1"
    ask = ["curl", "-fsS", "--insecure", "--resolve", f"{hostname}:{port}:127.0.0.1", "-i", address]

    def answers() -> bool:
        reply = run(*ask)
        return f"x-launchplane-instance: {name}\n" in reply.lower().replace("\r", "") and reply.endswith(revision)

    wait_for("the private route to reach this build", answers)


def status_of(origin: str, path: str, *options: str) -> str:
    form = "%{http_code} %{redirect_url}"
    try:
        return run("curl", "-sS", "--max-time", "10", "-o", "/dev/null", "-w", form, *options, origin + path)
    except EmergencyError:
        return "no answer"


def open_door(origin: str) -> None:
    CLOSED.unlink()
    empty = ("-H", "Content-Type: application/json", "-d", "{}")
    signed_out = {"/web/dataset/call_kw": empty, "/json/2/res.users/create": empty, "/running": ()}
    answers = {path: status_of(origin, path, *options) for path, options in signed_out.items()}
    if let_in := [path for path, status in answers.items() if status[0] in "23"]:
        write(CLOSED, "emergency\n", 0o644)
        refuse(f"Someone who is not signed in could use {let_in[0]}, so the door was closed again.")
    answers["/web"] = status_of(origin, "/web", "-H", "Accept: text/html")
    wanted = dict.fromkeys(signed_out, "401") | {"/web": f"303 {origin}/authentik/login?redirect=/web"}
    if wrong := [f"{path} gave {answers[path]}" for path in wanted if answers[path].strip() != wanted[path]]:
        refuse(f"The door is open, but sign-in could not be checked at {origin}: {', '.join(wrong)}. Check the site now.")


def is_open_on(image: str) -> bool:
    webs = lane("web")
    if CLOSED.exists() or SAVED.exists() or [label(web, "build") for web in webs] != [image]:
        return False
    try:
        wait_for_roles(name_of(webs[0]), installed_services())
    except EmergencyError:
        return False
    return True


def restore(revision: str) -> None:
    image, labels = passed_build(revision)
    supplied = fetch(image, labels)
    if is_open_on(image):
        sys.stdout.write("This build is already open with all its parts running. Nothing was changed.\n")
        return
    origin = json.loads(Path("private/production-sign-in.json").read_text())["web_base_url"]
    with stuck_release_stopped():
        refuse_half_merged_data()
        docker("start", PROXY)
        route = docker("exec", PROXY, "cat", ROUTE)
        copies = docker("volume", "ls", "--quiet", "--filter", "label=launchplane.copy-of").split()
        site = site_to_restore(lane("web"), route, copies)
        back_up(image, supplied["Id"], site["Image"])
        close_door()
        stop_everything()
        open_database(site)
        web = start_web(site, image)
        name = name_of(site).removesuffix(TEMPLATE)
        in_odoo(name, END_STUCK_RELEASE)
        start_roles(name, web)
        send_visitors_to(name, route, origin.removeprefix("https://"), revision)
        docker("rm", name + TEMPLATE)
        SET_ASIDE.unlink(missing_ok=True)
        CLOSED.with_name("needs-person").unlink(missing_ok=True)
    open_door(origin)
    sys.stdout.write(f"Launchplane is open again on {revision}, with today's data. Its next release starts with control-move.\n")


def main(arguments: list[str]) -> None:
    os.chdir(Path(__file__).resolve().parents[1])
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    if not re.fullmatch(r"[0-9a-f]{40}", " ".join(arguments)):
        sys.exit("Supply the full commit of a build that passed the full suite.")
    if "production/adopted.yaml" not in Path(".env").read_text() or (CLOSED.exists() and CLOSED.read_text().strip() == "opening"):
        sys.exit("This site has not finished moving to its own release. Use upgrade-offline or adopt-control.")
    with Path("offline-backups/upgrade.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            restore(*arguments)
        except EmergencyError as error:
            sys.exit(str(error))


if __name__ == "__main__":
    main(sys.argv[1:])
