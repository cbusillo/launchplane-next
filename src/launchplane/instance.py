import os
import re
import secrets
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, Protocol

from pydantic import BaseModel, Field

from launchplane.sizing import Limit
from launchplane.test_settings import TestEndpoint

LANE_NETWORK: Final = "launchplane-lanes"
LANE_DOMAIN: Final = "test"
DNS_NAME: Final = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.ASCII | re.IGNORECASE)
WebAlias = Annotated[
    str, Field(max_length=253, pattern=re.compile(r"^(?!.*\.test$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z"))
]
BACK_SOON: Final = "launchplane-back-soon"
DEFAULT_HTTP_PORT: Final = 80
DEFAULT_EVENTS_PORT: Final = 8072
PREVIEW: Final = re.compile(r"preview-([1-9][0-9]*)")
SITE_LANE_VARIABLE: Final = "PLATFORM_INSTANCE"
# The shared base image puts it in the version Odoo shows, and counts anything but a full commit as an error.
RELEASE_COMMIT_VARIABLE: Final = "ODOO_RELEASE_COMMIT"
LAUNCHPLANE_ORIGIN_VARIABLE: Final = "LAUNCHPLANE_ORIGIN"


def is_routine_lane(lane: str) -> bool:
    return lane == "testing" or PREVIEW.fullmatch(lane) is not None


def site_lane(lane: str) -> str:
    return {"production": "prod", "testing": "testing"}.get(lane, "preview")


def is_test_copy() -> bool:
    return os.environ.get(SITE_LANE_VARIABLE) in ("testing", "preview")


# The kind of key a seat uses on a copy. A live site asks for another kind, so it never takes one of these.
TEST_KEY: Final = "launchplane-copy"
TEST_COPY_ONLY: Final = "This is a test copy. It can't look at or change a site."


def events_port_for(http_port: int) -> int:
    return DEFAULT_EVENTS_PORT + int(http_port == DEFAULT_EVENTS_PORT)


BOT_STATE: Final = "/var/lib/discord-blue"
ODOO_PRIVATE_FILES: Final = "/run/launchplane-secrets"
BOT_SETTINGS_NAME: Final = r"[a-z0-9][a-z0-9-]{0,30}"
INITIAL_BOT_SETTINGS: Final = "initial"


def bot_testing_volume(product: str) -> str:
    return f"launchplane-testing-state-{product}"


def production_bot_volume(product: str) -> str:
    return f"launchplane-production-state-{product}"


