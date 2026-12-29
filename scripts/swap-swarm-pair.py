"""Swap a website's web and database Swarm services for the same two plain containers, or put the services back.

Run by the host operator, with no other packages, on the server that runs both. See docs/copying.md.
"""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import PurePosixPath
from time import monotonic, sleep
from typing import Any

PROJECT = "old-site"
# No server carries this label, so Swarm starts nothing while a service has the rule.
HOLD = "node.labels.old-site==held"
SECONDS = 90
UNCARRIED = {"Secrets", "Configs", "Privileges", "Sysctls", "CapabilityAdd", "CapabilityDrop", "Hosts", "DNSConfig", "Groups"}


def docker(*arguments: str, given: str = "") -> str:
    result = subprocess.run(["docker", *arguments], input=given, capture_output=True, text=True, check=False)  # noqa: S603, S607
    if result.returncode:
        sys.exit(f"docker {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def tasks(service: str) -> list[str]:
    return docker("ps", "--quiet", "--filter", f"label=com.docker.swarm.service.name={service}").split()


def wait_until(reached: Callable[[], bool], waiting_for: str) -> None:
    deadline = monotonic() + SECONDS
    while not reached():
        if monotonic() > deadline:
            sys.exit(f"Waited {SECONDS} seconds for {waiting_for}.")
        sleep(0.5)


def read_service(name: str) -> dict[str, Any]:
    spec: dict[str, Any] = json.loads(docker("service", "inspect", name))[0]["Spec"]
    if spec["Name"] != name:
        sys.exit(f"Name the service {spec['Name']} in full.")
    return spec


def mounts_of(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return spec["TaskTemplate"]["ContainerSpec"].get("Mounts") or []


# A server drops an overlay that no container uses, and can attach a container to it again only by name.
def network_name(network: str) -> str:
    return docker("network", "inspect", "--format", "{{.Name}}", network).strip()


# Compose fills in `$NAME` in a value, and `$$` stands for one dollar sign.
def literal(values: list[str]) -> list[str]:
    return [value.replace("$", "$$") for value in values]


def plain_container(spec: dict[str, Any]) -> dict[str, Any]:
    name: str = spec["Name"]
    task: dict[str, Any] = spec["TaskTemplate"]
    run: dict[str, Any] = task["ContainerSpec"]
    endpoint: dict[str, Any] = spec.get("EndpointSpec") or {}
    mounts, networks = mounts_of(spec), list[dict[str, Any]](task.get("Networks") or [])
    lost = sorted(key for key in UNCARRIED if run.get(key))
    lost += ["published ports"] if endpoint.get("Ports") else []
    lost += [f"a subfolder mount at {each['Target']}" for each in mounts if "Subpath" in str(each.get("VolumeOptions"))]
    if lost:
        sys.exit(f"{name} has {', '.join(lost)}, which a plain container would start without. Nothing was changed.")
    container: dict[str, Any] = {
        "container_name": name,
        "image": run["Image"],
        "entrypoint": literal(run.get("Command") or []),
        "command": literal(run.get("Args") or []),
        "user": run.get("User"),
        "working_dir": run.get("Dir"),
        "environment": literal(run.get("Env") or []),
        "volumes": [
            {"type": each["Type"], "target": each["Target"], "read_only": each.get("ReadOnly", False)}
            | ({"source": each["Source"]} if each.get("Source") else {})
            for each in mounts
        ],
        "networks": {network_name(each["Target"]): {"aliases": each.get("Aliases") or []} for each in networks},
        "restart": "always",
    }
    return {key: value for key, value in container.items() if value}


# Swarm deletes an unnamed volume with its container, so the data must be on one the service names.
def check_data_volume(database: dict[str, Any]) -> None:
    name = database["Name"]
    [container] = tasks(name) or sys.exit(f"{name} does not run on this server. Nothing was changed.")
    environment: list[str] = json.loads(docker("inspect", container))[0]["Config"]["Env"]
    data = PurePosixPath(next((each.removeprefix("PGDATA=") for each in environment if each.startswith("PGDATA=")), "/"))
    holding = [each for each in mounts_of(database) if data.is_relative_to(each["Target"])]
    held = max(holding, key=lambda each: len(PurePosixPath(each["Target"]).parts), default=dict[str, Any]())
    if held.get("Type") != "volume" or not held.get("Source"):
        sys.exit(f"{name} keeps {data} outside a named volume, and stopping it could delete it. Nothing was changed.")


# Two PostgreSQL servers on one volume damage it.
def wait_for_free_volumes(database: dict[str, Any]) -> None:
    for each in mounts_of(database):
        if each["Type"] == "volume":
            used = ("ps", "--quiet", "--filter", f"volume={each['Source']}")
            wait_until(lambda used=used: not docker(*used), f"the volume {each['Source']} to be free")


def swap(web: str, database: str) -> None:
    specs = {name: read_service(name) for name in (web, database)}
    if not tasks(web):
        sys.exit(f"{web} does not run on this server. Nothing was changed.")
    check_data_volume(specs[database])
    services = {name: plain_container(spec) for name, spec in specs.items()}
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
        wait_for_free_volumes(specs[database])
        docker(*compose, "up", "--detach", given=json.dumps(project))
    except SystemExit:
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


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("swap", "undo"):
        sys.exit("Usage: python3 swap-swarm-pair.py swap|undo WEB_SERVICE DATABASE_SERVICE")
    {"swap": swap, "undo": undo}[sys.argv[1]](*sys.argv[2:])
