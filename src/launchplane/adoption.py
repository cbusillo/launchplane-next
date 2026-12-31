from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from pathlib import PurePosixPath
from time import monotonic
from typing import Annotated, Final
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit

from docker.errors import NotFound
from docker.models.containers import Container
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, TypeAdapter

from launchplane.container_host import ContainerHost
from launchplane.data_set import variable_value
from launchplane.docker_answers import PRODUCT_LABEL, ContainerHostRefused, attempting
from launchplane.instance import LaneReading, OldSite, WrittenRoute, new_generation
from launchplane.judge import is_loaded_as_written
from launchplane.legacy_load import StoppedPair, copy_serving_pair, fence_loader, load_stopped_pair
from launchplane.public_check import lane_public_host

type Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type ContainerId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]

OBJECT: Final = TypeAdapter(dict[str, object])
ROWS: Final = TypeAdapter(list[dict[str, object]])
ENVIRONMENT: Final = TypeAdapter(list[str])
# In the query of a PostgreSQL address, these win over what the address itself says.
REDIRECTS: Final = frozenset({"dbname", "host", "hostaddr", "port", "service"})
SWARM_SERVICE_LABEL: Final = "com.docker.swarm.service.name"
COMPOSE_PROJECT_LABEL: Final = "com.docker.compose.project"


class RestartPolicy(BaseModel, extra="forbid", frozen=True):
    name: str
    retries: int = Field(ge=0)


class LegacyPart(BaseModel, extra="forbid", frozen=True):
    container: ContainerId
    fingerprint: Digest
    started: AwareDatetime
    restart: RestartPolicy


class LegacyGroup(BaseModel, extra="forbid", frozen=True):
    project: Slug
    database: ContainerId
    web: ContainerId
    jobs: tuple[ContainerId, ...] = ()

    @property
    def containers(self) -> tuple[str, ...]:
        return self.database, self.web, *self.jobs


class AdoptionProfile(BaseModel, extra="forbid", frozen=True):
    serving: LegacyGroup


class Adoption(BaseModel, extra="forbid", frozen=True):
    product: Slug
    registration: int = Field(gt=0)
    build: str
    settings: str
    address: str
    docker_host: str = Field(min_length=1)
    destination: Digest
    project: Slug
    database: LegacyPart
    web: LegacyPart
    jobs: tuple[LegacyPart, ...] = ()
    web_name: Slug
    port: int = Field(ge=1, le=65535)
    events: bool = False
    keeps_files: bool = Field(default=True, exclude_if=lambda keeps: keeps)
    route: Digest
    rehearsed_at: AwareDatetime
    pause_seconds: float = Field(gt=0, allow_inf_nan=False)

    @property
    def parts(self) -> tuple[LegacyPart, ...]:
        return (self.database, self.web, *self.jobs)

    @property
    def stage(self) -> str:
        return f"adopt-{self.product}"


# A Swarm service keeps its name while its containers are replaced, so a route names the service.
def serving_container(host: ContainerHost, name: str) -> Container:
    with suppress(NotFound):
        found = host.client.containers.get(name)
        if found.name == name:
            if service := found.labels.get(SWARM_SERVICE_LABEL):
                reason = f"Name the Swarm service {service} instead of its container."
                raise ContainerHostRefused(reason)
            return found
    running = host.client.containers.list(filters={"label": f"{SWARM_SERVICE_LABEL}={name}"})
    if len(running) != 1:
        reason = f"{name} must be one container on this host, or a Swarm service that runs one here."
        raise ContainerHostRefused(reason)
    return running[0]


def writable_paths(mounts: list[dict[str, object]]) -> str:
    return ", ".join(f"{mount['Destination']}" for mount in mounts if mount["RW"])


def refuse_kept_files(rows: list[dict[str, object]]) -> None:
    if kept := writable_paths([mount for row in rows for mount in ROWS.validate_python(row["Mounts"])]):
        reason = f"The old site keeps files in {kept}, and only its database moves. Move what it needs out of them first."
        raise ContainerHostRefused(reason)