class InstanceState(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    RESTARTING = "restarting"
    STOPPED = "stopped"


class Mount(BaseModel, frozen=True):
    source: str
    path: str
    read_only: bool = Field(default=False, exclude_if=lambda read_only: not read_only)


def odoo_private_mount(container: str) -> Mount:
    return Mount(source=f"{container}-private", path=ODOO_PRIVATE_FILES, read_only=True)


# No answer: the question was put and what came back cannot be used. Never taken for nothing there.
class Unread(BaseModel, frozen=True):
    asked: str
    why: str

    def __str__(self) -> str:
        return f"{self.asked} could not be read: {self.why}"


# More than one thing where the question has room for one. No one of them is taken for the answer.
@dataclass(frozen=True)
class Conflicting[Seen]:
    asked: str
    seen: tuple[Seen, ...]

    def __str__(self) -> str:
        return f"{self.asked} has {len(self.seen)} answers where it must have one: {'; '.join(map(str, self.seen))}"


type Answered[Value] = Value | Unread | Conflicting[Value]
# The generation that made a part, where one did. A stamp that is not a generation is unread.
type Stamp = Answered[str]


class RunningInstance(BaseModel, frozen=True):
    product: str
    lane: str | None
    build: str | None
    container: str
    state: InstanceState
    networks: tuple[str, ...]
    data_set: str | None = None
    mounts: tuple[Mount, ...] = ()
    generation: Stamp | None = None
    # The image it runs, where its build names a digest and the host has another image for that digest, or none.
    other_image: str | None = None
    settings_revision: str | None = None
    # The build run once to update a copy of the lane's data. It is no web part: it answers nobody and is sent nobody.
    is_update: bool = False
    size_mark: str | None = Field(default=None, exclude=True)
    events: bool = Field(default=False, exclude=True)

    @property
    def recovery_key(self) -> str:
        return f"{self.container} {self.generation} {self.data_set} {self.build} {self.settings_revision}"


class RunningBackgroundService(BaseModel, frozen=True):
    product: str
    lane: str | None
    build: str | None
    container: str
    state: InstanceState
    networks: tuple[str, ...]
    running_for_seconds: float | None
    instance: str | None
    mounts: tuple[Mount, ...] = ()
    data_set: str | None = None
    generation: Stamp | None = None


class HostNetwork(BaseModel, frozen=True):
    name: str
    is_quiet: bool


class DataSetDatabase(BaseModel, frozen=True):
    container: str
    state: InstanceState
    networks: tuple[str, ...]
    # Asked only of a running server; while nothing was asked it is unknown, never no.
    accepts_connections: bool | None = None
    mounts: tuple[Mount, ...] = ()
    exit_code: int | None = None
    image: str | None = None
    # Read only of a stopped server, which a release may replace.
    has_file_room: bool = Field(default=True, exclude=True)
    limit: Limit = Field(default=Limit(0, 0), exclude=True)
    # Asked only of a server that accepts connections. A list that was read and is empty is ().
    unheld_logins: Answered[tuple[str, ...]] | None = None

    @property
    def orphaned_logins(self) -> tuple[str, ...]:
        if self.state == InstanceState.RUNNING and self.accepts_connections and isinstance(self.unheld_logins, tuple):
            return self.unheld_logins
        return ()


class FirstStartState(StrEnum):
    SETTING_UP = "setting up"
    IN_USE = "in use"
    COMMITTED = "committed"
    SET_ASIDE = "set aside"


class DataSet(BaseModel, frozen=True):
    product: str
    lane: str | None
    data_set: str
    networks: tuple[HostNetwork, ...]
    volumes: tuple[str, ...]
    databases: tuple[DataSetDatabase, ...]
    files: tuple[str, ...] = ()
    # Stamped on the first part of it that is made: its network, or the volumes of a copy.
    generation: Stamp | None = None
    other_generations: tuple[str | None, ...] = Field(default=(), exclude=True)
    unstamped_volumes: dict[str, datetime | None] = Field(default_factory=dict, exclude=True)
    initializer: str | None = None
    first_start_generation: str | None = None
    set_aside: str | None = None
    unfinished: bool = Field(default=False, exclude=True)
    copy_of: str | None = None
    release_copy: bool = Field(default=False, exclude=True)
    storage_ready: bool = False
    storage_error: str | None = None
    overlay_state: str | None = Field(default=None, exclude=True)
    testing_copy: bool = Field(default=False, exclude=True)
    live_backup_at: datetime | None = Field(default=None, exclude=True)

    commit_seen: bool | Unread | None = None

    @property
    def release_copy_of(self) -> str | None:
        return self.copy_of if self.release_copy else None

    @property
    def writers_stopped(self) -> bool:
        return not self.initializer and all(database.state == InstanceState.STOPPED for database in self.databases)

    @property
    def overlay_offline(self) -> bool:
        return not self.storage_error and self.overlay_state not in ("mounted", "sealed")

    def is_offline_release_copy(self, source: str | None) -> bool:
        return bool(
            source
            and self.release_copy
            and self.copy_of == source
            and self.writers_stopped
            and not self.other_generations
            and self.overlay_offline
        )

    def first_start_state(self, *, selected: bool = False) -> FirstStartState | Unread | None:
        if self.set_aside:
            return FirstStartState.SET_ASIDE
        if self.first_start_generation is None:
            return None
        if isinstance(self.commit_seen, Unread):
            return self.commit_seen
        if self.commit_seen:
            return FirstStartState.COMMITTED
        return FirstStartState.IN_USE if selected else FirstStartState.SETTING_UP

    @property
    def is_whole_copy(self) -> bool:
        return self.copy_of is not None and self.storage_ready


@dataclass(frozen=True)
class OdooJobs:
    lane: Literal["testing", "production"]
    endpoints: tuple[TestEndpoint, ...] = ()
    settings: Mapping[str, str] = field(default_factory=dict[str, str])


# How a kind starts its web part, where the build does not say. The files of its data set are mounted at `files`.
@dataclass(frozen=True)
class Run:
    command: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict[str, str])
    user: str | None = None
    files: str | None = None
    jobs: OdooJobs | None = None
    testing_web_endpoints: tuple[TestEndpoint, ...] = ()
    limit: Limit | None = None
    size_mark: str | None = None
    bot_settings: str | None = None
    events: bool = False
    odoo_bundle: str | None = None
    odoo_secret_names: tuple[str, ...] = ()
    private_variables: Mapping[str, str] = field(default_factory=dict[str, str])
    background_variables: Mapping[str, str] = field(default_factory=dict[str, str])


