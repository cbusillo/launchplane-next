"""Swap a website's web and database Swarm services for the same two plain containers, or put the services back.

Run by the host operator, with no other packages, on the server that runs both. See docs/copying.md.
"""

import json
import re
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
    return docker("ps", "--all", "--format", "{{.Names}}", "--filter", f"label=com.docker.compose.project={PROJECT}").split()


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


# A server loses an overlay for a moment when its last container leaves, and a container started then fails.
def network_name(network: str, pair: set[str]) -> str:
    found: dict[str, Any] = json.loads(docker("network", "inspect", network))[0]
    name: str = found["Name"]
    if not found["Attachable"]:
        refuse(f"The network {name} takes no plain containers, because it is not attachable.")
    if not any(re.fullmatch("[a-f0-9]{64}", each) and each not in pair for each in found["Containers"]):
        refuse(f"Only this site uses the network {name}, so it might not start again once stopped. Keep another container on it.")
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
def plain_container(name: str, spec: dict[str, Any], running: dict[str, Any], pair: set[str]) -> dict[str, Any]:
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
        "networks": {network_name(each["Target"], pair): {"aliases": each.get("Aliases") or []} for each in networks},
        "restart": "always",
    }
    return {key: value for key, value in container.items() if value}


# Swarm deletes an unnamed volume with its container.
def check_named(name: str, spec: dict[str, Any], mounts: list[dict[str, Any]]) -> None:
    named = {each["Source"] for each in mounts_of(spec) if each.get("Source")}
    for each in mounts:
        if each["Type"] == "volume" and each["Name"] not in named:
            refuse(f"{name} keeps {each['Destination']} on an unnamed volume, and stopping it could delete it.")


# PostgreSQL's image makes an unnamed volume beside a data folder mounted deeper, so only the mount with the data counts.
def check_database(name: str, spec: dict[str, Any], running: dict[str, Any]) -> None:
    folder = next((each.removeprefix("PGDATA=") for each in running["Config"]["Env"] if each.startswith("PGDATA=")), "")
    around = [each for each in running["Mounts"] if folder and PurePosixPath(folder).is_relative_to(each["Destination"])]
    holding = max(around, key=lambda each: len(PurePosixPath(each["Destination"]).parts), default=dict[str, Any]())
    if holding.get("Type") != "volume":
        refuse(f"{name} must keep its PostgreSQL data on a named volume.")
    check_named(name, spec, [holding])
    if users_of_data(spec) != {running["Id"]}:
        refuse(f"Another container uses the data volume of {name}. Stop it first.")


def users_of_data(database: dict[str, Any]) -> set[str]:
    volumes = [each["Source"] for each in mounts_of(database) if each["Type"] == "volume" and each.get("Source")]
    used = [docker("ps", "--quiet", "--no-trunc", "--filter", f"volume={volume}") for volume in volumes]
    return {container for each in used for container in each.split()}


# Two PostgreSQL servers on one volume damage it.
def wait_for_free_data(database: str) -> None:
    spec = read_service(database)
    wait_until(lambda: not users_of_data(spec), f"the data volume of {database} to be free")


# A second container of the site that only runs its scheduled job. A takeover stops it with the site and brings it back with it.
def job_container(web: dict[str, Any], command: list[str]) -> dict[str, Any]:
    return web | {
        "container_name": f"{web['container_name']}-job",
        "command": literal(command),
        "environment": [*web.get("environment", ()), "PLATFORM_INSTANCE=prod"],
        "networks": {name: {} for name in web.get("networks", {})},
    }


def swap(web: str, database: str, *job: str) -> None:
    if plain_pair():
        refuse(f"The Compose project {PROJECT} already has containers.")
    containers = {name: running_container(name) for name in (web, database)}
    pair = {running["Id"] for running in containers.values()}
    services: dict[str, dict[str, Any]] = {}
    for name, running in containers.items():
        spec = read_service(name)
        if name == database:
            check_database(name, spec, running)
        else:
            check_named(name, spec, running["Mounts"])
        services[name] = plain_container(name, spec, running, pair)
    if job:
        services[f"{web}-job"] = job_container(services[web], [*job])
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
        wait_for_free_data(database)
        # Both exist before either starts, so an interrupted start leaves nothing that undo can't see.
        docker(*compose, "create", given=json.dumps(project))
        docker("start", database, *(name for name in services if name != database))
    except BaseException:
        sys.stderr.write("The swap failed. Putting the services back.\n")
        undo(web, database)
        raise


# The database stops last, so a job can finish its run and save it.
def remove_plain_pair(database: str) -> None:
    pair = plain_pair()
    for names in ([name for name in pair if name != database], [name for name in pair if name == database]):
        if names:
            docker("stop", "--timeout", "60", *names)
            docker("rm", *names)


def undo(web: str, database: str) -> None:
    remove_plain_pair(database)
    for name in (database, web):
        placement: dict[str, Any] = read_service(name)["TaskTemplate"].get("Placement") or {}
        if HOLD in placement.get("Constraints", ()):
            if name == database:
                wait_for_free_data(database)
            docker("service", "update", "--detach", "--constraint-rm", HOLD, "--replicas", "1", name)
        wait_until(lambda name=name: bool(tasks(name)), f"{name} to start")
    # Docker may finish making a container a moment after an interrupted swap gave up on it. It never starts by itself.
    remove_plain_pair(database)


if __name__ == "__main__":
    if len(sys.argv) < 4 or sys.argv[1] not in ("swap", "undo") or (sys.argv[1] == "undo" and len(sys.argv) > 4):
        sys.exit("Usage: python3 swap-swarm-pair.py swap|undo WEB_SERVICE DATABASE_SERVICE. A swap can end with a job's command.")
    {"swap": swap, "undo": undo}[sys.argv[1]](*sys.argv[2:])