def read_old_site(host: ContainerHost, lane: LaneReading, build: str) -> OldSite | None:
    file = lane.route.file
    if (
        not isinstance(file, WrittenRoute)
        or lane.route.in_maintenance
        or any(part.container == file.container for part in lane.instances)
    ):
        return None
    name, reason = file.container, ""
    with attempting(f"Reading the old site {name}", host.address):
        web = serving_container(host, name)
        kept = writable_paths(web.attrs["Mounts"])
        if not is_loaded_as_written(lane.route) or file.events or file.private:
            reason = f"The staged route to {name} is not the plain website route the proxy serves."
        elif web.status != "running" or PRODUCT_LABEL in web.labels:
            reason = f"{name} is not a running site that Launchplane could take over."
        elif kept:
            reason = (
                f"The old site keeps files in {kept}, and a website with no database takes none over. "
                "Move what it needs out of them first."
            )
        elif build not in (host.client.images.get(web.attrs["Image"]).attrs.get("RepoDigests") or ()):
            reason = "Put the build the old site runs on Testing, so the takeover changes only who runs it."
    if reason:
        raise ContainerHostRefused(reason)
    return OldSite(container=name, port=file.port, route=lane.route.installed.rstrip("\n"))


def digest(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_container(host: ContainerHost, container: str) -> dict[str, object]:
    row = OBJECT.validate_python(host.describe(container))
    mounts = ROWS.validate_python(row.get("Mounts") or [])
    row["Mounts"] = [local_source_mount(host, mount) for mount in mounts]
    return row


def local_source_mount(host: ContainerHost, mount: dict[str, object]) -> dict[str, object]:
    if mount.get("Type") != "volume":
        return mount
    volume = mount.get("Name")
    if not isinstance(volume, str):
        raise ContainerHostRefused("Docker did not identify the legacy volume.")
    found = OBJECT.validate_python(host.client.volumes.get(volume).attrs)
    if found.get("Driver") != "local":
        raise ContainerHostRefused("The legacy pair needs a local volume on the assigned Docker host.")
    options = OBJECT.validate_python(found.get("Options") or {})
    if not options:
        return mount
    device, mode = options.get("device"), options.get("o")
    if options.get("type") != "none" or not isinstance(mode, str) or "bind" not in mode.split(","):
        raise ContainerHostRefused("The legacy volume uses storage outside the direct local load.")
    if not isinstance(device, str) or not PurePosixPath(device).is_absolute():
        raise ContainerHostRefused("Docker did not identify the local backing directory of the legacy volume.")
    return mount | {"Source": device}


def observed_part(row: dict[str, object], container: str, project: str) -> LegacyPart:
    config = OBJECT.validate_python(row.get("Config"))
    labels = OBJECT.validate_python(config.get("Labels"))
    state = OBJECT.validate_python(row.get("State"))
    host = OBJECT.validate_python(row.get("HostConfig"))
    restart = OBJECT.validate_python(host.pop("RestartPolicy", None))
    if (
        row.get("Id") != container
        or labels.get(COMPOSE_PROJECT_LABEL) != project
        or "com.docker.swarm.service.id" in labels
        or "launchplane.product" in labels
    ):
        raise ContainerHostRefused("Docker no longer identifies the accepted legacy container.")
    mounts = sorted(ROWS.validate_python(row.get("Mounts") or []), key=lambda each: str(each.get("Destination", "")))
    return LegacyPart.model_validate(
        {
            "container": container,
            "fingerprint": digest([config, host, mounts, row.get("Image")]),
            "started": state.get("StartedAt"),
            "restart": {"name": restart.get("Name") or "no", "retries": restart.get("MaximumRetryCount", 0)},
        }
    )


def project_parts(host: ContainerHost, project: str, docker_host: str) -> set[str]:
    summary = OBJECT.validate_python(host.system_information())
    if not docker_host or summary.get("ID") != docker_host:
        raise ContainerHostRefused("The Docker host changed since the site was rehearsed.")
    filters: dict[str, str | list[str] | bool] = {"label": f"{COMPOSE_PROJECT_LABEL}={project}"}
    return {identity for container in host.client.containers.list(all=True, filters=filters) if (identity := container.id)}


def source_parts(
    host: ContainerHost, proof: Adoption, *, paused: bool = False, returning: tuple[str, ...] = ()
) -> dict[str, dict[str, object]]:
    with attempting("Reading the accepted legacy writer group", host.address):
        if project_parts(host, proof.project, proof.docker_host) != {part.container for part in proof.parts}:
            raise ContainerHostRefused("The legacy writer group changed since the site was rehearsed.")
        result: dict[str, dict[str, object]] = {}
        for part in proof.parts:
            row = read_container(host, part.container)
            actual = observed_part(row, part.container, proof.project)
            state = OBJECT.validate_python(row.get("State"))
            if (actual.started != part.started and part.container not in returning) or actual.fingerprint != part.fingerprint:
                raise ContainerHostRefused("A legacy container restarted or changed after the adoption was reviewed.")
            expected = (part.restart.name, "no") if paused else (part.restart.name,)
            if actual.restart.name not in expected or state.get("Status") not in ("running", "exited"):
                raise ContainerHostRefused("The accepted legacy container changed state or restart policy.")
            result[part.container] = row
        web = result[proof.web.container]
        image = web.get("Image")
        if (
            web.get("Name") != f"/{proof.web_name}"
            or not isinstance(image, str)
            or proof.build not in (host.client.images.get(image).attrs.get("RepoDigests") or ())
        ):
            raise ContainerHostRefused("The verified image is no longer the one the legacy site ran.")
    return result


def environment(row: dict[str, object]) -> list[str]:
    config = OBJECT.validate_python(row.get("Config"))
    return ENVIRONMENT.validate_python(config.get("Env") or [])


def backing_path(row: dict[str, object], path: PurePosixPath) -> PurePosixPath:
    mounts = ROWS.validate_python(row.get("Mounts"))
    found: list[tuple[PurePosixPath, PurePosixPath]] = []
    for mount in mounts:
        source, destination = mount.get("Source"), mount.get("Destination")
        if not isinstance(source, str) or not isinstance(destination, str) or mount.get("Type") not in ("bind", "volume"):
            continue
        inside = PurePosixPath(destination)
        if inside.is_absolute() and path.is_relative_to(inside):
            found.append((inside, PurePosixPath(source) / path.relative_to(inside)))
    if not found or len({part for part, _ in found}) != len(found):
        raise ContainerHostRefused("Docker did not identify the accepted legacy data mount.")
    chosen = max(found, key=lambda binding: len(binding[0].parts))[1]
    if not chosen.is_absolute() or chosen == PurePosixPath("/") or ".." in chosen.parts:
        raise ContainerHostRefused("The legacy source requires an absolute, local data mount path without parent traversal.")
    return chosen


def stopped_pair(parts: dict[str, dict[str, object]], proof: Adoption) -> StoppedPair:
    for part in proof.parts:
        row = parts[part.container]
        restart = observed_part(row, part.container, proof.project).restart
        if restart.name != "no" or OBJECT.validate_python(row.get("State")).get("Status") != "exited":
            raise ContainerHostRefused("A legacy writer could still run. No data was loaded.")
    return accepted_layout(parts, proof)


def accepted_layout(parts: dict[str, dict[str, object]], proof: Adoption) -> StoppedPair:
    return source_layout(parts[proof.database.container], parts[proof.web.container], keeps_files=proof.keeps_files)


def old_address(web: dict[str, object]) -> SplitResult:
    address = urlsplit(variable_value(environment(web), "DATABASE_URL") or "")
    redirected = REDIRECTS & parse_qs(address.query, keep_blank_values=True).keys()
    if address.scheme not in ("postgres", "postgresql") or redirected or not address.path.removeprefix("/"):
        unnamed = "The old site's DATABASE_URL does not name its database as postgresql://USER:PASSWORD@SERVER/DATABASE."
        raise ContainerHostRefused(unnamed)
    return address


def networks_of(row: dict[str, object]) -> dict[str, object]:
    return OBJECT.validate_python(OBJECT.validate_python(row.get("NetworkSettings")).get("Networks") or {})


def check_old_address(web: dict[str, object], database: dict[str, object]) -> None:
    shared = networks_of(web).keys() & networks_of(database).keys()
    networks = [OBJECT.validate_python(network) for name, network in networks_of(database).items() if name in shared]
    aliases = [alias for network in networks for alias in ENVIRONMENT.validate_python(network.get("Aliases") or [])]
    if not shared or old_address(web).hostname not in (str(database.get("Name")).removeprefix("/"), *aliases):
        elsewhere = "The old site's DATABASE_URL leads to another server than the database container the profile names."
        raise ContainerHostRefused(elsewhere)


def source_layout(database: dict[str, object], web: dict[str, object], *, keeps_files: bool) -> StoppedPair:
    env, web_env = environment(database), environment(web)
    home = variable_value(env, "PGDATA")
    login = variable_value(env, "POSTGRES_USER") or "postgres"
    if keeps_files:
        name = variable_value(web_env, "ODOO_DB_NAME") or variable_value(env, "POSTGRES_DB") or login
    else:
        name = unquote(old_address(web).path.removeprefix("/"))
    files = variable_value(web_env, "ODOO_DATA_DIR") or "/var/lib/odoo"
    image = database.get("Image")
    if not home or not name or "/" in name or name in (".", "..") or not isinstance(image, str) or not image:
        unidentified = "The legacy database does not identify its cluster, image and filestore."
        raise ContainerHostRefused(unidentified)
    filestore = backing_path(web, PurePosixPath(files) / "filestore" / name) if keeps_files else None
    return StoppedPair(backing_path(database, PurePosixPath(home)), filestore, login, name, image)


def check_serving_route(lane: LaneReading, proof: Adoption) -> None:
    route = lane.route
    if (
        not isinstance(route.file, WrittenRoute)
        or not is_loaded_as_written(route)
        or route.sends_visitors_to != proof.web_name
        or route.public_host != lane_public_host(proof.address)
        or digest(route.installed) != proof.route
    ):
        raise ContainerHostRefused("The serving legacy route changed since the site was rehearsed.")


def check_destination(host: ContainerHost, proof: Adoption) -> None:
    if digest(host.lane_storage().filesystem()) != proof.destination:
        raise ContainerHostRefused("The destination storage changed after the rehearsal. Request a new review.")


def read_adoption(
    host: ContainerHost, lane: LaneReading, *, registration: int, build: str, address: str | None, settings: str
) -> Adoption | None:
    raw = host.lane_storage().overlay("adoption-receipt", f"adopt-{lane.product}", "record")
    if not raw:
        return None
    try:
        proof = Adoption.model_validate_json(raw)
        if (lane.product, registration, build, address, settings) != (
            proof.product,
            proof.registration,
            proof.build,
            proof.address,
            proof.settings,
        ) or proof.rehearsed_at > datetime.now(UTC):
            raise ContainerHostRefused("The rehearsal belongs to another product, source, build, address or settings revision.")
        if lane.instances or lane.background_services or lane.data_sets:
            raise ContainerHostRefused("Production already has managed instances or data.")
        check_serving_route(lane, proof)
        parts = source_parts(host, proof)
        if any(OBJECT.validate_python(parts[part.container].get("State")).get("Status") != "running" for part in proof.parts):
            raise ContainerHostRefused("The legacy site is not fully serving. Its release review cannot open.")
    except ValueError as error:
        raise ContainerHostRefused("The staged live rehearsal proof is invalid.") from error
    return proof


def prepare_rehearsal(
    host: ContainerHost,
    lane: LaneReading,
    *,
    registration: int,
    build: str,
    address: str,
    settings: str,
    image: str,
    keeps_files: bool,
    hold: Callable[[], None],
) -> None:
    storage = host.lane_storage()
    stage = f"adopt-{lane.product}"
    raw = storage.overlay("adoption-profile", stage, "record")
    if not raw:
        return
    destination = digest(storage.filesystem())
    try:
        previous = read_adoption(host, lane, registration=registration, build=build, address=address, settings=settings)
        if previous is not None and previous.destination == destination:
            return
    except ContainerHostRefused:
        if lane.route.in_maintenance or lane.instances or lane.data_sets:
            raise
    name = f"rehearsal-{lane.product}"
    owner = f"{lane.product}/production"
    work = storage.directory(name) / "incoming"
    hold()
    fence_loader(host, work)
    storage.overlay("remove", name, "record", owner)
    profile = AdoptionProfile.model_validate_json(raw)
    group = profile.serving
    route = lane.route
    if (
        not isinstance(route.file, WrittenRoute)
        or not is_loaded_as_written(route)
        or route.in_maintenance
        or route.public_host != lane_public_host(address)
        or lane.instances
        or lane.background_services
        or lane.data_sets
    ):
        needs_route = "The rehearsal needs the serving legacy route."
        raise ContainerHostRefused(needs_route)
    with attempting("Reading the serving site for adoption rehearsal", host.address):
        worker_id = OBJECT.validate_python(host.system_information()).get("ID")
        if not isinstance(worker_id, str) or project_parts(host, group.project, worker_id) != set(group.containers):
            raise ContainerHostRefused("The legacy site is not attached to the host assigned for the rehearsal.")
        parts = {container: read_container(host, container) for container in group.containers}
        if any(OBJECT.validate_python(row.get("State")).get("Status") != "running" for row in parts.values()):
            raise ContainerHostRefused("The original site must keep serving through rehearsal.")
        web = parts[group.web]
        if web.get("Name") != f"/{route.written}" or build not in (
            host.client.images.get(str(web["Image"])).attrs.get("RepoDigests") or ()
        ):
            raise ContainerHostRefused("The visitor route and verified build do not match the legacy site.")
        if not keeps_files:
            refuse_kept_files([parts[container] for container in (group.web, *group.jobs)])
            check_old_address(web, parts[group.database])
    storage.overlay("adoption-reset", name, "record", owner, new_generation())
    try:
        copy = copy_serving_pair(host, source_layout(parts[group.database], web, keeps_files=keeps_files), group.database, work)
        started = monotonic()
        load_stopped_pair(host, copy, image, work, hold=hold)
        seconds = monotonic() - started
    finally:
        hold()
        fence_loader(host, work)
        storage.overlay("remove", name, "record", owner)
    proof = Adoption(
        product=lane.product,
        registration=registration,
        build=build,
        settings=settings,
        address=address,
        docker_host=worker_id,
        destination=destination,
        project=group.project,
        database=observed_part(parts[group.database], group.database, group.project),
        web=observed_part(web, group.web, group.project),
        jobs=tuple(observed_part(parts[job], job, group.project) for job in group.jobs),
        web_name=route.file.container,
        port=route.file.port,
        events=route.file.events,
        keeps_files=keeps_files,
        route=digest(route.installed),
        rehearsed_at=datetime.now(UTC),
        pause_seconds=seconds,
    )
    source_parts(host, proof)
    check_destination(host, proof)
    hold()
    storage.overlay("adoption-stage", stage, "record", proof.model_dump_json())