# `run` is filled in from the product's description by the call that moves the lane.
class LaneBuild(BaseModel, frozen=True):
    product: str
    lane: str
    build: str
    run: Run = Run()
    published: bool = False
    public_host: str | None = Field(default=None, exclude=True)
    settings_revision: str | None = Field(default=None, exclude=True)


@dataclass(frozen=True)
class DataSetUse:
    data_set: str
    network: str
    database_container: str
    files: str | None = None
    database_address: str | None = None
    release_copy_of: str | None = None


# What the gate has decided for a generation, and the only thing it is told apart by from then on.
class Verdict(StrEnum):
    COMMITTED = "committed"
    ABANDONED = "abandoned"
    NONE = "none"


class RouteStatus(StrEnum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    WARNING = "warning"


@dataclass(frozen=True)
class LoadedRoute:
    container: str
    status: RouteStatus
    # Which of the proxy's routers it is: what tells two for one web address apart, and nothing else.
    router: str = field(default="", compare=False)
    port: int = DEFAULT_HTTP_PORT
    events: bool = False
    private: bool = False
    # The status of the lane's bridge router on its own port, where one is loaded.
    bridge: RouteStatus | None = field(default=None, compare=False)
    public_host: str | None = None
    alias: str | None = None

    def __str__(self) -> str:
        return f"the router {self.router} to {self.container}, {self.status}"


@dataclass(frozen=True)
class WrittenRoute:
    container: str
    written_at: datetime
    text: str = field(default="", compare=False)
    # The generation and attempt of the edit or switch that installed it, as the file's first line says them.
    by: str = field(default="", compare=False)
    port: int = DEFAULT_HTTP_PORT
    identified: bool = True
    events: bool = False
    private: bool = False
    bridge: tuple[str, ...] = ()
    public_host: str | None = None
    alias: str | None = None


# What the proxy has loaded and what the routes file says are two observations. A file ahead of the proxy is a wait.
@dataclass(frozen=True)
class LaneRoute:
    loaded: LoadedRoute | Conflicting[LoadedRoute] | None
    file: Answered[WrittenRoute] | None
    proxy_runs: bool = True
    back_soon_runs: bool = True

    @property
    def written(self) -> str | None:
        return self.file.container if isinstance(self.file, WrittenRoute) else None

    @property
    def private(self) -> bool:
        return isinstance(self.file, WrittenRoute) and self.file.private

    @property
    def events(self) -> bool:
        return isinstance(self.file, WrittenRoute) and self.file.events

    @property
    def bridge(self) -> tuple[str, ...]:
        return self.file.bridge if isinstance(self.file, WrittenRoute) else ()

    @property
    def public_host(self) -> str | None:
        return self.file.public_host if isinstance(self.file, WrittenRoute) else None

    @property
    def alias(self) -> str | None:
        return self.file.alias if isinstance(self.file, WrittenRoute) else None

    @property
    def installed(self) -> str:
        return self.file.text if isinstance(self.file, WrittenRoute) else ""

    @property
    def installed_by(self) -> str:
        return self.file.by if isinstance(self.file, WrittenRoute) else ""

    # The mark is the lane's own route file, so it reads the same while the proxy is down.
    @property
    def in_maintenance(self) -> bool:
        return self.written == BACK_SOON

    @property
    def back_soon_since(self) -> datetime | None:
        return self.file.written_at if isinstance(self.file, WrittenRoute) and self.in_maintenance else None

    # What visitors get is what the running proxy has loaded, never what the file says.
    @property
    def sends_visitors_to(self) -> str | None:
        if not self.proxy_runs or not isinstance(self.loaded, LoadedRoute) or self.loaded.status != RouteStatus.ENABLED:
            return None
        return self.loaded.container

    # Every container the routes file or a loaded router names, so each side of a conflict too.
    @property
    def names(self) -> set[str]:
        loaded = self.loaded.seen if isinstance(self.loaded, Conflicting) else (self.loaded,)
        return {each.container for each in (*loaded, self.file) if isinstance(each, LoadedRoute | WrittenRoute)}


@dataclass(frozen=True)
class ProxySeen:
    runs: bool
    back_soon_runs: bool
    written: Mapping[str, WrittenRoute | Unread] = field(default_factory=dict[str, WrittenRoute | Unread])
    loaded: Mapping[str, LoadedRoute | Conflicting[LoadedRoute]] = field(
        default_factory=dict[str, LoadedRoute | Conflicting[LoadedRoute]]
    )

    def route_of(self, web_address: str) -> LaneRoute:
        return LaneRoute(self.loaded.get(web_address), self.written.get(web_address), self.runs, self.back_soon_runs)

    def enabled_routes(self) -> Iterator[tuple[str, LoadedRoute]]:
        for name, route in self.loaded.items():
            if isinstance(route, LoadedRoute) and route.status == RouteStatus.ENABLED:
                yield name, route

    def sends_visitors_to(self) -> dict[str, str]:
        return {name: route.container for name, route in self.enabled_routes()}

    def lanes_by_public_host(self) -> dict[str, tuple[str, str]]:
        named = ((self.route_of(address).public_host, lane_at_address(address)) for address in self.written)
        return {host: lane for host, lane in named if host and lane}


def web_address_of(product: str, lane: str) -> str:
    return f"{lane}.{product}.{LANE_DOMAIN}"


def lane_at_address(address: str) -> tuple[str, str] | None:
    labels = address.split(".")
    if len(labels) == 3 and labels[2] == LANE_DOMAIN and labels[0] and labels[1]:
        return labels[1], labels[0]
    return None


@dataclass(frozen=True)
class OnHost:
    instances: list[RunningInstance]
    background_services: list[RunningBackgroundService]
    data_sets: list[DataSet]
    networks: list[HostNetwork] = field(default_factory=list[HostNetwork])


class PageState(StrEnum):
    DOWN = "not answering"
    WRONG = "wrong page"
    REDIRECTED = "redirected"
    NO_HEADER = "missing instance header"
    UNCOMPARED = "candidate page unread"
    UNREAD = "not yet confirmed"
    NOT_CHECKED = "not checked yet"


@dataclass(frozen=True)
class PageFailure:
    state: PageState
    why: str
    responding_container: str | None = None

    @property
    def unconfirmed(self) -> bool:
        return self.state in (PageState.NO_HEADER, PageState.UNCOMPARED, PageState.UNREAD, PageState.NOT_CHECKED)

    @property
    def answers(self) -> bool | None:
        return None if self.state in (PageState.UNREAD, PageState.NOT_CHECKED) else self.state is not PageState.DOWN


# A plain website Launchplane did not start, which the lane's staged route already serves. It keeps running through its
# takeover, so the route can go back to it. `route` is the route file the Client's review was made on.
class OldSite(BaseModel, extra="forbid", frozen=True):
    container: str
    port: int
    route: str


@dataclass(frozen=True)
class LaneReading:
    product: str
    lane: str
    route: LaneRoute
    instances: tuple[RunningInstance, ...] = ()
    background_services: tuple[RunningBackgroundService, ...] = ()
    data_sets: tuple[DataSet, ...] = ()
    network_quiet: Mapping[str, bool] = field(default_factory=dict[str, bool])
    web_address_failure: PageFailure | None = None

    def keeps_data(self, item: DataSet) -> bool:
        if item.set_aside:
            return True
        source = self.data_set(item.copy_of) if self.lane == "production" and item.copy_of else None
        return bool(source and source.set_aside and item.is_offline_release_copy(source.data_set))

    def is_unopened(self, generation: str | None = None, old_site: OldSite | None = None) -> bool:
        return (
            self.route.names == ({old_site.container} if old_site else set())
            and not isinstance(self.route.file, Unread)
            and all(
                generation is not None and part.generation == generation for part in (*self.instances, *self.background_services)
            )
            and all(
                (generation is not None and data.generation == generation)
                or (
                    self.keeps_data(data)
                    and data.overlay_offline
                    and (data.writers_stopped or (data.first_start_generation and not data.initializer))
                )
                for data in self.data_sets
            )
        )

    @property
    def web_address(self) -> str:
        return web_address_of(self.product, self.lane)

    @property
    def active(self) -> RunningInstance | None:
        return next((instance for instance in self.instances if instance.container == self.route.sends_visitors_to), None)

    @property
    def databases(self) -> list[DataSetDatabase]:
        return [
            database
            for found in self.data_sets
            if found.first_start_state() is not FirstStartState.SET_ASIDE
            for database in found.databases
        ]

    @property
    def in_maintenance(self) -> bool:
        if not (self.route.in_maintenance and self.route.sends_visitors_to == BACK_SOON and self.route.back_soon_runs):
            return False
        if any(part.state != InstanceState.STOPPED for part in self.background_services):
            return False
        generation = self.route.installed_by.partition(" ")[0]
        clones = {
            pair.data_set
            for pair in self.data_sets
            if generation
            and pair.generation == generation
            and pair.is_whole_copy
            and pair.copy_of != pair.data_set
            and self.data_set(pair.copy_of)
        }
        original = [pair for pair in self.data_sets if pair.data_set not in clones]
        if any(not pair.writers_stopped for pair in original):
            return False
        networks = {network.name for pair in original for network in pair.networks}
        volumes = {volume for pair in original for volume in (*pair.volumes, *pair.files)}

        def isolated(part: RunningInstance | DataSetDatabase) -> bool:
            return networks.isdisjoint(part.networks) and volumes.isdisjoint(mount.source for mount in part.mounts)

        return all(
            part.state == InstanceState.STOPPED or (part.data_set in clones and part.generation == generation and isolated(part))
            for part in self.instances
        ) and all(
            not pair.initializer and all(db.state == InstanceState.STOPPED or isolated(db) for db in pair.databases)
            for pair in self.data_sets
            if pair.data_set in clones
        )

    @property
    def maintenance_since(self) -> datetime | None:
        return self.route.back_soon_since if self.in_maintenance else None

    def data_set(self, name: str | None) -> DataSet | None:
        return next((found for found in self.data_sets if found.data_set == name), None)

    def made_by(self, generation: str) -> set[str]:
        return {part.container for part in (*self.instances, *self.background_services) if part.generation == generation}


class PartOfLane(Protocol):
    @property
    def product(self) -> str: ...
    @property
    def lane(self) -> str | None: ...


@dataclass(frozen=True)
class Reading:
    read_at: datetime
    proxy: ProxySeen
    # Absent when only the routes were asked for.
    on_host: OnHost | None = None
    web_address_failures: Mapping[str, PageFailure | None] = field(default_factory=dict[str, PageFailure | None])

    @property
    def parts(self) -> OnHost:
        if self.on_host is None:
            raise ValueError("Only the routes were read, and the parts of a lane were asked of that reading.")
        return self.on_host

    def lanes(self) -> list[tuple[str, str]]:
        parts: list[PartOfLane] = [*self.parts.instances, *self.parts.background_services, *self.parts.data_sets]
        found: set[tuple[str, str]] = set()
        for part in parts:
            lane = part.lane
            if lane is not None:
                found.add((part.product, lane))
        for address in self.proxy.written.keys() | self.proxy.loaded.keys():
            if route := lane_at_address(address):
                found.add(route)
        return sorted(found)

    def lane(self, product: str, lane: str) -> LaneReading:
        def of_lane[Part: PartOfLane](parts: list[Part]) -> tuple[Part, ...]:
            return tuple(part for part in parts if (part.product, part.lane) == (product, lane))

        return LaneReading(
            product,
            lane,
            self.proxy.route_of(web_address_of(product, lane)),
            of_lane(self.parts.instances),
            of_lane(self.parts.background_services),
            of_lane(self.parts.data_sets),
            {network.name: network.is_quiet for network in self.parts.networks},
            self.web_address_failures.get(web_address_of(product, lane)),
        )


def new_container_name(target: LaneBuild) -> str:
    return f"{target.product}-{target.lane}-{secrets.token_hex(6)}"


def live_network(web: str) -> str:
    return f"{web}-live"


def data_network_name(data_set: str) -> str:
    return f"launchplane-data-{data_set}"


def held_network(data_set: str) -> str:
    return f"launchplane-held-{data_set}"


def data_volume_name(data_set: str, files: bool) -> str:
    return f"launchplane-data-{data_set}-{'files' if files else 'database'}"


def new_data_set_name() -> str:
    return secrets.token_hex(6)


# A number no release has had before, also when Launchplane's own record is lost: it is made from the time and from chance,
# never counted up from what the record or the host holds.
def new_generation() -> str:
    return str(uuid.uuid7())


def is_generation(text: str) -> bool:
    try:
        return str(uuid.UUID(text)) == text
    except ValueError:
        return False


def new_password() -> str:
    return secrets.token_urlsafe(32)


def background_service_container_of(instance_container: str) -> str:
    return f"{instance_container}-background-service"
