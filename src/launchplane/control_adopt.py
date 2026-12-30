import json
import os
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from docker.errors import NotFound

from launchplane.act import run_update
from launchplane.adoption import backing_path, environment, read_container
from launchplane.container_host import ContainerHost
from launchplane.control_entry import control_guest
from launchplane.control_release import CONTROL_ACTOR, PRODUCT
from launchplane.control_roles import BACKGROUND_ROLES, ControlRoles, control_background_name
from launchplane.data_set import variable_value
from launchplane.docker_answers import GENERATION_LABEL, LANE_LABEL, PRODUCT_LABEL, ContainerHostRefused
from launchplane.instance import (
    DataSetUse,
    LaneBuild,
    Verdict,
    data_network_name,
    data_volume_name,
    new_generation,
    web_address_of,
)
from launchplane.job_egress import TRAEFIK_IMAGE
from launchplane.legacy_load import StoppedPair, fence_loader, load_stopped_pair
from launchplane.odoo import FILES_PATH, READ_ADDON_SCOPE, Odoo
from launchplane.product import Product
from launchplane.proxy import PROXY_NAME, TraefikProxy
from launchplane.steps import ReadOdooUpdate, Update
from launchplane.storage import OVERLAY_IMAGE
from launchplane.telling import NOBODY
from launchplane.updating import MODULE_UPDATE_SUFFIX, updated_modules

LANE: Final = "production"
OWNER: Final = f"{PRODUCT}/{LANE}"
ADDRESS: Final = web_address_of(PRODUCT, LANE)
PROXY_ROUTES: Final = "launchplane-proxy-routes"
DATA_SET: Final = "adopted-control"
WEB: Final = f"{PRODUCT}-{LANE}-{DATA_SET}"
DATABASE_VOLUME: Final = data_volume_name(DATA_SET, files=False)
FILES_VOLUME: Final = data_volume_name(DATA_SET, files=True)
USE: Final = DataSetUse(DATA_SET, data_network_name(DATA_SET), f"{PRODUCT}-{LANE}-database-{DATA_SET}", FILES_VOLUME)
LEGACY_DATABASE: Final = "launchplane_odoo"


ODOO: Final = Odoo(
    repository="cbusillo/launchplane-next",
    workflow=".github/workflows/ci.yml",
    image="ghcr.io/cbusillo/launchplane-next",
    addons_path=["/opt/project/addons", "/opt/extra_addons", "/opt/launchplane/addons", "/odoo/addons", "/odoo/odoo/addons"],
    modules=["authentik_sso", "launchplane", "helpdesk_mgmt_team_portal_scope"],
)


# PostgreSQL 16 keeps its data in a volume of its own, inside the folder the managed layout mounts.
DATABASE_IMAGE: Final = "postgres:18"
CONTROL: Final = Product.model_validate(
    {"port": 8069, "health_path": "/web/health", "database": {"image": DATABASE_IMAGE}, "odoo": ODOO.model_dump()}
)


@dataclass(frozen=True)
class InstalledSite:
    build: str
    hostname: str
    database: str
    web: str


# Only what an unopened adoption made. The caller proves that nothing has written to it.
def clear(host: ContainerHost) -> None:
    fence_loader(host, host.lane_storage().directory(DATA_SET) / "incoming")
    ours: dict[str, str | list[str] | bool] = {"label": [f"{PRODUCT_LABEL}={PRODUCT}", f"{LANE_LABEL}={LANE}"]}
    for container in host.client.containers.list(all=True, filters=ours):
        container.remove(force=True)
    remove_volume(host, DATABASE_VOLUME)
    remove_volume(host, FILES_VOLUME)
    with suppress(NotFound):
        host.client.networks.get(USE.network).remove()
    proxy = host.find_container(PROXY_NAME)
    if proxy is not None:
        proxy.remove(force=True)
    remove_volume(host, PROXY_ROUTES)
    host.lane_storage().overlay("remove", DATA_SET, "record", OWNER)


def remove_volume(host: ContainerHost, name: str) -> None:
    with suppress(NotFound):
        host.client.volumes.get(name).remove()


def stopped_control_pair(host: ContainerHost, database: str, web: str) -> StoppedPair:
    rows = read_container(host, database), read_container(host, web)
    for name in (database, web):
        if (part := host.find_container(name)) is None or part.status != "exited":
            reason = "The installed control site is still running. Nothing was copied."
            raise ContainerHostRefused(reason)
    home, image = variable_value(environment(rows[0]), "PGDATA"), rows[0].get("Image")
    if not home or not isinstance(image, str):
        reason = "The installed control database does not name its data folder and image."
        raise ContainerHostRefused(reason)
    files = backing_path(rows[1], PurePosixPath(FILES_PATH) / "filestore" / LEGACY_DATABASE)
    return StoppedPair(backing_path(rows[0], PurePosixPath(home)), files, "postgres", LEGACY_DATABASE, image)


def place_pair(host: ContainerHost, pair: StoppedPair, generation: str) -> None:
    storage = host.lane_storage()
    storage.overlay("adoption-reset", DATA_SET, "record", OWNER, generation)
    load_stopped_pair(host, pair, DATABASE_IMAGE, storage.directory(DATA_SET) / "incoming")
    storage.overlay("adoption-finish", DATA_SET, "record", OWNER, generation, "files")
    host.create_data_set_network(PRODUCT, LANE, DATA_SET, generation)
    host.create_data_set_volume(PRODUCT, LANE, DATA_SET, generation=generation)
    host.create_data_set_volume(PRODUCT, LANE, DATA_SET, files=True, generation=generation)
    host.create_database(PRODUCT, LANE, DATA_SET, USE.network, DATABASE_VOLUME, DATABASE_IMAGE)
    host.await_database(USE.database_container)


