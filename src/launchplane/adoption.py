from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from typing import Annotated, Final

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, TypeAdapter

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import LaneReading, WrittenRoute, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.legacy_import import CheckedCapture
from launchplane.proxy import TraefikProxy, written_route_from_file
from launchplane.public_check import lane_public_host

type Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type ContainerId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]

OBJECT: Final = TypeAdapter(dict[str, object])


class LegacyPart(BaseModel, extra="forbid", frozen=True):
    container: ContainerId
    fingerprint: Digest
    started: AwareDatetime
    stopped: AwareDatetime


class AdoptionSource(BaseModel, extra="forbid", frozen=True):
    product: Slug
    build: str
    settings: str
    address: str
    project: Slug
    database: ContainerId
    web: ContainerId
    jobs: tuple[ContainerId, ...] = ()
    route: str


class Adoption(BaseModel, extra="forbid", frozen=True):
    product: Slug
    build: str
    settings: str
    address: str
    docker_host: str = Field(min_length=1)
    capture: CheckedCapture
    project: Slug
    database: LegacyPart
    web: LegacyPart
    jobs: tuple[LegacyPart, ...] = ()
    web_name: Slug
    port: int = Field(ge=1, le=65535)
    events: bool = False
    maintenance: Digest

    @property
    def parts(self) -> tuple[LegacyPart, ...]:
        return self.database, self.web, *self.jobs

    @property
    def stage(self) -> str:
        return f"adopt-{self.product}"


def digest(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def observe_part(
    inspect: Callable[[str], object], container: str, project: str, returning: LegacyPart | None = None
) -> tuple[LegacyPart, str, str]:
    row = OBJECT.validate_python(inspect(container))
    config = OBJECT.validate_python(row.get("Config"))
    labels = OBJECT.validate_python(config.get("Labels"))
    state = OBJECT.validate_python(row.get("State"))
    host = OBJECT.validate_python(row.get("HostConfig"))
    restart = OBJECT.validate_python(host.get("RestartPolicy"))
    if (
        row.get("Id") != container
        or labels.get("com.docker.compose.project") != project
        or "com.docker.swarm.service.id" in labels
        or "launchplane.product" in labels
        or restart.get("Name") not in ("", "no")
    ):
        raise ContainerHostRefused("The named legacy writer is no longer stopped and fenced.")
    fingerprint = digest([config, host, row.get("Mounts"), row.get("Image")])
    image, found_name = row.get("Image"), row.get("Name")
    if not isinstance(image, str) or not isinstance(found_name, str):
        raise ContainerHostRefused("Docker could not identify a legacy container.")
    name = found_name.removeprefix("/")
    if returning is not None and state.get("Status") == "running" and fingerprint == returning.fingerprint:
        return returning, image, name
    if state.get("Status") != "exited":
        raise ContainerHostRefused("The named legacy writer is no longer stopped and fenced.")
    return (
        LegacyPart.model_validate(
            {
                "container": container,
                "fingerprint": fingerprint,
                "started": state.get("StartedAt"),
                "stopped": state.get("FinishedAt"),
            }
        ),
        image,
        name,
    )


def check_source(host: ContainerHost, proof: Adoption, returning: tuple[str, ...] = ()) -> None:
    summary = OBJECT.validate_python(host.system_information())
    if summary.get("ID") != proof.docker_host:
        raise ContainerHostRefused("The Docker host changed since the live pair was staged.")
    filters: dict[str, str | list[str] | bool] = {"label": f"com.docker.compose.project={proof.project}"}
    containers = host.client.containers.list(all=True, filters=filters)
    if {container.id for container in containers} != {part.container for part in proof.parts}:
        raise ContainerHostRefused("The legacy writer group changed since the live pair was staged.")
    for part in proof.parts:
        observed, image, name = observe_part(
            host.describe, part.container, proof.project, part if part.container in returning else None
        )
        if part != observed or observed.stopped >= proof.capture.capture:
            raise ContainerHostRefused("The stopped legacy writer changed after the final capture.")
        if part == proof.web and (
            name != proof.web_name or proof.build not in (host.client.images.get(image).attrs.get("RepoDigests") or ())
        ):
            raise ContainerHostRefused("The verified image is no longer the one the legacy site ran.")


def check_maintenance(lane: LaneReading, proof: Adoption) -> None:
    route = lane.route
    if (
        not route.in_maintenance
        or not is_loaded_as_written(route)
        or not route.back_soon_runs
        or route.public_host != lane_public_host(proof.address)
        or digest(route.installed) != proof.maintenance
    ):
        raise ContainerHostRefused("The legacy site's maintenance route changed since the live pair was staged.")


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
            proof.capture.registration,
            proof.build,
            proof.address,
            proof.settings,
        ):
            raise ContainerHostRefused("The staged live pair belongs to another product, build, address or settings revision.")
        if proof.capture.capture > datetime.now(UTC):
            raise ContainerHostRefused("The final checked capture has a future timestamp.")
        if lane.instances or lane.background_services or lane.data_sets:
            raise ContainerHostRefused("Production already has managed instances or data.")
        check_maintenance(lane, proof)
        check_source(host, proof)
    except ValueError as error:
        raise ContainerHostRefused("The staged live adoption proof is invalid.") from error
    return proof


def record_adoption(host: ContainerHost, source: AdoptionSource, capture: CheckedCapture) -> Adoption:
    web_address = web_address_of(source.product, "production")
    route = written_route_from_file(source.route, web_address, datetime.now(UTC))
    maintenance = TraefikProxy(host).read().route_of(web_address)
    database, _, _ = observe_part(host.describe, source.database, source.project)
    web, _, web_name = observe_part(host.describe, source.web, source.project)
    if (
        len({source.database, source.web, *source.jobs}) != 2 + len(source.jobs)
        or not isinstance(route, WrittenRoute)
        or route.container != web_name
        or route.public_host != lane_public_host(source.address)
        or route.private
        or route.bridge
    ):
        raise ContainerHostRefused("The saved route does not return this site's address to the named legacy writer.")
    docker_host = OBJECT.validate_python(host.system_information()).get("ID")
    if not isinstance(docker_host, str) or not docker_host:
        raise ContainerHostRefused("Docker did not identify the source host.")
    proof = Adoption(
        product=source.product,
        build=source.build,
        settings=source.settings,
        address=source.address,
        docker_host=docker_host,
        capture=capture,
        project=source.project,
        database=database,
        web=web,
        jobs=tuple(observe_part(host.describe, job, source.project)[0] for job in source.jobs),
        web_name=web_name,
        port=route.port,
        events=route.events,
        maintenance=digest(maintenance.installed),
    )
    check_maintenance(LaneReading(source.product, "production", maintenance), proof)
    check_source(host, proof)
    return proof
