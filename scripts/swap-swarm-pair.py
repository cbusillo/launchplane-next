"""Swap a website's web and database Swarm services for the same two plain containers, or put the services back.

Run by the host operator, with no other packages, on the server that runs both. See docs/copying.md.
"""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import PurePosixPath
from time import monotonic, sleep
from typing import Any, NoReturn

PROJECT = "old-site"
# No server carries this label, so Swarm starts nothing while a service has the rule.
HOLD = "node.labels.old-site==held"
SECONDS = 90
# What a service can have that this script does not give the plain container.
UNCARRIED = ("Secrets", "Configs", "Privileges", "Sysctls", "CapabilityAdd", "CapabilityDrop", "Hosts", "DNSConfig", "Groups")


def docker(*arguments: str, given: str = "") -> str:
    result = subprocess.run(["docker", *arguments], input=given, capture_output=True, text=True, check=False)  # noqa: S603, S607
    if result.returncode:
        sys.exit(f"docker {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def tasks(service: str) -> list[str]:
    return docker("ps", "--quiet", "--filter", f"label=com.docker.swarm.service.name={service}").split()


def plain_pair() -> list[str]:
    return docker("ps", "--all", "--quiet", "--filter", f"label=com.docker.compose.project={PROJECT}").split()


def wait_until(reached: Callable[[], bool], waiting_for: str) -> None:
    deadline = monotonic() + SECONDS
    while not reached():
        if monotonic() > deadline:
            sys.exit(f"Waited {SECONDS} seconds for {waiting_for}.")
        sleep(0.5)


def refuse(reason: str) -> NoReturn:
    sys.exit(f"{reason} Nothing was changed.")


def read_service(name: str) -> dict[str, Any]:
    spec: dict[str, Any] = json.loads(docker("service", "inspect", name))[0]["Spec"]
    return spec


def mounts_of(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return spec["TaskTemplate"]["ContainerSpec"].get("Mounts") or []


# A server drops an overlay that no container uses, and can attach a container to it again only by name.
def network_name(network: str) -> str:
    name, attachable = docker("network", "inspect", "--format", "{{.Name}} {{.Attachable}}", network).split()
    if attachable != "true":
        refuse(f"The network {name} takes no plain containers, because it is not attachable.")
    return name


def running_container(service: str) -> dict[str, Any]:
    found = tasks(service)
    if len(found) != 1:
        refuse(f"{service} must run one container on this server, and it runs {len(found)}.")
    container: dict[str, Any] = json.loads(docker("inspect", found[0]))[0]
    return container


# Compose fills in `$NAME` in a value, and `$$` stands for one dollar sign.
def literal(values: list[str] | None) -> list[str]:
    return [value.replace("$", "$$") for value in values or []]


# The same image and settings as the container that runs now, whatever the service's tag means by this time.
def plain_container(name: str, spec: dict[str, Any], running: dict[str, Any]) -> dict[str, Any]:
    task: dict[str, Any] = spec["TaskTemplate"]
    endpoint: dict[str, Any] = spec.get("EndpointSpec") or {}
    networks, config = list[dict[str, Any]](task.get("Networks") or []), running["Config"]
    lost = [key for key in UNCARRIED if task["ContainerSpec"].get(key)] + (["published ports"] if endpoint.get("Ports") else [])
    lost += [f"a subfolder mount at {each['Target']}" for each in mounts_of(spec) if "Subpath" in str(each.get("VolumeOptions"))]
    if lost:
        refuse(f"{name} has {', '.join(lost)}, which a plain container would start without.")
    container: dict[str, Any] = {
        "container_name": name,
        "image": running["Image"],
        "pull_policy": "never",
        "entrypoint": literal(config.get("Entrypoint")),
        "command": literal(config.get("Cmd")),
        "user": config.get("User"),
        "working_dir": config.get("WorkingDir"),
        "environment": literal(config.get("Env")),
        "volumes": [
            {"type": each["Type"], "target": each["Target"], "read_only": each.get("ReadOnly", False)}
            | ({"source": each["Source"]} if each.get("Source") else {})
            for each in mounts_of(spec)
        ],
        "networks": {network_name(each["Target"]): {"aliases": each.get("Aliases") or []} for each in networks},
        "restart": "always",
    }
    return {key: value for key, value in container.items() if value}


# Swarm deletes an unnamed volume with its container. PostgreSQL's image makes one beside a data folder mounted deeper.
def check_volumes(name: str, spec: dict[str, Any], running: dict[str, Any]) -> None:
    named = {each["Source"] for each in mounts_of(spec) if each.get("Source")}
    mounts = {PurePosixPath(each["Destination"]): each for each in running["Mounts"]}
    kept = list(mounts)
    if data := next((each.removeprefix("PGDATA=") for each in running["Config"]["Env"] if each.startswith("PGDATA=")), ""):
        around = [path for path in mounts if PurePosixPath(data).is_relative_to(path)]
        if not around:
            refuse(f"{name} keeps {data} inside its container, and stopping it would delete it.")
        kept = [max(around, key=lambda path: len(path.parts))]
    for path in kept:
        if mounts[path]["Type"] == "volume" and mounts[path]["Name"] not in named:
            refuse(f"{name} keeps {path} on an unnamed volume, and stopping it could delete it.")


# Two PostgreSQL servers on one volume damage it.
def wait_for_free_volumes(database: dict[str, Any]) -> None:
    for each in mounts_of(database):
        if each["Type"] == "volume":
            used = ("ps", "--quiet", "--filter", f"volume={each['Source']}")
            wait_until(lambda used=used: not docker(*used), f"the volume {each['Source']} to be free")


def swap(web: str, database: str) -> None:
    if plain_pair():
        refuse(f"The Compose project {PROJECT} already has containers.")
    services: dict[str, dict[str, Any]] = {}
    for name in (web, database):
        spec, running = read_service(name), running_container(name)
        check_volumes(name, spec, running)
        services[name] = plain_container(name, spec, running)
    networks = {name for service in services.values() for name in service.get("networks", {})}
    volumes = {each["source"] for service in services.values() for each in service.get("volumes", ()) if each["type"] == "volume"}
    project = {
        "services": services,
        "networks": {name: {"external": True, "name": name} for name in networks},
        "volumes": {name: {"external": True} for name in volumes},
    }
    compose = ("compose", "--project-name", PROJECT, "--file", "-")
    docker(*compose, "config", "--quiet", given=json.dumps(project))
    try:
        for name in (web, database):
            docker("service", "update", "--detach", "--constraint-add", HOLD, "--replicas", "0", name)
            wait_until(lambda name=name: not tasks(name), f"{name} to stop")
        wait_for_free_volumes(read_service(database))
        docker(*compose, "up", "--detach", given=json.dumps(project))
    except BaseException:
        sys.stderr.write("The swap failed. Putting the services back.\n")
        undo(web, database)
        raise


def undo(web: str, database: str) -> None:
    docker("compose", "--project-name", PROJECT, "down", "--timeout", "60")
    for name in (database, web):
        placement: dict[str, Any] = read_service(name)["TaskTemplate"].get("Placement") or {}
        if HOLD in placement.get("Constraints", ()):
            if name == database:
                wait_for_free_volumes(read_service(database))
            docker("service", "update", "--detach", "--constraint-rm", HOLD, "--replicas", "1", name)
        wait_until(lambda name=name: bool(tasks(name)), f"{name} to start")
    # Compose leaves a container that never started, and Docker may finish making it a moment later.
    if left := plain_pair():
        docker("rm", *left)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("swap", "undo"):
        sys.exit("Usage: python3 swap-swarm-pair.py swap|undo WEB_SERVICE DATABASE_SERVICE")
    {"swap": swap, "undo": undo}[sys.argv[1]](*sys.argv[2:])