def register(host: ContainerHost, build: str, generation: str) -> None:
    description = CONTROL.model_dump(mode="json")
    script = f"""
from odoo.addons.launchplane.requests import SELF_RELEASE
product = env["launchplane.product"].search([("name", "=", {PRODUCT!r})])
product.ensure_one()
product.description = {description!r}
env["launchplane.request"].with_context(self_release=SELF_RELEASE).create({{
    "product": {PRODUCT!r}, "product_id": product.id, "generation": {generation!r}, "lane": {LANE!r}, "work": "moving",
    "stands": "done", "build": {build!r}, "accepted_description": {description!r}, "asked_by": {CONTROL_ACTOR!r},
}})
env.cr.commit()
"""
    if not host.run_in(WEB, ["sh", "-ec", f"exec {ODOO.shell} <<'ODOO'\n{script}ODOO\n"]).succeeded:
        reason = "The adopted control site could not record the build it serves."
        raise ContainerHostRefused(reason)


# The installed site's updates left out addons the image brings. Here they change the copy only.
def update_pair(host: ContainerHost, build: LaneBuild, generation: str) -> None:
    read = host.read_odoo_update(ReadOdooUpdate(build, USE.database_container))
    command = Odoo.update_command(updated_modules(PRODUCT, read.modules or ()))
    refused = run_update(host, Update(build, f"{WEB}{MODULE_UPDATE_SUFFIX}", USE, command, generation), NOBODY)
    if refused is not None:
        reason = f"The copied control site could not be updated to the build it serves. {refused.report}"
        raise ContainerHostRefused(reason)


def adopt(host: ContainerHost, proxy: TraefikProxy, installed: InstalledSite) -> None:
    clear(host)
    pair = stopped_control_pair(host, installed.database, installed.web)
    generation = new_generation()
    place_pair(host, pair, generation)
    update_pair(host, lane_build(installed.build), generation)
    host.start_instance(lane_build(installed.build), WEB, USE, generation)
    proxy.start()
    proxy.await_steady_http(WEB, CONTROL.health_path, CONTROL.port)
    checked = host.run_in(WEB, list(ODOO.check))
    if not checked.succeeded:
        reason = f"The copied control site did not pass its database and attachment checks. {checked.output.strip()}"
        raise ContainerHostRefused(reason)
    register(host, installed.build, generation)
    answer = proxy.switch(ADDRESS, generation, 1, WEB, CONTROL.port, events=True, public_host=installed.hostname)
    if answer.verdict is not Verdict.COMMITTED:
        reason = "The gate did not accept the copied control site."
        raise ContainerHostRefused(reason)
    proxy.await_route(ADDRESS, WEB, enabled=True, port=CONTROL.port, events=True, public_host=installed.hostname)


# Asked again after an interruption, it goes on from whichever part stands still.
def open_roles(host: ContainerHost, build: str) -> None:
    host.start_part(USE.database_container, NOBODY)
    host.await_database(USE.database_container)
    host.start_part(WEB, NOBODY)
    for role in BACKGROUND_ROLES:
        part = host.find_container(control_background_name(WEB, role))
        if part is not None and part.status != "running":
            part.remove(force=True)
    generation = host.client.containers.get(WEB).labels[GENERATION_LABEL]
    host.start_background_service(lane_build(build), WEB, USE, [], generation)
    host.prove_control_roles(WEB)


# Fetched while the installed site still serves.
def fetch(host: ContainerHost) -> None:
    for image in (OVERLAY_IMAGE, TRAEFIK_IMAGE, DATABASE_IMAGE):
        host.images.ensure(image)


def lane_build(build: str) -> LaneBuild:
    return LaneBuild(product=PRODUCT, lane=LANE, build=build, settings_revision=CONTROL.settings_revision, run=CONTROL.run_for(LANE))


# The update before the adoption covers what every later release updates.
def addons_to_update(installed: str) -> str:
    read = [sys.executable, "-c", READ_ADDON_SCOPE, ODOO.addon_paths, installed]
    found: dict[str, list[str]] = json.loads(subprocess.run(read, capture_output=True, check=True, text=True).stdout)  # noqa: S603
    if found["missing"]:
        print(f"The requested build is missing installed addons: {', '.join(found['missing'])}.", file=sys.stderr)  # noqa: T201
        sys.exit(os.EX_DATAERR)
    return ",".join(updated_modules(PRODUCT, tuple(found["updates"])))


def main() -> None:
    if sys.argv[1:2] == ["addons"]:
        print(addons_to_update(sys.argv[2]))  # noqa: T201 The update reads the names.
        return
    host = control_guest()
    try:
        match sys.argv[1:]:
            case ["fetch"]:
                fetch(host)
            case ["clear"]:
                clear(host)
            case ["copy", port, build, hostname, database, web]:
                host.control_roles = ControlRoles.model_validate_json(sys.stdin.read())
                adopt(host, TraefikProxy.on_control(host, int(port)), InstalledSite(build, hostname, database, web))
            case ["open", build]:
                host.control_roles = ControlRoles.model_validate_json(sys.stdin.read())
                open_roles(host, build)
            case _:
                sys.exit("Supply fetch, copy, open or clear with its arguments.")
    finally:
        host.close()


if __name__ == "__main__":
    main()
