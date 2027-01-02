import asyncio
import hmac
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Collection, Generator, Iterable, Iterator, Mapping, Set
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from http import HTTPStatus
from math import ceil
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any, Final, Literal, NamedTuple
from uuid import NAMESPACE_OID, uuid4, uuid5

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.tls import TLSConfig
from docker.types import EndpointConfig, Ulimit
from docker.types import Mount as DockerMount
from pydantic import TypeAdapter, ValidationError
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

from launchplane.backup import BackupFacts, Snapshot
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_roles import BACKGROUND_ROLES, ComposeHealth, ControlRoleName, ControlRoles, control_background_name
from launchplane.data_set import (
    CLIENT_PASSWORD_VARIABLE,
    DATA_PATH,
    DATABASE_ADDRESS,
    DATABASE_NAME,
    FIRST_SET_UP_SCRIPT,
    FIRST_START_COMMITTED,
    READ_INSTALLED_ADDONS,
    READY_COMMAND,
    SET_UP_COMPLETE,
    SET_UP_PATH,
    SET_UP_SCRIPT,
    THROWAWAY_PASSWORD_VARIABLE,
    Ask,
    login_of,
    psql_command,
    server_environment,
    variable_value,
)
from launchplane.docker_answers import (
    BUILD_LABEL,
    COPY_OF_LABEL,
    DATA_SET_LABEL,
    DOCKER_CONTAINER_DETAILS,
    DOCKER_IMAGE_DETAILS,
    DOCKER_NETWORK,
    DOCKER_NETWORK_LIST,
    DOCKER_SYSTEM_TIME,
    DOCKER_VOLUME_LIST,
    EVENTS_LABEL,
    GATEWAY_MODE_OPTION,
    GENERATION_LABEL,
    INSTANCE_LABEL,
    LANE_LABEL,
    NO_PRIVATE_NETWORK,
    ODOO_PRIVATE_VOLUME,
    PART_LABEL,
    PRODUCT_LABEL,
    QUIET_GATEWAY_MODE,
    RELEASE_COPY_LABEL,
    SETTINGS_LABEL,
    UNFINISHED_LABEL,
    CommandResult,
    ContainerHostError,
    ContainerHostRefused,
    DockerContainerDetails,
    DockerContainerSummary,
    DockerVolumeSummary,
    InventoryDeadline,
    Listed,
    NoAnswer,
    Part,
    RollbackAddonsMissing,
    TornRead,
    attempting,
    checked,
    command_by_name,
    command_result,
    container_summaries,
    files_in,
    inventory_time_left,
    is_quiet,
    observing,
    odoo_private_owner,
    on_host_from,
    read_whole,
    running_for,
    sent,
    tar_of,
)
from launchplane.docker_limits import RUN_ONCE_DEADLINE_SECONDS, docker_client
from launchplane.docker_sizing import HostCapacity, charged_while_running, configured_limit, observed_limit
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBackupUnavailable
from launchplane.host_images import HostImages, ImageUnreachable
from launchplane.host_logins import AccessRulesMismatch, HostLogins
from launchplane.host_secrets import SECRET_VARIABLES_LABEL, HostSecrets, logins_held, secrets_of
from launchplane.instance import (
    BOT_SETTINGS_NAME,
    BOT_STATE,
    INITIAL_BOT_SETTINGS,
    LANE_NETWORK,
    LAUNCHPLANE_ORIGIN_VARIABLE,
    ODOO_PRIVATE_FILES,
    PREVIEW,
    RELEASE_COMMIT_VARIABLE,
    SITE_LANE_VARIABLE,
    DataSet,
    DataSetDatabase,
    DataSetUse,
    FirstStartState,
    InstanceState,
    LaneBuild,
    Mount,
    OdooJobs,
    OnHost,
    RunningInstance,
    Unread,
    background_service_container_of,
    bot_testing_volume,
    data_network_name,
    data_volume_name,
    held_network,
    is_routine_lane,
    live_network,
    new_password,
    odoo_private_mount,
    production_bot_volume,
    site_lane,
)
from launchplane.job_egress import (
    EGRESS_OUTSIDE,
    EGRESS_RULES,
    EGRESS_STAMP,
    TRAEFIK_IMAGE,
    DestinationUnavailable,
    command_for,
    egress_name,
    egress_revision,
    readiness_flags,
    routes_for,
)
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import FOUND_EMPTY, JOBS_COMMAND, SERVER
from launchplane.overlay_copy import FolderRead
from launchplane.secret_scan import CONFIG as SCANNER_CONFIG
from launchplane.secret_scan import COPY_CONFIG, COPY_MODULE, COPY_SCANNER, GITLEAKS, LineCounter, SecretScanUnavailable, scan_fields
from launchplane.sizing import DATABASE_OPEN_FILES, MIB, MILLICPU, POSTGRES, SIZE_LABEL, Limit, room_after_reserve, unclaimed
from launchplane.steps import CloneDataSet, Initialize, OverlayStep, ReadOdooUpdate, RestoreDataSet, Update
from launchplane.storage import (
    DATA,
    OVERLAY_IMAGE,
    SCRUB_PATH,
    STORAGE_HELPERS,
    STORAGE_PATHS,
    Storage,
    read_snapshot,
    read_storage_on,
)
from launchplane.telling import NOBODY, Said, Witness
from launchplane.test_settings import TestEndpoint

WRITE_POSITION: Final = re.compile(r"(\S+ \d+)\|(\d+\.\d+)\|(\d+)")
DOCKER_API_VERSION: Final = "1.47"
ADDRESS_CHECKS_AT_ONCE: Final = 4
DATABASE_CHECKS_AT_ONCE: Final = 6
# Docker's client keeps ten connections, and the proxy is read beside these.
DESCRIPTIONS_AT_ONCE: Final = 8
ADDRESS_CHECK_RESERVE_SECONDS: Final = 5
RETIRE_GRACE_SECONDS: Final = 30
BOT_GRACE_SECONDS: Final = 120
TESTING_STATE: Final = "launchplane.testing-state"


# A bot's state volume is bound to its token and server, so a token rotation or another server cannot reuse it.
def state_binding(private: dict[str, str]) -> str:
    return hmac.digest(private["DISCORD_TOKEN"].encode(), private["DISCORD_BLUE_GUILD_ID"].encode(), "sha256").hex()


CONTROL_COMMANDS: Final[Mapping[ControlRoleName, tuple[str, ...]]] = {
    "worker": (SERVER, "lane_worker"),
    "reader": (SERVER, "lane_worker", "--host-operations"),
    "jobs": JOBS_COMMAND,
}
BOT_SETTINGS_LABEL: Final = "launchplane.bot-settings"
BOT_INPUTS: Final = (
    "DISCORD_BLUE_GUILD_ID",
    "DISCORD_BLUE_BOT_CHANNEL_ID",
    "DISCORD_BLUE_SPAWNED_CHANNEL_ID",
    "DISCORD_BLUE_AUTO_JOIN_USER_IDS",
    "DISCORD_TOKEN",
    "AGENT_SESSION_TOKEN",
)
BOT_OPTIONAL_INPUTS: Final = ("DISCORD_BLUE_AGENT_CHANNEL_ID", "DISCORD_BLUE_OPERATOR_ROLE_NAME")
BOT_IDENTITY: Final = {"DISCORD_TOKEN": "Discord identity", "AGENT_SESSION_TOKEN": "agent-session bridge token"}
DATABASE_STOP_GRACE_SECONDS: Final = 60
LOG_TAIL_LINES: Final = 20
DATABASE_DEADLINE_SECONDS: Final = 60
BACKGROUND_SERVICE_DEADLINE_MARGIN_SECONDS: Final = 15
EGRESS_READY_SECONDS: Final = 10
POLL_SECONDS: Final = 0.5
EMPTY_DATABASE: Final = """\
dump() { pg_dump -U postgres --schema-only --restrict-key=LaunchplaneFirstStart "$@"; }
query() { psql -XAt -v ON_ERROR_STOP=1 -U postgres -d "$1" -c "$2"; }
other=$(query postgres "select datname from pg_database where datname not in ('template0','template1','postgres','app')")
[ -z "$other" ] || exit 42
fresh=$(dump --exclude-schema='*' template1)
for db in template1 postgres app; do
    actual=$(dump "$db")
    large=$(query "$db" 'select exists (select from pg_largeobject_metadata)')
    [ "$actual" = "$fresh" ] && [ "$large" = f ] || exit 42
done
"""
type RestartPolicy = Literal["always", "unless-stopped", "on-failure", "no"]
# Docker starts a container with this policy again when it crashes, and not one that was stopped through Docker.
STAYS_STOPPED_WHEN_STOPPED: Final[RestartPolicy] = "unless-stopped"
STOPPED: Final = ("created", "exited", "dead")
DATABASE_LOST: Final = ("OperationalError", "InterfaceError", "server closed the connection", "terminating connection")
ALWAYS_RUNS: Final[RestartPolicy] = "always"
# Docker never starts a container with this policy again, whatever becomes of it or of the host.
RUNS_ONCE: Final[RestartPolicy] = "no"

type Lane = tuple[str, str]


class PartStopped(Exception):
    pass


@dataclass(frozen=True)
class HelperContainer:
    container: str
    image: str
    command: list[str]
    quiet_networks: list[str]
    ports: dict[int, int | tuple[str, int]] = field(default_factory=dict[int, int | tuple[str, int]])
    volumes: dict[str, str] = field(default_factory=dict[str, str])
    outside_network: str | None = None

    @property
    def networks(self) -> list[str]:
        return [*([] if self.outside_network is None else [self.outside_network]), *self.quiet_networks]


@dataclass(frozen=True)
class FileRead:
    text: str
    changed_at: datetime


@dataclass(frozen=True)
class RunOptions:
    image: str
    container: str
    labels: dict[str, str]
    networks: dict[str, list[str]]
    command: list[str] | None = None
    environment: dict[str, str] = field(default_factory=dict[str, str])
    volumes: dict[str, str] = field(default_factory=dict[str, str])
    ports: dict[int, int | tuple[str, int]] = field(default_factory=dict[int, int | tuple[str, int]])
    restart: RestartPolicy = STAYS_STOPPED_WHEN_STOPPED
    user: str | None = None
    limit: Limit | None = None
    open_files: int | None = None
    entrypoint: list[str] | None = None
    private_volume: str | None = None
    scoped_mounts: tuple[Mount, ...] = ()


def endpoints(networks: dict[str, list[str]]) -> dict[str, EndpointConfig]:
    return {network: EndpointConfig(DOCKER_API_VERSION, aliases=aliases or None) for network, aliases in networks.items()}


def position_at_switch(saved: str, current: str) -> str:
    # A pre-upgrade position has no cluster ID. Only the same PostgreSQL process can supply it.
    old = re.fullmatch(r"(\S+) (\d+\.\d+)\|([A-F0-9]{1,8})/([A-F0-9]{1,8})", saved)
    if old and (now := WRITE_POSITION.fullmatch(current)) and (old[1], old[2]) == (now[1].partition(" ")[0], now[2]):
        offset = (int(old[3], 16) << 32) + int(old[4], 16)
        return f"{now[1]}|{old[2]}|{offset}"
    return saved


def can_reopen_database(saved: str, current: str) -> bool:
    # Returning to the predecessor requires exact equality. The winner can survive a PostgreSQL restart.
    before = WRITE_POSITION.fullmatch(position_at_switch(saved, current))
    after = WRITE_POSITION.fullmatch(current)
    return bool(before and after and before[1] == after[1] and int(after[3]) >= int(before[3]))


def data_set_labels(product: str, lane: str, data_set: str) -> dict[str, str]:
    return {PRODUCT_LABEL: product, LANE_LABEL: lane, DATA_SET_LABEL: data_set}


def database_options(
    product: str,
    lane: str,
    data_set: str,
    network: str,
    volume: str,
    image: str,
    address: str | None = None,
) -> RunOptions:
    marks = {PART_LABEL: "database", SECRET_VARIABLES_LABEL: THROWAWAY_PASSWORD_VARIABLE}
    return RunOptions(
        image=image,
        container=f"{product}-{lane}-database-{data_set}",
        labels=data_set_labels(product, lane, data_set) | marks,
        networks={network: list(dict.fromkeys([DATABASE_ADDRESS, address or DATABASE_ADDRESS]))},
        command=list(POSTGRES),
        volumes={volume: DATA_PATH},
        open_files=DATABASE_OPEN_FILES,
    )


# Discord Blue resumes a session saved less than a minute before, and reports itself unhealthy until restarted when
# Discord refuses. Every bot starts fresh instead: its container removes the saved session before the image's own start,
# so a start by Docker after a reboot is fresh too.
BOT_CHECKPOINT: Final = PurePosixPath(BOT_STATE) / ".discord-blue-handover.json"
BOT_ENDPOINTS: Final = (TestEndpoint(hostname="discord.com"), TestEndpoint(hostname="gateway.discord.gg"))
PREVIOUS_BOT_START: Final = (
    "sh",
    "-c",
    '[ ! -e "$1" ] || { echo "This bot was returned to its outside writer." >&2; exit 1; }; rm -f "$0" && shift && exec "$@"',
)
FRESH_BOT_START: Final = ("sh", "-c", 'rm -f "$0" && exec "$@"')
HAS_BOT_FILES: Final = 'find "$0" -type f ! -path "$1" ! -path "$0/.launchplane-returned" | grep -q .'


def part_options(target: LaneBuild, container: str, part: Part, networks: list[str], command: list[str] | None) -> RunOptions:
    labels = {PRODUCT_LABEL: target.product, LANE_LABEL: target.lane, BUILD_LABEL: target.build, PART_LABEL: part}
    if target.settings_revision is not None:
        labels[SETTINGS_LABEL] = target.settings_revision
    return RunOptions(target.build, container, labels, {network: [] for network in networks}, command)


# Only Testing and previews learn where Launchplane is, so no release bar or House Assistant can call it from the live site.
def site_environment(lane: str, commit: str | None) -> dict[str, str]:
    origin = os.environ.get("LAUNCHPLANE_NOTICE_ORIGIN") if is_routine_lane(lane) else None
    known = {LAUNCHPLANE_ORIGIN_VARIABLE: origin, RELEASE_COMMIT_VARIABLE: commit}
    return {SITE_LANE_VARIABLE: site_lane(lane)} | {name: value for name, value in known.items() if value}


def on_data_set(options: RunOptions, use: DataSetUse, login: dict[str, str]) -> RunOptions:
    variables = {CLIENT_PASSWORD_VARIABLE, *options.labels.get(SECRET_VARIABLES_LABEL, "").split(",")} - {"", SITE_LANE_VARIABLE}
    labels = options.labels | {DATA_SET_LABEL: use.data_set, SECRET_VARIABLES_LABEL: ",".join(sorted(variables))}
    connection = login | ({"PGHOST": use.database_address} if use.database_address else {})
    return replace(options, labels=labels, environment=options.environment | connection)


# What a generation makes is stamped with it as it is made, so the host shows what each release started.
def stamp_of(generation: str | None) -> dict[str, str]:
    return {} if generation is None else {GENERATION_LABEL: generation}


def helper_options(helper: HelperContainer) -> RunOptions:
    return RunOptions(
        image=helper.image,
        container=helper.container,
        labels={},
        networks={network: [] for network in helper.networks},
        command=helper.command,
        volumes=helper.volumes,
        ports=helper.ports,
        restart=ALWAYS_RUNS,
    )


async def run_check(host: ContainerHost, container: str, command: list[str], deadline: float) -> CommandResult:
    # Nothing can stop the thread a check runs in, so Docker's client gives up on an answer that is not in by the deadline.
    host.client.api.timeout = max(1, ceil(deadline - time.monotonic()))
    checker = ThreadPoolExecutor(max_workers=1)
    try:
        answer = await asyncio.get_running_loop().run_in_executor(checker, host.run_in, container, command)
    finally:
        checker.shutdown(wait=False, cancel_futures=True)
    inventory_time_left(deadline, "checking web addresses")
    return answer


type RunCheck = Callable[[list[str]], Awaitable[CommandResult]]
# Docker's own name for being on no network at all.
NO_NETWORK: Final = "none"
ROOM_LABEL: Final = "launchplane.room"
type AddressCheck[T] = Callable[[str, RunCheck], Awaitable[T]]


def private_files(lane: str) -> Path:
    setting, default = (
        ("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", "/run/launchplane/production-settings")
        if lane == "production"
        else ("LAUNCHPLANE_TEST_SETTINGS_DIR", "/run/launchplane/tls/testing-settings")
    )
    return Path(os.getenv(setting, default)).resolve()


def odoo_bundle_root() -> Path:
    return Path(os.getenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", "/run/launchplane/odoo-private-settings")).resolve()


class PreviewRoom(NamedTuple):
    free: int
    sites: dict[tuple[str, str], int]
    # What each running preview holds, and since when it runs.
    awake: dict[tuple[str, str], tuple[int, datetime]]


def lane_of(container: Container) -> tuple[str, str] | None:
    product, lane = (container.labels.get(label) for label in (PRODUCT_LABEL, LANE_LABEL))
    return (product, lane) if product and lane else None


def is_web(container: Container) -> bool:
    return container.labels.get(PART_LABEL, "web") == "web"


def visible_log_tail(container: Container, *, lines: int = LOG_TAIL_LINES) -> str:
    if container.labels.get(ODOO_PRIVATE_VOLUME):
        return ""
    return container.logs(tail=lines).decode(errors="replace")


def chosen_keys(saved: Mapping[str, bytes], names: Collection[str]) -> dict[str, bytes]:
    if missing := sorted(set(names) - saved.keys()):
        raise ContainerHostRefused(f"The saved keys of this release don't include {missing[0]}.")
    return {name: saved[name] for name in names}


def with_private_variables(options: RunOptions, private: dict[str, str]) -> RunOptions:
    if not private:
        return options
    labels = options.labels | {SECRET_VARIABLES_LABEL: ",".join(sorted(private))}
    return replace(options, environment=options.environment | private, labels=labels)


# 128 and up is a signal from outside. Odoo itself ends with 255, also when it only lost its database.
def was_interrupted(code: int, log: str) -> bool:
    return code == 0 or 128 <= code < 255 or (code == 255 and any(error in log for error in DATABASE_LOST))


def live_backup_at(data: DataSet, restored: Snapshot | None, source_receipt: str) -> datetime | None:
    if restored is None or restored.facts.product != data.product:
        return None
    if restored.facts.lane in ("production", LEGACY_SOURCE) and restored.received:
        return restored.created
    if restored.facts.lane != "testing":
        return None
    try:
        source = read_snapshot(source_receipt)
    except ContainerHostError:
        return None
    if (
        source
        and source.received
        and source.facts.lane in ("production", LEGACY_SOURCE)
        and source.facts.product == data.product
        and source.facts.registration == restored.facts.registration
    ):
        return source.created
    return None


class ContainerHost:
    def __init__(
        self,
        client: docker.DockerClient,
        address: str,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        *,
        secrets: HostSecrets | None = None,
        storage_root: str | None = None,
        restricted: bool = False,
    ) -> None:
        self.client = client
        self.address = address
        self.sleep = sleep
        self.clock = clock
        self.restricted = restricted
        self.control_roles: ControlRoles | None = None
        self.earlier_control_roles: ControlRoles | None = None
        # The commit a build was verified with. Nobody verifies the test bed's own builds.
        self.commit_of: Callable[[str], str | None] = lambda _build: None
        self.bot_starts = Lock()
        self.guest_backup: GuestBackup | None = None
        self.connect_guest_backup: Callable[[], GuestBackup | None] | None = None
        # The keys a release names, or None where that set is still only in its folder.
        self.saved_keys: Callable[[str, str], dict[str, bytes] | None] = lambda _product, _name: None
        self.secrets = secrets if secrets is not None else HostSecrets()
        self.inventory_deadline: float | None = None
        self.inventory_generations: Callable[[OnHost], set[str]] | None = None
        root = os.environ.get("LAUNCHPLANE_STORAGE_DATASET", "") if storage_root is None else storage_root
        self.storage: Storage | None = None
        if root:
            self.storage = (
                Storage.for_location(root, partial(read_storage_on, client, address))
                if restricted
                else Storage.on(client, address, root)
            )
        self.images = HostImages(client, address, self.secrets)
        self.logins = HostLogins(client, address, self.secrets, restricted=restricted)

    @classmethod
    def from_environment(cls, *, secrets: HostSecrets | None = None) -> ContainerHost:
        credentials = Path(os.environ["LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS"])
        root = credentials / "hosts" / os.environ["LAUNCHPLANE_DEFAULT_HOST"]
        role = "executor" if os.getenv("LAUNCHPLANE_EXECUTOR_CREDENTIALS") else "web"
        storage = root / "storage"
        return cls.connect(
            (root / "address").read_text().strip(),
            root / "current",
            secrets=secrets,
            storage_root=storage.read_text().strip() if storage.is_file() else "",
            role=role,
        )

    @classmethod
    def connect(
        cls, address: str, credentials: Path, *, secrets: HostSecrets | None = None, storage_root: str | None = None, role: str = ""
    ) -> ContainerHost:
        certificate, key = ("executor.pem", "executor-key.pem") if role in ("executor", "inventory") else ("cert.pem", "key.pem")
        tls = TLSConfig(
            client_cert=(str(credentials / certificate), str(credentials / key)),
            ca_cert=str(credentials / "ca.pem"),
            verify=True,
        )
        client = docker_client(address, DOCKER_API_VERSION, tls)
        # A closed client leaves its connections to the garbage collector, and a streamed answer over TLS keeps them from it.
        adapter = HTTPAdapter()
        adapter.poolmanager.pools.dispose_func = lambda pool: pool.close()
        client.api.mount("https://", adapter)
        return cls(client, address, secrets=secrets, storage_root=storage_root, restricted=role in ("web", "inventory"))

    def close(self) -> None:
        try:
            if self.guest_backup is not None:
                self.guest_backup.session.close()
        finally:
            self.client.close()

    def list_marked(self, kind: Literal["containers", "volumes"], lane: Lane | str | None, *, secrets_only: bool = False) -> object:
        if isinstance(lane, str):
            marks: str | list[str] = f"{PRODUCT_LABEL}={lane}"
        else:
            marks = PRODUCT_LABEL if lane is None else [f"{PRODUCT_LABEL}={lane[0]}", f"{LANE_LABEL}={lane[1]}"]
        if kind == "containers":
            if secrets_only:
                marks = [marks, SECRET_VARIABLES_LABEL] if isinstance(marks, str) else [*marks, SECRET_VARIABLES_LABEL]
            return self.client.api.containers(all=True, filters={"label": marks})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return self.client.api.volumes(filters={"label": marks})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    # The changes whose previews have anything on this server, running or not, whoever remembers them.
    def previews_of(self, product: str) -> set[int]:
        with attempting(f"Listing the previews of {product}", self.address):
            containers = container_summaries(self.list_marked("containers", product))
            volumes = checked(DOCKER_VOLUME_LIST, self.list_marked("volumes", product), "volume list").volumes or []
            networks = checked(DOCKER_NETWORK_LIST, self.list_networks(), "network list")
        marks = [each.labels or {} for each in (*containers, *volumes, *networks)]
        lanes = (PREVIEW.fullmatch(str(each.get(LANE_LABEL))) for each in marks if each.get(PRODUCT_LABEL) == product)
        return {int(lane[1]) for lane in lanes if lane}

    def list_networks(self) -> object:
        return self.client.api.networks()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    def describe(self, container: str) -> object:
        return self.client.api.inspect_container(container)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    def system_information(self) -> object:
        return self.client.api.info()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    # Docker keeps a local volume's files under its data folder, where a mount point of their own may hold them.
    def bot_state_folder(self, product: str) -> str:
        with attempting("Reading where Docker keeps its data", self.address):
            root = TypeAdapter(dict[str, object]).validate_python(self.system_information()).get("DockerRootDir")
        if not isinstance(root, str) or not root.startswith("/"):
            raise ContainerHostError("Docker did not say where it keeps its data. Nothing was started.")
        return str(PurePosixPath(root) / "volumes" / production_bot_volume(product) / "_data")

    def deployment_room(self, limit: Limit, by: Witness, *, first: bool, replacing: str | None = None) -> None:
        try:
            room, observed = self.deployment_capacity(replacing)
        except (ContainerHostError, ValidationError) as error:
            if not first:
                raise ContainerHostError("Could not read deployment capacity. Retry when the host answers.") from error
            by.tell("check capacity · Host use could not be read for the lane's first deployment.", None)
            return
        left = unclaimed(room, observed)
        cpu, memory = left.cpu_millis, left.memory
        if any(estimated for _, estimated in observed):
            by.tell("check capacity · Uncapped containers count at observed use plus headroom.", None)
        by.tell("check capacity · Storage helpers, backup jobs and one-shot updates have no reserved allowance.", None)
        if replacing and limit.memory > memory:
            needed = f"The web needs {limit.memory // MIB} MiB. The server has {max(0, memory) // MIB} MiB available for it."
            raise ContainerHostRefused(needed)
        if not replacing and (limit.cpu_millis > cpu or limit.memory > memory):
            needed = f"{limit.cpu_millis / MILLICPU:g} CPU and {limit.memory // MIB} MiB"
            available = f"{max(0, cpu) / MILLICPU:g} CPU and {max(0, memory) // MIB} MiB"
            why = f"Deployment needs {needed}. The host has {available} left."
            if not first:
                raise ContainerHostRefused(why)
            by.tell(f"check capacity · {why} This is the lane's first deployment.", None)

    def room_left(self, replacing: str) -> Limit:
        return unclaimed(*self.deployment_capacity(replacing))

    # Another site's next version starts beside the one that serves, so what each of them holds is kept free once more.
    def room_for_previews(self) -> PreviewRoom:
        with attempting("Reading the room on the server", self.address):
            room, used = self.container_use()
            marked: list[Container] = self.client.containers.list(all=True, ignore_removed=True, filters={"label": PRODUCT_LABEL})
        sites: dict[Lane, int] = {}
        awake: dict[Lane, tuple[int, datetime]] = {}
        for container, (limit, _) in used:
            lane = lane_of(container)
            if lane and PREVIEW.fullmatch(lane[1]):
                started = datetime.fromisoformat(container.attrs["State"]["StartedAt"])
                held, earlier = awake.get(lane, (0, started))
                awake[lane] = held + limit.memory, max(earlier, started)
            elif lane:
                sites[lane] = sites.get(lane, 0) + limit.memory
        webs = [each for each in marked if (lane := lane_of(each)) and not PREVIEW.fullmatch(lane[1]) and is_web(each)]
        if {lane_of(each) for each in webs} - {lane_of(each) for each, _ in used if is_web(each)}:
            raise ContainerHostError("A site on this server is stopped, so the room it needs is not known.")
        free = unclaimed(room, [limit for _, limit in used]).memory - sum(sites.values())
        return PreviewRoom(free, sites, awake)

    def deployment_capacity(self, replacing: str | None = None) -> tuple[Limit, list[tuple[Limit, bool]]]:
        room, used = self.container_use(replacing)
        return room, [limit for _, limit in used]

    def container_use(self, replacing: str | None = None) -> tuple[Limit, list[tuple[Container, tuple[Limit, bool]]]]:
        with attempting("Reading deployment capacity", self.address):
            host = HostCapacity.model_validate(self.system_information())
            listed: list[Container] = self.client.containers.list(ignore_removed=True)
            containers = [item for item in listed if item.id != replacing]
            with ThreadPoolExecutor(max_workers=DATABASE_CHECKS_AT_ONCE) as readers:
                observed = list(readers.map(partial(charged_while_running, host), containers))
        used = [(container, charge) for container, charge in zip(containers, observed, strict=True) if charge is not None]
        return room_after_reserve(host.cpu_count * MILLICPU, host.memory), used

    def observed_sizing(self, names: Collection[str]) -> dict[str, Limit | None]:
        with attempting("Checking container sizing", self.address):
            host = HostCapacity.model_validate(self.system_information())
        if not (host.memory_limit and host.swap_limit):
            return dict.fromkeys(names)
        return {name: self.observe_limit(name) for name in names}

    def observe_limit(self, name: str) -> Limit | None:
        root = "/sys/fs/cgroup"
        try:
            with attempting("Reading container sizing", self.address):
                caps = configured_limit(self.client.containers.get(name))
                answer = self.command_result_in(name, ["cat", f"{root}/memory.max", f"{root}/memory.swap.max", f"{root}/cpu.max"])
                return observed_limit(caps, answer.output) if answer.succeeded else None
        except ContainerHostError, ValidationError:
            return None

    def observe_memory(self, name: str) -> tuple[int, int] | None:
        root = "/sys/fs/cgroup"
        try:
            with attempting("Reading container memory", self.address):
                answer = self.command_result_in(name, ["cat", f"{root}/memory.current", f"{root}/memory.peak"])
            current, peak = (int(value) // MIB for value in answer.output.split())
        except ContainerHostError, ValueError:
            return None
        return current, peak

    # One pass over one lane, or over every lane: each container is listed once and described, and that list says what
    # each one holds.
    def read(self, lane: Lane | None = None) -> OnHost:
        return read_whole(lambda: self.read_once(lane), self.address)

    def read_for_move(self, lane: Lane | str) -> OnHost:
        return read_whole(lambda: self.read_once(lane, storage=self.storage is not None), self.address)

    def require_inventory_time(self) -> None:
        if self.inventory_deadline is not None:
            inventory_time_left(self.inventory_deadline, "reading scratch")

    def read_once(self, lane: Lane | str | None, *, storage: bool = True) -> OnHost:
        self.require_inventory_time()
        with attempting(f"Listing the containers and volumes marked {PRODUCT_LABEL}, and the networks", self.address):
            found = self.described(lane)
            networks, volumes = self.list_networks(), self.list_marked("volumes", lane)
            system = self.system_information() if found.has_part("background-service") else None
        on_host, held = (
            on_host_from(found, networks, volumes, system, lane=None if isinstance(lane, str) else lane),
            logins_held(found),
        )
        generations = self.inventory_generations(on_host) if self.inventory_generations else None

        def needs_details(part: DataSet | RunningInstance) -> bool:
            return generations is None or (isinstance(part.generation, str) and part.generation in generations)

        data_sets = on_host.data_sets.copy()
        selected = [index for index, pair in enumerate(data_sets) if needs_details(pair)]
        images = {summary.name: summary.image_id for summary in found.summaries}
        instances = [
            self.held_to_its_build(each, images[each.container]) if needs_details(each) else each for each in on_host.instances
        ]
        found_sets = [data_sets[index] for index in selected]
        with ThreadPoolExecutor(max_workers=1) as beside:
            folders = beside.submit(self.read_storage, found_sets, volumes) if storage and selected else None
            self.probe_databases(data_sets, selected, held)
        if folders:
            for index, stored in zip(selected, folders.result(), strict=True):
                probed = data_sets[index]
                data_sets[index] = stored.model_copy(update={"databases": probed.databases, "commit_seen": probed.commit_seen})
        return replace(on_host, data_sets=data_sets, instances=instances)

    def probe_databases(self, pairs: list[DataSet], selected: list[int], held: Mapping[tuple[str | None, str], set[str]]) -> None:
        def holds(data_set: DataSet) -> set[str]:
            found = held.get((data_set.product, data_set.data_set), set())
            source = data_set.release_copy_of
            return found if source is None else found | held.get((data_set.product, source), set())

        if self.inventory_deadline is None:
            for index in selected:
                pair = pairs[index]
                pairs[index] = self.probed(pair, holds(pair))
            return
        readers = ThreadPoolExecutor(max_workers=DATABASE_CHECKS_AT_ONCE)
        try:
            pending = {
                readers.submit(self.probed, pairs[index], holds(pairs[index])): index
                for index in selected
                if any(db.state is InstanceState.RUNNING for db in pairs[index].databases)
            }
            budget = max(0, self.inventory_deadline - time.monotonic() - ADDRESS_CHECK_RESERVE_SECONDS)
            done, _ = wait(pending, timeout=budget)
            for future, index in pending.items():
                if future not in done:
                    pairs[index] = self.unread_databases(pairs[index], "The inventory deadline left no time for this database.")
                    continue
                try:
                    pairs[index] = future.result()
                except (ContainerHostError, TornRead) as error:
                    pairs[index] = self.unread_databases(pairs[index], str(error))
        finally:
            readers.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def unread_databases(pair: DataSet, why: str) -> DataSet:
        databases = tuple(
            database.model_copy(update={"unheld_logins": Unread(asked=f"The logins of {database.container}", why=why)})
            if database.state is InstanceState.RUNNING
            else database
            for database in pair.databases
        )
        return pair.model_copy(update={"databases": databases})

    def inspect_data(self, found: DataSet) -> DataSet:
        lane = (found.product, found.lane) if found.lane is not None else None
        with attempting(f"Reading the mounted volumes of {found.data_set}", self.address):
            return self.read_storage([found], self.list_marked("volumes", lane))[0]

    def read_storage(self, found: list[DataSet], volumes: object) -> list[DataSet]:
        listed = checked(DOCKER_VOLUME_LIST, volumes, "volume list").volumes or []
        options = {volume.name: volume.options for volume in listed if volume.driver == "local"}
        try:
            observed = self.lane_storage().inventory_folders(found, self.require_inventory_time)
        except ContainerHostError as error:
            return [item.model_copy(update={"storage_ready": False, "storage_error": str(error)}) for item in found]
        return [self.read_folder_data(item, options, row) for item, row in zip(found, observed, strict=True)]

    def read_folder_data(self, data: DataSet, options: dict[str, dict[str, str] | None], observed: FolderRead) -> DataSet:
        def unread(reason: str) -> DataSet:
            return data.model_copy(update={"storage_ready": False, "storage_error": reason})

        if observed.error is not None:
            return unread(observed.error)
        try:
            restored = read_snapshot(observed.receipt)
        except ContainerHostError as error:
            return unread(str(error))
        owned = observed.owner == f"{data.product}/{data.lane}" if data.copy_of is None else observed.state in ("mounted", "plain")
        ready = owned and self.volumes_match(data, options)
        return data.model_copy(
            update={
                "storage_ready": ready,
                "storage_error": None,
                "overlay_state": observed.state,
                "testing_copy": restored is not None,
                "live_backup_at": live_backup_at(data, restored, observed.source_receipt) if ready else None,
            }
        )

    # A build that names a digest is the image the host has for that digest, whatever the instance's label says.
    def held_to_its_build(self, instance: RunningInstance, image: str) -> RunningInstance:
        self.require_inventory_time()
        build = instance.build or ""
        with attempting(f"Reading the image of the build of {instance.container}", self.address), suppress(ImageNotFound):
            if "@sha256:" not in build or self.client.images.get(build).id == image:
                return instance
        return instance.model_copy(update={"other_image": image or "an image Docker does not name"})

    # A container's secrets are noted as it is described, before any later work that can fail and say something of it.
    def described(self, lane: Lane | str | None, *, secrets_only: bool = False) -> Listed:
        listed = self.list_marked("containers", lane, secrets_only=secrets_only)
        summaries = container_summaries(listed)

        def describe(summary: DockerContainerSummary) -> tuple[str, DockerContainerDetails]:
            self.require_inventory_time()
            answer = self.describe_listed(summary.name)
            details = checked(DOCKER_CONTAINER_DETAILS, answer, f"description of {summary.name}")
            self.secrets.note(secrets_of(summary, details))
            return summary.name, details

        # Leaving the block waits for every description, so a failed one still leaves the others' secrets noted.
        with ThreadPoolExecutor(max_workers=DESCRIPTIONS_AT_ONCE) as readers:
            reads = [readers.submit(describe, summary) for summary in summaries]
        return Listed(summaries, dict(read.result() for read in reads))

    # Asked before an answer is made that reads nothing else, so that answer too is cleaned of what every container holds.
    @observing()
    def read_secrets(self) -> frozenset[str]:
        def describe_every_container() -> None:
            with attempting("Reading the secrets Launchplane has given to what is", self.address):
                self.described(None, secrets_only=True)

        read_whole(describe_every_container, self.address)
        return self.secrets.seen

    def secrets_seen(self) -> frozenset[str]:
        return self.secrets.seen

    # A refusal about one container Docker has just listed means the host changed during the read.
    def describe_listed(self, container: str) -> object:
        try:
            return self.describe(container)
        except APIError as error:
            raise TornRead(f"{container} was listed, and Docker refused to describe it: {error}") from error

    def probed(self, found: DataSet, held: Set[str]) -> DataSet:
        databases = tuple(self.asked(each, held) if each.state == InstanceState.RUNNING else each for each in found.databases)
        commit: bool | Unread | None = None
        if found.first_start_state() is FirstStartState.SETTING_UP and not found.initializer and len(databases) == 1:
            database = databases[0]
            if database.accepts_connections:
                try:
                    commit = self.first_start_committed(database.container, found.data_set)
                except ContainerHostError as error:
                    commit = Unread(asked=f"The first-start commit of {found.data_set}", why=str(error))
        return found.model_copy(update={"databases": databases, "commit_seen": commit})

    def asked(self, database: DataSetDatabase, held: Set[str]) -> DataSetDatabase:
        self.require_inventory_time()
        try:
            # A busy database can miss one question.
            accepting = self.accepts_connections(database.container) or self.accepts_connections(database.container)
        except ContainerHostRefused as error:
            unheld = Unread(asked=f"The logins of the database {database.container}", why=str(error))
            return database.model_copy(update={"unheld_logins": unheld})
        if not accepting:
            return database.model_copy(update={"accepts_connections": False})
        try:
            with attempting(f"Reading the logins of the database {database.container}", self.address):
                unheld: tuple[str, ...] | Unread = tuple(sorted(set(self.logins.read_logins(database.container)) - held))
        except ContainerHostError as error:
            unheld = Unread(asked=f"The logins of the database {database.container}", why=str(error))
        return database.model_copy(update={"accepts_connections": True, "unheld_logins": unheld})

    def accepts_connections(self, container: str) -> bool:
        with attempting(f"Asking the database {container} whether it accepts connections", self.address):
            try:
                return self.command_result_in(container, READY_COMMAND).succeeded
            except APIError as error:
                if self.restricted and error.status_code == HTTPStatus.FORBIDDEN:
                    raise ContainerHostRefused(f"The web credential could not check connections to {container}.") from error
                raise TornRead(f"The database {container} was listed as running, and Docker refused to ask it: {error}") from error

    def background_service_running_for(self, container: str) -> float | None:
        with attempting(f"Reading how long the background service {container} has run", self.address):
            details = checked(DOCKER_CONTAINER_DETAILS, self.describe(container), f"description of {container}")
            now = checked(DOCKER_SYSTEM_TIME, self.system_information(), "system information").system_time
        return running_for(details, now)

    def find_container(self, container: str) -> Container | None:
        try:
            return self.client.containers.get(container)
        except NotFound:
            return None

    def create_network(self, name: str, labels: dict[str, str] | None, *, quiet: bool) -> None:
        options = {GATEWAY_MODE_OPTION: QUIET_GATEWAY_MODE} if quiet else None
        try:
            self.client.networks.create(name, driver="bridge", internal=quiet, options=options, labels=labels)
        except APIError as error:
            if "address pool" not in str(error):
                raise
            raise ContainerHostRefused(NO_PRIVATE_NETWORK) from error

    # Only Docker knows what its address pools still hold, so these are made and taken away again.
    def network_room(self, count: int) -> None:
        with attempting("Looking for free private networks", self.address):
            # What a cut-off look left goes first. Where that fails, no more are made.
            self.clear_room_networks()
            try:
                for _ in range(count):
                    self.create_network(f"launchplane-room-{uuid4().hex}", {ROOM_LABEL: ""}, quiet=True)
            finally:
                self.clear_room_networks()

    def remove_network(self, name: str) -> None:
        with suppress(NotFound):
            self.client.networks.get(name).remove()

    def clear_room_networks(self) -> None:
        for network in self.client.networks.list(filters={"label": ROOM_LABEL}):  # pyright: ignore[reportUnknownMemberType]
            with suppress(NotFound):
                network.remove()

    def ensure_network(self, name: str, *, quiet: bool) -> None:
        try:
            found = self.client.networks.get(name)
        except NotFound:
            try:
                self.create_network(name, None, quiet=quiet)
                return
            except APIError as error:
                if error.status_code != HTTPStatus.CONFLICT:
                    raise
            try:
                found = self.client.networks.get(name)
            except NotFound as error:
                raise ContainerHostError(f"Docker reserved network {name} but cannot describe it yet.") from error
        if quiet and not is_quiet(checked(DOCKER_NETWORK, found.attrs, f"description of the network {name}")):
            raise ContainerHostRefused(
                f"The network {name} exists and is not quiet: it lets what is attached to it reach out. "
                "Launchplane attaches nothing to it until it is removed and made again."
            )

    def create(self, options: RunOptions) -> Container:
        # The stubs name only two of Docker's restart policies; Docker takes unless-stopped.
        restart: Any = {"Name": options.restart}
        limit = options.limit
        # The bot image has a build cache and symlinks under HOME. Only runtime files belong in the volume.
        bot_mounts = (
            [DockerMount(path, volume, type="volume", no_copy=True) for volume, path in options.volumes.items()]
            if TESTING_STATE in options.labels
            else []
        )
        mounts = bot_mounts.copy()
        mounts.extend(
            DockerMount(
                mount.path,
                mount.source,
                type="bind" if mount.source.startswith("/") else "volume",
                read_only=mount.read_only,
            )
            for mount in options.scoped_mounts
        )
        if options.private_volume:
            mounts.append(DockerMount(ODOO_PRIVATE_FILES, options.private_volume, type="volume", read_only=True, no_copy=True))
        return self.client.containers.create(
            options.image,
            options.command,
            name=options.container,
            labels=options.labels,
            network=next(iter(options.networks)),
            networking_config=endpoints(options.networks),
            environment=options.environment,
            volumes={} if bot_mounts else {volume: {"bind": path, "mode": "rw"} for volume, path in options.volumes.items()},
            mounts=mounts,
            ports={f"{inside}/tcp": outside for inside, outside in options.ports.items()},
            restart_policy=restart,
            user=options.user,
            entrypoint=options.entrypoint,
            nano_cpus=limit.nano_cpus if limit else None,
            mem_limit=limit.memory if limit else None,
            memswap_limit=limit.memory if limit else None,
            ulimits=[Ulimit(name="nofile", soft=files, hard=files)] if (files := options.open_files) else None,
        )

    def run_part(
        self,
        options: RunOptions,
        use: DataSetUse | None,
        login_on: Callable[[DataSetUse], dict[str, str]],
        by: Witness,
        *,
        prepare: Callable[[Container], None] | None = None,
        target: LaneBuild | None = None,
    ) -> Container:
        if LANE_NETWORK in options.networks:
            self.ensure_network(LANE_NETWORK, quiet=True)
        ready = options if use is None else on_data_set(options, use, login_on(use))
        commit = self.commit_of(ready.image)
        # The build was fetched before the site closed, and a site must not stay closed because its image has gone since.
        self.images.ensure(ready.image, published=target is not None and target.published)
        with self.with_odoo_private_mount(ready, target) as mounted, sent(by, "make", ready.container):
            said = site_environment(mounted.labels[LANE_LABEL], commit)
            made = self.create(replace(mounted, environment=mounted.environment | said))
        if prepare is not None:
            prepare(made)
        with sent(by, "start", ready.container):
            made.start()
        return made

    def odoo_private_values(
        self, target: LaneBuild, *, validate_empty: bool = False, names: Collection[str] | None = None
    ) -> dict[str, bytes]:
        bundle = target.run.odoo_bundle
        names = target.run.odoo_secret_names if names is None else names
        if target.lane != "production" or bundle is None or not (names or validate_empty):
            return {}
        if not re.fullmatch(BOT_SETTINGS_NAME, bundle) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target.product):
            raise ContainerHostRefused("Invalid production Odoo bundle name.")
        if (saved := self.saved_keys(target.product, bundle)) is not None:
            return chosen_keys(saved, names)
        folder = odoo_bundle_root() / target.product / bundle
        if folder.resolve() != folder or not folder.is_dir():
            raise ContainerHostRefused("Choose an existing private production bundle for this product.")
        values: dict[str, bytes] = {}
        redactions: list[str] = []
        for name in names:
            path = folder / name
            if path.parent != folder or path.resolve() != path or not path.is_file():
                raise ContainerHostRefused(f"The production bundle does not contain the private file {name}.")
            try:
                value = path.read_bytes()
                redactions.append(value.decode())
            except OSError, UnicodeError:
                raise ContainerHostRefused(f"The production bundle's private file {name} could not be read.") from None
            if not value:
                raise ContainerHostRefused(f"The production bundle's private file {name} is empty.")
            values[name] = value
        self.secrets.note(redactions)
        return values

    @contextmanager
    def with_odoo_private_mount(self, options: RunOptions, target: LaneBuild | None) -> Generator[RunOptions]:
        values = self.odoo_private_values(target) if target is not None else {}
        if target is None or not values:
            yield options
            return
        self.images.ensure(TRAEFIK_IMAGE)
        self.remove_old_private_volumes(target.product)
        name = odoo_private_mount(options.container).source
        if self.find_container(options.container) is not None:
            raise ContainerHostRefused("The Odoo container already exists. Its private files were left alone.")
        labels = {ODOO_PRIVATE_VOLUME: options.container, PRODUCT_LABEL: target.product}
        volume = self.client.volumes.create(name=name, labels=labels)
        if volume.attrs.get("Driver") != "local" or volume.attrs.get("Options") or volume.attrs.get("Labels") != labels:
            raise ContainerHostRefused("The Odoo private volume belongs to another operation.")
        try:
            with self.volume_files(volume.name, ODOO_PRIVATE_FILES) as writer:
                for name, value in values.items():
                    payload = tar_of(name, value, mode=0o444)
                    if not writer.put_archive(ODOO_PRIVATE_FILES, payload):  # pyright: ignore[reportUnknownMemberType]
                        raise ContainerHostRefused("Docker did not confirm the private Odoo files.")
            yield replace(
                options,
                private_volume=volume.name,
                labels=options.labels | {ODOO_PRIVATE_VOLUME: volume.name},
            )
        except ContainerHostError, DockerException, RequestException, OSError:
            if self.find_container(options.container) is None:
                volume.remove()
            raise

    def remove_old_private_volumes(self, product: str) -> None:
        filters = {"dangling": True, "label": [ODOO_PRIVATE_VOLUME, f"{PRODUCT_LABEL}={product}"]}
        for volume in self.client.volumes.list(filters=filters):
            known = checked(TypeAdapter(DockerVolumeSummary), volume.attrs, "unused Odoo private volume")
            if odoo_private_owner(known) and known.labels.get(PRODUCT_LABEL) == product:
                with suppress(NotFound):
                    volume.remove()

    @staticmethod
    def instance_options(
        target: LaneBuild, container: str, use: DataSetUse | None, generation: str | None, part: Part = "web"
    ) -> RunOptions:
        networks, run = [LANE_NETWORK] if use is None else [LANE_NETWORK, use.network], target.run
        files = {} if use is None or use.files is None or run.files is None else {use.files: run.files}
        options = part_options(target, container, part, networks, [*run.command] or None)
        labels = options.labels | stamp_of(generation)
        if part == "web" and run.events:
            labels[EVENTS_LABEL] = "true"
        stamped = replace(options, labels=labels, volumes=files, user=run.user)
        if part == "web" and run.limit and run.size_mark:
            stamped = replace(stamped, limit=run.limit, labels=stamped.labels | {SIZE_LABEL: run.size_mark})
        return replace(stamped, environment=dict(run.environment))

    def prepare_build(self, target: LaneBuild) -> None:
        try:
            self.images.ensure(target.build, published=target.published)
            # The move needs these once the old version has stopped, when a slow download would keep the site closed.
            for needed, image in ((self.storage, OVERLAY_IMAGE), (target.run.files == BOT_STATE, TRAEFIK_IMAGE)):
                if needed:
                    self.images.ensure(image)
        except ImageUnreachable as error:
            raise ContainerHostError(str(error)) from None
        if target.run.files == BOT_STATE:
            private = self.bot_inputs(target)
            self.bot_volume(target.product, private, production=target.lane == "production", create=True)
        for variables in (target.run.private_variables, target.run.background_variables):
            self.read_private_variables(target, variables)
        if (jobs := target.run.jobs) is not None:
            self.read_private_variables(target, jobs.settings)

    def read_odoo_update(self, action: ReadOdooUpdate) -> ReadOdooUpdate:
        from launchplane.odoo import READ_ADDON_SCOPE, USER

        rollback = action.rollback if action.target.lane == "production" else None
        try:
            installed = self.logins.read(
                action.database, "Reading installed addons", READ_INSTALLED_ADDONS, TypeAdapter(tuple[str, ...])
            )
        except ContainerHostError:
            if rollback == "live":
                return action
            raise
        paths = action.target.run.environment["ODOO_ADDONS_PATH"]
        with attempting("Reading installed addon code in the requested build", self.address):
            reader = self.client.containers.create(
                action.target.build,
                ["-c", READ_ADDON_SCOPE, paths, json.dumps(installed)],
                entrypoint=["python3"],
                user=USER,
                network_mode="none",
                read_only=True,
                tmpfs={"/tmp": "rw,nosuid,nodev,noexec,size=16m"},  # noqa: S108
            )
            try:
                reader.start()
                if reader.wait(timeout=60)["StatusCode"]:
                    raise ContainerHostRefused("The requested build could not identify its installed addons.")
                found = TypeAdapter(dict[str, tuple[str, ...]]).validate_json(reader.logs(stderr=False))
            except ValidationError:
                raise ContainerHostRefused("The requested build did not answer with installed addon names.") from None
            finally:
                reader.remove(force=True)
        if set(found) != {"updates", "missing"} or any(
            not name.isidentifier() or name == "all" or name not in installed for names in found.values() for name in names
        ):
            raise ContainerHostRefused("The requested build did not answer with installed addon names.")
        if missing := ", ".join(found["missing"]):
            if rollback == "live":
                raise RollbackAddonsMissing(
                    f"The earlier build is missing installed addons: {missing}. Production was left as it was. "
                    "Test and release a hotfix that keeps those addons' code."
                )
            if rollback == "copy":
                return replace(action, modules=found["updates"])
            raise ContainerHostRefused(
                f"The requested build is missing installed addons: {missing}. "
                "Put them back, or uninstall them in a release that still contains their code."
            )
        return replace(action, modules=found["updates"])

    def bot_inputs(self, target: LaneBuild) -> dict[str, str]:
        if not target.published or not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", target.build):
            raise ContainerHostRefused("Bot settings require a verified published digest.")
        return self.bot_lane_inputs(target.product, target.lane, target.run.bot_settings)

    def bot_lane_inputs(self, product: str, lane: str, settings: str | None) -> dict[str, str]:
        if lane not in ("production", "testing"):
            raise ContainerHostRefused("A bot has a testing lane and a production lane only.")
        bundle = (settings or INITIAL_BOT_SETTINGS) if lane == "production" else None
        if bundle is not None and not re.fullmatch(BOT_SETTINGS_NAME, bundle):
            raise ContainerHostRefused("Invalid production bot settings name.")
        return self.read_private_inputs(
            product, lane, {key: key for key in (*BOT_INPUTS, *BOT_OPTIONAL_INPUTS)}, bundle=bundle, optional=BOT_OPTIONAL_INPUTS
        )

    def bot_volume(self, product: str, private: dict[str, str], *, production: bool = False, create: bool = False) -> str:
        name = production_bot_volume(product) if production else bot_testing_volume(product)
        lane = "production" if production else "testing"
        labels = {TESTING_STATE: product, f"launchplane.{lane}-binding": state_binding(private)}
        with attempting(f"Opening the {lane} bot state volume {name}", self.address):
            try:
                volume = self.client.volumes.get(name)
            except NotFound:
                if not create:
                    raise ContainerHostRefused(
                        f"Bot state {name} is missing. Check the original volume before restarting."
                    ) from None
                volume = self.client.volumes.create(name, driver="local", labels=labels)
        if volume.attrs.get("Labels") != labels or volume.attrs.get("Driver") != "local" or volume.attrs.get("Options"):
            raise ContainerHostRefused(f"Cannot match {name} to the {lane} bot and server. Check its private settings and state.")
        return name

    def bot_egress(self, product: str, lane: str, volume: str, container: str) -> str:
        filters: dict[str, str | list[str] | bool] = {"label": [f"{TESTING_STATE}={product}", f"{LANE_LABEL}={lane}"]}
        copies = self.client.containers.list(all=True, filters=filters, ignore_removed=True)
        if any(copy.status not in STOPPED for copy in copies):
            raise ContainerHostRefused(f"Confirm the earlier {lane} bot has stopped before starting the next.")
        if lane == "production":
            self.require_bot_files(volume)
        return self.ensure_egress(container, BOT_ENDPOINTS, stopped_bot=True)

    # A production bot on an emptied volume would serve the live identity without its state.
    def require_bot_files(self, volume: str) -> None:
        script = ["sh", "-c", HAS_BOT_FILES, BOT_STATE, str(BOT_CHECKPOINT)]
        if self.run_on_bot_state(volume, script):
            raise ContainerHostRefused(
                f"The production bot state {volume} holds no bot files Launchplane could read. Put the bot's state back "
                "before starting it. Nothing was started."
            )

    # Two copies on one Discord token take each other's session, and a shared bridge token reaches both copies' agent
    # sessions, whatever lane or product they were started for. Bot starts hold bot_starts, so two lanes cannot both pass.
    def refuse_running_identity(self, private: dict[str, str], starting: str) -> None:
        filters: dict[str, str | list[str] | bool] = {"label": TESTING_STATE}
        for copy in self.client.containers.list(all=True, filters=filters, ignore_removed=True):
            if copy.name == starting or copy.status in STOPPED:
                continue
            environment = checked(DOCKER_CONTAINER_DETAILS, copy.attrs, "bot identity").config.environment or []
            for key, name in BOT_IDENTITY.items():
                if hmac.compare_digest((variable_value(environment, key) or "").encode(), private[key].encode()):
                    raise ContainerHostRefused(
                        f"{copy.name} already runs with this bot's {name}. Stop it or give this lane its own before "
                        f"starting {starting}. Nothing was started."
                    )

    # A testing key that can reach the live bot breaks testing's isolation whether or not the other lane runs now.
    def refuse_shared_lane_identity(self, product: str, lane: str, private: dict[str, str]) -> None:
        for other in self.other_lane_identities(product, lane):
            for key, name in BOT_IDENTITY.items():
                if key in other and hmac.compare_digest(other[key].encode(), private[key].encode()):
                    raise ContainerHostRefused(
                        f"The testing and production lanes of {product} share the {name}. Give testing its own before "
                        "starting either. Nothing was started."
                    )

    # The other lane's keys are read only to compare. One the worker cannot read cannot be shown to differ.
    def other_lane_identities(self, product: str, lane: str) -> Iterator[dict[str, str]]:
        other = "testing" if lane == "production" else "production"
        folder = private_files(other) / product
        try:
            bundles = (folder / other,) if other == "testing" else self.production_identity_folders(folder)
            for found in bundles:
                if found.resolve() != found or not found.is_dir():
                    continue
                yield self.identity_in(found)
        except (OSError, UnicodeError) as error:
            why = error.strerror if isinstance(error, OSError) else "not plain text"
            raise ContainerHostRefused(
                f"Could not read the {other} settings of {product} to confirm the lanes use different bot keys "
                f"({why}). Let the worker read them. Nothing was started."
            ) from None

    @staticmethod
    def production_identity_folders(folder: Path) -> Iterator[Path]:
        delivery = folder / "production"
        if delivery.resolve() != delivery:
            reason = "Production settings must be a plain folder. Nothing was started."
            raise ContainerHostRefused(reason)
        try:
            yield from delivery.iterdir()
        except FileNotFoundError:
            return

    def identity_in(self, folder: Path) -> dict[str, str]:
        values: dict[str, str] = {}
        for key in BOT_IDENTITY:
            path = folder / key
            if not path.exists() and not path.is_symlink():
                continue
            if path.resolve() != path or not path.is_file():
                raise ContainerHostRefused(f"The bot key {key} in {folder.name} is not a plain file. Nothing was started.")
            if value := path.read_text().rstrip("\r\n"):
                values[key] = value
        self.secrets.note(list(values.values()))
        return values

    @contextmanager
    def volume_files(self, volume: str, path: str) -> Generator[Container]:
        reader = self.client.containers.create(
            TRAEFIK_IMAGE,
            network_mode="none",
            read_only=True,
            mounts=[DockerMount(path, volume, type="volume", read_only=False, no_copy=True)],
        )
        try:
            yield reader
        finally:
            reader.remove()

    def run_on_bot_state(self, volume: str, command: list[str]) -> int:
        self.images.ensure(TRAEFIK_IMAGE)
        with attempting(f"Preparing the bot state {volume}", self.address):
            helper = self.client.containers.create(
                TRAEFIK_IMAGE,
                command[1:],
                entrypoint=command[:1],
                user="0",
                network_mode="none",
                read_only=True,
                mounts=[DockerMount(BOT_STATE, volume, type="volume", read_only=True, no_copy=True)],
            )
            try:
                helper.start()
                return helper.wait(timeout=60).get("StatusCode", 1)
            finally:
                helper.remove(force=True)

    def bot_options(self, target: LaneBuild, options: RunOptions) -> RunOptions:
        private = self.bot_inputs(target)
        production = target.lane == "production"
        volume = self.bot_volume(target.product, private, production=production)
        self.refuse_shared_lane_identity(target.product, target.lane, private)
        self.refuse_running_identity(private, options.container)
        image = checked(DOCKER_IMAGE_DETAILS, self.client.images.get(target.build).attrs, "description of the bot image").config
        start = [*(image.entrypoint or []), *(options.command or image.command or [])]
        if not start:
            raise ContainerHostRefused(f"The bot build {target.build} names no command to start. Nothing was started.")
        egress = self.bot_egress(target.product, target.lane, volume, options.container)
        settings = {BOT_SETTINGS_LABEL: target.run.bot_settings or INITIAL_BOT_SETTINGS} if production else {}
        return replace(
            options,
            entrypoint=list(FRESH_BOT_START),
            command=[str(BOT_CHECKPOINT), *start],
            labels=options.labels | settings | {SECRET_VARIABLES_LABEL: ",".join(sorted(private)), TESTING_STATE: target.product},
            volumes={volume: BOT_STATE},
            environment=options.environment | private | {"DISCORD_BLUE_STATE_DIR": BOT_STATE},
            networks=options.networks | {egress: []},
        )

    def start_instance(
        self, target: LaneBuild, container: str, use: DataSetUse | None, generation: str | None = None, by: Witness = NOBODY
    ) -> None:
        bot = target.run.files == BOT_STATE
        with (
            self.bot_starts if bot else nullcontext(),
            attempting(f"Starting the instance {container} from build {target.build}", self.address),
        ):
            ready = self.instance_options(target, container, use, generation)
            if self.control_roles is not None and (target.product, target.lane) == (CONTROL_PRODUCT, "production"):
                ready = self.with_control_role(ready, "odoo")
            if bot:
                ready = self.bot_options(target, ready)
            ready = with_private_variables(ready, self.read_private_variables(target, target.run.private_variables))
            self.run_part(ready, use, lambda on: self.logins.make(container, on, by), by, target=target)

    def with_control_role(self, options: RunOptions, name: ControlRoleName) -> RunOptions:
        if self.control_roles is None:
            reason = "The installed control role could not be read."
            raise ContainerHostRefused(reason)
        role = self.control_roles.role(name)
        environment = role.environment | options.environment
        variable = "LAUNCHPLANE_REGISTRY_PASSWORD"
        private = {variable: environment[variable]} if environment.get(variable) else {}
        marked = with_private_variables(options, private)
        command = self.control_web_command(marked) if name == "odoo" and marked.limit is None else marked.command
        return replace(marked, environment=environment, restart=role.restart, scoped_mounts=role.mounts, command=command)

    # As many processes as the installed web's own command starts.
    def control_web_command(self, options: RunOptions) -> list[str]:
        processors = HostCapacity.model_validate(self.system_information()).cpu_count
        return [f"--workers={2 * processors + 1}" if word == "--workers=1" else word for word in options.command or []]

    # The build, run once to its end as an instance of it runs on the data set: its settings, its files and a login. It is
    # on the data set's network alone, where no visitor is sent. Once it has ended and answered, it is removed.
    def run_once(self, update: Update, by: Witness = NOBODY) -> CommandResult:
        target, container, use = update.target, update.container, update.use
        with attempting(f"Running {update.command[0]} of build {target.build} once in {container}", self.address):
            as_instance = self.instance_options(target, container, use, update.generation, "update")
            if update.setting_secrets:
                as_instance = with_private_variables(as_instance, self.read_testing_secrets(target, update.setting_secrets))
            if update.private_destination:
                private = self.read_private_variables(target, target.run.private_variables)
                as_instance = with_private_variables(as_instance, private)
            networks: dict[str, list[str]] = {} if use is None else {use.network: []}
            once = replace(as_instance, networks=networks or {NO_NETWORK: []}, command=[*update.command], restart=RUNS_ONCE)
            if update.testing_endpoints and target.lane != "testing" and not update.private_destination:
                raise ContainerHostRefused("A testing connection check needs a testing lane.")
            if update.secret_scan and update.testing_endpoints:
                raise ContainerHostRefused("A stored secret scan needs an isolated network.")
            try:
                if update.testing_endpoints:
                    outside = self.ensure_egress(container, update.testing_endpoints)
                    once = replace(once, networks=networks | {outside: []})
                prepare = self.install_secret_scanner if update.secret_scan else None
                ran = self.run_part(once, use, lambda on: self.logins.make(container, on, by), by, prepare=prepare, target=target)
                exit_code = ran.wait(timeout=RUN_ONCE_DEADLINE_SECONDS)["StatusCode"]
                if update.private_destination or update.website_copy == "clean":
                    output = ""
                elif update.website_copy == "check":
                    # It names what is left on its standard output, and none of it may be cut off.
                    output = ran.logs(stderr=False).decode(errors="replace").strip()
                else:
                    output = visible_log_tail(ran).strip()
            finally:
                self.retire_instance(container, by)
        return CommandResult(exit_code=exit_code, output=output)

    @staticmethod
    def install_secret_scanner(container: Container) -> None:
        source = SCANNER_CONFIG.with_name("secret_scan.py")
        for path, destination, mode in (
            (GITLEAKS, COPY_SCANNER, 0o755),
            (SCANNER_CONFIG, COPY_CONFIG, 0o644),
            (source, COPY_MODULE, 0o644),
        ):
            try:
                packed = tar_of(destination.name, path.read_bytes(), mode=mode)
            except OSError:
                raise ContainerHostRefused(
                    "The executor cannot read its pinned secret scanner. Check the installed image."
                ) from None
            if not container.put_archive(str(destination.parent), packed):  # pyright: ignore[reportUnknownMemberType]
                raise ContainerHostRefused("Could not install the secret scanner on the private testing copy.")

    def read_testing_secrets(self, target: LaneBuild, references: dict[str, str]) -> dict[str, str]:
        if target.lane != "testing":
            raise ContainerHostRefused("Testing credentials belong to the testing lane.")
        return self.read_private_inputs(target.product, target.lane, references)

    def read_private_inputs(
        self,
        product: str,
        lane: str,
        references: dict[str, str],
        *,
        bundle: str | None = None,
        optional: tuple[str, ...] = (),
    ) -> dict[str, str]:
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", value) for value in (product, lane)):
            raise ContainerHostRefused("Invalid product or lane for private inputs.")
        base = private_files(lane)
        folder = base / product / lane
        if bundle is not None:
            folder /= bundle
        values: dict[str, str] = {}
        for variable, reference in references.items():
            path = folder / reference
            if path.parent != folder or not path.is_relative_to(base) or path.resolve() != path:
                raise ContainerHostRefused("A credential points outside this lane's private files.")
            try:
                value = path.read_text().rstrip("\r\n")
            except (OSError, UnicodeError) as error:
                if variable in optional and isinstance(error, FileNotFoundError):
                    continue
                raise ContainerHostRefused(
                    f"Credential file {reference} could not be read. Put the named key in this lane's private files."
                ) from None
            if not value:
                raise ContainerHostRefused(f"Credential file {reference} is empty. Fill it with the approved key.")
            values[variable] = value
            self.secrets.note([value])
        return values

    def initialize(self, step: Initialize, by: Witness) -> None:
        found, pair = step.found, step.found.data_set
        name = f"initializer-{uuid5(NAMESPACE_OID, pair).hex}"
        with observing(), attempting(f"Resolving the first start of {pair}", self.address):
            writer = self.stop_initializer(step, name)
            if not found.databases:
                if writer is not None:
                    raise ContainerHostError(f"The database of initializer {name} is missing. Its commit cannot be read.")
                self.set_aside(step)
                return
            database = found.databases[0].container
            if step.unopened and writer is None and self.stop_incomplete_database(found.databases[0]):
                self.set_aside(step)
                return
            if found.databases[0].state == InstanceState.STOPPED:
                self.start_database(database)
            self.await_database(database)
            refusal = None
            login = login_of(name)
            committed = self.first_start_committed(database, pair, login)
            if writer is None and step.command and committed is False:
                refusal = self.run_initializer(step, name, database, by)
                committed = self.first_start_committed(database, pair, login)
            if not committed:
                if committed is False and login in self.logins.read_logins(database):
                    self.logins.remove(database, [login], by)
                self.set_aside(step, unfinished=self.install_began(name))
            self.retire_container(name, by)
        if refusal is not None and not committed and not by.cancel_asked():
            raise ContainerHostRefused(f"The first start of {pair} failed. The pair was set aside. {refusal}")

    def stop_initializer(self, step: Initialize, name: str) -> Container | None:
        writer = self.find_container(name)
        if writer is not None:
            expected = data_set_labels(step.target.product, step.target.lane, step.found.data_set) | {PART_LABEL: "initializer"}
            if not expected.items() <= writer.labels.items():
                raise ContainerHostError(f"The container named {name} does not belong to this first start.")
            writer.stop(timeout=RETIRE_GRACE_SECONDS)
        return writer

    def first_start_committed(self, database: str, pair: str, login: str = "") -> bool | None:
        check = psql_command(FIRST_START_COMMITTED, app=DATABASE_NAME, pair=pair, settle=str(bool(login)), login=login)
        result = self.run_in(database, check)
        if result.succeeded and result.output.strip() == "missing":
            return None
        if not result.succeeded or result.output.strip() not in ("t", "f"):
            raise ContainerHostError(f"Reading the first-start commit in {database} failed: {result.output}")
        return result.output.strip() == "t"

    # The install says so itself once it found nothing in the pair. Without that line the pair may hold somebody's data.
    def install_began(self, name: str) -> bool:
        writer = self.find_container(name)
        return writer is not None and FOUND_EMPTY in writer.logs().decode(errors="replace").splitlines()

    def set_aside(self, step: Initialize, *, unfinished: bool = False) -> None:
        found, target = step.found, step.target
        self.mark_set_aside(target.product, target.lane, found.data_set, found.first_start_generation, unfinished=unfinished)

    def mark_set_aside(self, product: str, lane: str, pair: str, generation: str | None, *, unfinished: bool = False) -> None:
        labels = data_set_labels(product, lane, pair) | stamp_of(generation)
        labels[PART_LABEL] = "set-aside"
        unfinished_label = {UNFINISHED_LABEL: "true"} if unfinished else {}
        with attempting(f"Setting aside the data set {pair}", self.address):
            marker = self.client.volumes.create(f"launchplane-data-{pair}-set-aside", labels=labels | unfinished_label)
        if not labels.items() <= (marker.attrs.get("Labels") or {}).items():
            raise ContainerHostError(f"The set-aside marker of {pair} has conflicting labels. Its data was left alone.")

    def run_initializer(self, step: Initialize, name: str, database: str, by: Witness) -> str | None:
        found = step.found
        schema = self.run_in(database, ["sh", "-ec", EMPTY_DATABASE])
        if schema.exit_code == 42:
            return "The database holds data or schema objects beyond a fresh database."
        if not schema.succeeded:
            raise ContainerHostError(f"Checking whether the database {database} is empty failed: {schema.output}")
        use = DataSetUse(found.data_set, found.networks[0].name, database, found.files[0])
        options = self.instance_options(step.target, name, use, found.first_start_generation, "initializer")
        once = replace(options, networks={use.network: []}, command=list(step.command), restart=RUNS_ONCE)
        try:
            self.images.ensure(step.target.build, published=step.target.published)
            writer = self.run_part(once, use, lambda on: self.logins.make(name, on, by), by)
        except AccessRulesMismatch:
            return None
        while True:
            writer.reload()
            if writer.status in STOPPED:
                code = writer.wait()["StatusCode"]
                log = writer.logs().decode(errors="replace")
                said = "\n".join(log.splitlines()[-LOG_TAIL_LINES:]) or f"Initializer exited {code}."
                if code and was_interrupted(code, log):
                    by.tell(f"The first install in {found.data_set} was interrupted", said)
                return None if was_interrupted(code, log) else said
            by.hold()
            if by.cancel_asked():
                writer.stop(timeout=RETIRE_GRACE_SECONDS)
                return None
            self.sleep(POLL_SECONDS)

    def start_background_service(
        self,
        target: LaneBuild,
        instance: str,
        use: DataSetUse | None,
        command: list[str],
        generation: str | None = None,
        by: Witness = NOBODY,
    ) -> None:
        if self.control_roles is not None and (target.product, target.lane) == (CONTROL_PRODUCT, "production"):
            self.start_control_background(target, instance, use, generation, by)
            return
        networks = [LANE_NETWORK] if use is None else [use.network]
        name = background_service_container_of(instance)
        options = part_options(target, name, "background-service", networks, command)
        with attempting(f"Starting the background service of the instance {instance}", self.address):
            options = with_private_variables(options, self.read_private_variables(target, target.run.background_variables))
            if (jobs := target.run.jobs) is not None:
                if target.lane != jobs.lane or use is None or use.files is None:
                    raise ContainerHostRefused(f"Odoo scheduled jobs need paired data in their {jobs.lane} lane.")
                options = self.options_for_odoo_jobs(target, name, use, generation, command, jobs)
                target = target.model_copy(update={"run": replace(target.run, odoo_secret_names=tuple(jobs.settings.values()))})
            if target.lane == "production":
                web = self.client.containers.get(instance)
                network = live_network(instance)
                if network in web.attrs["NetworkSettings"]["Networks"]:
                    options = replace(options, networks=options.networks | {network: []})
            marked = replace(options, labels=options.labels | {INSTANCE_LABEL: instance} | stamp_of(generation))
            self.run_part(marked, use, lambda _on: self.logins.given_to(instance), by, target=target)

    def start_control_background(
        self, target: LaneBuild, instance: str, use: DataSetUse | None, generation: str | None, by: Witness
    ) -> None:
        if self.control_roles is None or use is None or use.files is None:
            reason = "The control roles need their installed settings and current data set."
            raise ContainerHostRefused(reason)
        with attempting("Starting the installed control worker and host reader", self.address):
            self.connect_control_role(instance, "odoo")
            for role in BACKGROUND_ROLES:
                name = control_background_name(instance, role)
                if self.find_container(name) is not None:
                    continue
                shape = self.control_roles.role(role)
                options = self.instance_options(target, name, use, generation, "background-service")
                marked = replace(
                    options,
                    labels=options.labels | {INSTANCE_LABEL: instance},
                    networks={network: [] for network in (use.network, *shape.networks)},
                    command=[*CONTROL_COMMANDS[role]],
                )
                self.run_part(self.with_control_role(marked, role), use, lambda _on: self.logins.given_to(instance), by)

    def connect_control_role(self, container: str, name: ControlRoleName) -> None:
        if self.control_roles is None:
            return
        part = self.client.containers.get(container)
        attached = part.attrs["NetworkSettings"]["Networks"]
        for network in self.control_roles.role(name).networks:
            if network not in attached:
                self.client.networks.get(network).connect(part)  # pyright: ignore[reportUnknownMemberType]

    def prove_control_roles(self, serving: str, *, earlier: RunningInstance | None = None) -> None:
        if self.control_roles is None:
            return
        with attempting("Checking the installed control roles", self.address):
            web = self.client.containers.get(serving)
            checks, expected = self.control_roles, self.control_roles.role("odoo").networks
            if earlier is not None and earlier.container == serving:
                checks, expected = self.earlier_control_roles or self.control_roles, earlier.networks
            if not set(expected) <= web.attrs["NetworkSettings"]["Networks"].keys():
                reason = "The control web role has not joined its installed network."
                raise ContainerHostRefused(reason)
            for role in BACKGROUND_ROLES:
                name = control_background_name(serving, role)
                part = self.find_container(name)
                check = checks.role(role).healthcheck
                if part is None or part.status != "running" or part.attrs["Image"] != web.attrs["Image"]:
                    reason = f"The control {role} has not joined the serving build."
                    raise ContainerHostRefused(reason)
                if role != "jobs":
                    self.await_control_role(name, role, check)
            self.await_control_role(serving, "reader", checks.role("reader").healthcheck)

    def await_control_role(self, name: str, role: ControlRoleName, check: ComposeHealth | None) -> None:
        empty = f"The installed control {role} has no health check."
        if check is None or not check.test:
            raise ContainerHostRefused(empty)
        runner, *args = check.test
        if not args or runner not in ("CMD", "CMD-SHELL"):
            raise ContainerHostRefused(empty)
        command = ["sh", "-ec", *args] if runner == "CMD-SHELL" else args
        interval = float(check.interval.removesuffix("s"))
        for attempt in range(check.retries):
            if attempt:
                self.sleep(interval)
            if self.run_in(name, ["timeout", check.timeout, *command]).succeeded:
                return
        reason = f"The control {role} did not pass its installed health check."
        raise ContainerHostRefused(reason)

    def options_for_odoo_jobs(
        self, target: LaneBuild, name: str, use: DataSetUse, generation: str | None, command: list[str], jobs: OdooJobs
    ) -> RunOptions:
        options = self.instance_options(target, name, use, generation, "background-service")
        networks: dict[str, list[str]] = {use.network: []}
        if jobs.endpoints:
            networks[self.ensure_egress(name, jobs.endpoints)] = []
        private = with_private_variables(options, self.read_private_variables(target, jobs.settings))
        return replace(private, networks=networks, command=command, environment=private.environment | {"ODOO_MAX_CRON_THREADS": "1"})

    # Until the first change saved on Production secrets, the host operator's files are the production values.
    def read_private_variables(self, target: LaneBuild, settings: Mapping[str, str]) -> dict[str, str]:
        if target.lane == "production" and target.run.odoo_bundle is not None:
            values = self.odoo_private_values(target, names=settings.values())
            return {variable: values[name].decode() for variable, name in settings.items()}
        # Testing may do without a value, such as a payment key. A live site may not.
        optional = tuple(settings) if target.lane == "testing" else ()
        return self.read_private_inputs(target.product, target.lane, dict(settings), optional=optional) if settings else {}

    def ensure_egress(self, service: str, approved: tuple[TestEndpoint, ...], *, stopped_bot: bool = False) -> str:
        name = egress_name(service)
        revision = egress_revision(approved)
        found = self.find_container(name)
        stale = found is not None and found.labels.get(EGRESS_STAMP) != revision
        if stale and not (stopped_bot and found and found.labels.get(EGRESS_STAMP)):
            raise ContainerHostRefused(
                "The connection has different approved destinations. Replace the part to use the new destinations."
            )
        if not stale and found is not None and found.status == "running":
            self.ensure_network(name, quiet=True)
            self.await_egress(name, approved)
            return name
        try:
            config = routes_for(approved)
        except DestinationUnavailable as error:
            raise ContainerHostRefused(str(error)) from error
        self.images.ensure(TRAEFIK_IMAGE)
        self.ensure_network(name, quiet=True)
        self.ensure_network(EGRESS_OUTSIDE, quiet=False)
        if stale and found is not None:
            found.remove(force=True)
            found = None
        if found is None:
            networks = {EGRESS_OUTSIDE: [], name: [each.hostname for each in approved]}
            options = RunOptions(TRAEFIK_IMAGE, name, {EGRESS_STAMP: revision}, networks, command_for(approved))
            found = self.create(options)
        path = PurePosixPath(EGRESS_RULES)
        found.put_archive(str(path.parent), tar_of(path.name, config))  # pyright: ignore[reportUnknownMemberType]
        found.start()
        self.await_egress(name, approved)
        return name

    def await_egress(self, name: str, approved: tuple[TestEndpoint, ...]) -> None:
        flags = readiness_flags(approved)
        if not flags:
            return
        deadline = self.clock() + EGRESS_READY_SECONDS
        while not self.run_in(name, ["traefik", "healthcheck", *flags]).succeeded:
            if self.clock() >= deadline:
                raise ContainerHostRefused(f"The outside routes in {name} did not load. Check its proxy log before retrying.")
            self.sleep(POLL_SECONDS)

    def connect_live(self, container: str) -> None:
        with attempting(f"Connecting the production website {container}", self.address):
            web = self.client.containers.get(container)
            name = live_network(container)
            self.ensure_network(name, quiet=False)
            network = self.client.networks.get(name)
            if network.attrs["Internal"]:
                reason = f"The website network {name} is internal."
                raise ContainerHostRefused(reason)
            if name not in web.attrs["NetworkSettings"]["Networks"]:
                network.connect(web)  # pyright: ignore[reportUnknownMemberType]
                web.reload()
            if not web.attrs["NetworkSettings"]["Networks"].get(name, {}).get("Gateway"):
                reason = f"Docker did not give {container} a gateway on {name}."
                raise ContainerHostRefused(reason)

    def connect_testing_website(self, container: str, approved: tuple[TestEndpoint, ...], /) -> None:
        with attempting(f"Connecting the approved testing services to {container}", self.address):
            part = self.client.containers.get(container)
            if not is_routine_lane(part.labels.get(LANE_LABEL, "")):
                raise ContainerHostRefused("Service connections through this helper belong only to Testing and previews.")
            network = self.client.networks.get(self.ensure_egress(container, approved))
            if network.name not in part.attrs.get("NetworkSettings", {}).get("Networks", {}):
                network.connect(part)  # pyright: ignore[reportUnknownMemberType]

    def await_background_service(self, container: str, steady_seconds: float) -> None:
        started = self.clock()
        while (ran := self.background_service_running_for(container)) is None or ran < steady_seconds:
            if ran is None:
                raise PartStopped(
                    f"The background service {container} is not running: it stopped before it had run {steady_seconds:g} s."
                )
            if self.clock() - started >= steady_seconds + BACKGROUND_SERVICE_DEADLINE_MARGIN_SECONDS:
                raise PartStopped(
                    f"The background service {container} did not stay up {steady_seconds:g} s in a row; it keeps starting again."
                )
            self.sleep(POLL_SECONDS)

    def create_data_set_network(self, product: str, lane: str, data_set: str, generation: str | None = None) -> None:
        with attempting(f"Making the network of the data set {data_set}", self.address):
            labels = data_set_labels(product, lane, data_set) | stamp_of(generation)
            self.remove_network(held_network(data_set))
            self.create_network(data_network_name(data_set), labels, quiet=True)

    def open_guest_backup(self) -> GuestBackup | None:
        if self.guest_backup is None and self.connect_guest_backup is not None:
            self.guest_backup = self.connect_guest_backup()
        return self.guest_backup

    def lane_storage(self) -> Storage:
        if self.storage is None:
            raise ContainerHostRefused("Set LAUNCHPLANE_STORAGE_DATASET to the product-data filesystem delegated to this host.")
        return self.storage

    def volumes_match(self, found: DataSet, options: dict[str, dict[str, str] | None]) -> bool:
        storage = self.lane_storage()
        path = storage.volume_directory(found.data_set, copied=found.copy_of is not None)

        def expected(part: str) -> dict[str, str]:
            if found.release_copy and found.copy_of is not None:
                return storage.overlay_options(found.copy_of, found.data_set, part)
            return {"type": "none", "o": "bind", "device": str(path / part)}

        return bool(found.volumes) and all(
            options.get(volume) == expected(part)
            for part, volumes in (("database", found.volumes), ("files", found.files))
            for volume in volumes
        )

    def create_data_set_volume(
        self,
        product: str,
        lane: str,
        data_set: str,
        files: bool = False,
        copy_of: str | None = None,
        generation: str | None = None,
        release_copy: bool = False,
    ) -> None:
        part = "files" if files else "database"
        marks = {PART_LABEL: "files"} if files else {}
        with attempting(f"Making the {part} volume of the data set {data_set}", self.address):
            copy = {} if copy_of is None else {COPY_OF_LABEL: copy_of}
            labels = data_set_labels(product, lane, data_set) | marks | copy | stamp_of(generation)
            if release_copy and generation:
                labels[RELEASE_COPY_LABEL] = generation
            options = self.lane_storage().volume_options(
                product, lane, data_set, part, fresh=copy_of is None, overlay_source=copy_of if release_copy else None
            )
            name = data_volume_name(data_set, files)
            volume = self.client.volumes.create(name, driver="local", driver_opts=options, labels=labels)
            if volume.attrs.get("Options") != options or volume.attrs.get("Labels") != labels:
                raise ContainerHostRefused(f"The existing volume {name} has another owner or backing directory.")
            # A copy's own network says that its data is there, so it comes later, when the site is closed. A server can be
            # out of networks by then, so one is held for a release's copy from here, while the site is still open.
            if release_copy:
                self.ensure_network(held_network(data_set), quiet=True)

    def require_idle_storage(
        self, data_set: str, volumes: tuple[str, ...], *, stopped_too: bool = False, files_only: bool = False
    ) -> None:
        directory = self.lane_storage().directory(data_set)
        if files_only:
            directory /= "plain/files"
        with attempting(f"Looking for what still uses the data set {data_set}", self.address):
            containers = container_summaries(self.client.api.containers(all=stopped_too))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            listed = checked(DOCKER_VOLUME_LIST, self.client.api.volumes(), "volume list").volumes or []  # pyright: ignore[reportUnknownMemberType]
        devices = {item.name: (item.options or {}).get("device") for item in listed if item.driver == "local"}
        for container in containers:
            for mount in container.mounts:
                backing = devices.get(mount.name or "") or mount.source
                path = PurePosixPath(backing)
                holds_parent = mount.writable and container.state != "exited" and directory.is_relative_to(path)
                is_helper = path == DATA and container.image.startswith(STORAGE_HELPERS)
                if holds_parent and is_helper and (scopes := container.labels.get(STORAGE_PATHS)):
                    holds_parent = any(
                        directory.is_relative_to(scope) or scope.is_relative_to(directory)
                        for scope in map(PurePosixPath, scopes.split(":"))
                    )
                if mount.name in volumes or path.is_relative_to(directory) or holds_parent:
                    raise ContainerHostRefused(
                        f"{container.name} holds a mount on data set {data_set}; its storage is still in use."
                    )

    def clone_data_set(self, copy: CloneDataSet) -> None:
        with attempting(f"Cloning the data set {copy.source} to {copy.destination}", self.address):
            self.require_idle_storage(copy.source, copy.volumes)
            self.lane_storage().clone(copy)

    def overlay_step(self, step: OverlayStep) -> None:
        storage = self.lane_storage()
        for data_set in (step.destination, step.source):
            volumes = tuple(data_volume_name(data_set, files) for files in (False, True))
            self.require_idle_storage(data_set, volumes)
        if step.operation != "seal":
            storage.overlay(step.operation, step.source, step.destination)
            return
        facts = step.facts
        if facts is None or facts.data_set != step.source:
            raise ContainerHostRefused("Could not identify the data to snapshot before the merge.")
        snapshot = facts.snapshot_name
        if facts.lane == "production":
            self.require_merge_snapshot(snapshot, facts)
        for part in ("database", "files") if facts.files else ("database",):
            storage.overlay("seal", step.source, step.destination, part, snapshot)
        storage.overlay("seal-all", step.source, step.destination, snapshot)

    def require_merge_snapshot(self, snapshot: str, facts: BackupFacts) -> None:
        storage = self.lane_storage()
        try:
            guest = self.open_guest_backup()
            if guest is None:
                raise ContainerHostRefused("Could not identify the LXC to snapshot before the merge.")
            guest.bind_data_volume(storage.filesystem())
            if guest.release_archive(facts) is None:
                raise ContainerHostRefused("Could not confirm the release's PBS backup before the merge.")
            guest.check_snapshot(snapshot, facts, guest.snapshot(snapshot, facts))
        except GuestBackupUnavailable:
            raise
        except (GuestBackupError, OSError) as error:
            raise ContainerHostRefused(str(error)) from error

    def restore_data_set(
        self,
        restore: RestoreDataSet,
        guest: GuestBackup | None = None,
        *,
        legacy: Iterable[bytes] | None = None,
        sharing: str | None = None,
    ) -> None:
        self.check_restore_source(restore, legacy is not None)
        self.discard_restores(restore.product, restore.lane, restore.generation)
        self.require_idle_storage(restore.data_set, (), stopped_too=True)
        storage = self.lane_storage()
        storage.prepare_restore(restore.snapshot, restore.lane, restore.data_set, restore.generation)
        try:
            self.prepare_restore_network(restore)
            if legacy is not None:
                storage.restore(restore.snapshot, restore.lane, restore.data_set, legacy)
            elif restore.snapshot.facts.lane == "production":
                if guest is None:
                    raise ContainerHostRefused("The restore needs the production LXC's existing PBS connection.")
                self.restore_production(restore, guest, sharing if restore.snapshot.facts.files else None)
            else:
                storage.restore(restore.snapshot, restore.lane, restore.data_set, None)
            if restore.scrub_odoo_files and restore.snapshot.facts.files:
                self.scrub_odoo_files(restore.product, restore.lane, restore.data_set)
            for files in (False, True) if restore.snapshot.facts.files else (False,):
                self.create_data_set_volume(restore.product, restore.lane, restore.data_set, files, generation=restore.generation)
        except Exception:
            self.discard_restores(restore.product, restore.lane, restore.generation, only=restore.data_set)
            raise

    # Sharing only saves room. The backup holds every file, so whatever sharing runs into must not stop the restore.
    def restore_production(self, restore: RestoreDataSet, guest: GuestBackup, sharing: str | None) -> None:
        storage, snapshot, lane, name = self.lane_storage(), restore.snapshot, restore.lane, restore.data_set
        if sharing is not None:
            try:
                shared = storage.share_saved_files(sharing, name, f"{restore.product}/{lane}")
                with guest.restore_data(snapshot) as archive:
                    storage.restore(snapshot, lane, name, archive, shared)
            except ContainerHostRefused:
                storage.prepare_restore(snapshot, lane, name, restore.generation)
            else:
                return
        with guest.restore_data(snapshot) as archive:
            storage.restore(snapshot, lane, name, archive)

    @staticmethod
    def check_restore_source(restore: RestoreDataSet, has_legacy_stream: bool) -> None:
        production_data = restore.snapshot.facts.lane in ("production", LEGACY_SOURCE)
        if restore.snapshot.facts.product != restore.product:
            raise ContainerHostRefused("The backup belongs to a different product.")
        if production_data and (restore.lane != "testing" or not restore.scrub_odoo_files):
            raise ContainerHostRefused("Production data must enter testing through the private scrub path.")
        if restore.snapshot.facts.lane not in ("production", "testing", LEGACY_SOURCE):
            raise ContainerHostRefused("The restore needs a checked production archive or testing preview source.")
        if has_legacy_stream != (restore.snapshot.facts.lane == LEGACY_SOURCE):
            raise ContainerHostRefused("A legacy restore needs the staged database and filestore.")

    def prepare_restore_network(self, restore: RestoreDataSet) -> None:
        network = data_network_name(restore.data_set)
        with attempting(f"Opening the restored data set {restore.data_set}", self.address):
            try:
                found = self.client.networks.get(network)
            except NotFound:
                self.create_data_set_network(restore.product, restore.lane, restore.data_set, restore.generation)
            else:
                labels = data_set_labels(restore.product, restore.lane, restore.data_set) | stamp_of(restore.generation)
                known = checked(DOCKER_NETWORK, found.attrs, "restored data set network")
                if found.attrs.get("Labels") != labels or not is_quiet(known):
                    raise ContainerHostRefused("The restored data set network belongs to a different operation.")

    def discard_restores(
        self,
        product: str,
        lane: str,
        generation: str,
        *,
        only: str | None = None,
        other_than: str | None = None,
        on_result: Callable[[str, str | None], None] | None = None,
    ) -> set[str]:
        storage = self.lane_storage()
        attempts = [
            name
            for name in storage.restore_attempts(product, lane, generation)
            if name != other_than and (only is None or name == only)
        ]
        if not attempts:
            return set()
        observed = self.read_for_move((product, lane))
        parts = (*observed.instances, *observed.background_services)
        pairs = {item.data_set: item for item in observed.data_sets}
        removed: set[str] = set()
        for name in attempts:
            if any(part.data_set == name for part in parts if not isinstance(part, RunningInstance) or not part.is_update):
                continue
            try:
                for writer in observed.instances:
                    if writer.data_set == name and writer.is_update:
                        self.retire_instance(writer.container)
                self.fence_file_scrub(str(storage.directory(name)))
                found = pairs.get(name)
                self.delete_data_set(
                    found or DataSet(product=product, lane=lane, data_set=name, networks=(), volumes=(), databases=()),
                    automatic=True,
                )
            except (ContainerHostRefused, NoAnswer) as error:
                if on_result is None:
                    raise
                on_result(name, str(error))
                continue
            removed.add(name)
            if on_result is not None:
                on_result(name, None)
        return removed

    def fence_file_scrub(self, directory: str) -> None:
        filters: dict[str, str | list[str] | bool] = {"label": f"{SCRUB_PATH}={directory}"}
        with attempting(f"Stopping the earlier file scrub of {directory}", self.address):
            helpers = container_summaries(self.client.api.containers(all=True, filters=filters))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        for helper in helpers:
            if helper.image.startswith(STORAGE_HELPERS):
                with attempting(f"Removing the earlier helper {helper.name}", self.address), suppress(NotFound):
                    self.client.api.remove_container(helper.id, force=True)

    def scrub_odoo_files(self, product: str, lane: str, data_set: str) -> None:
        from launchplane.odoo import SCRUB_FILES

        self.require_idle_storage(data_set, (), stopped_too=True, files_only=True)
        storage = self.lane_storage()
        if storage.owner(data_set) != f"{product}/{lane}":
            raise ContainerHostRefused(f"The files mount of {data_set} could not be verified before scrubbing it.")
        storage.run("scrub-files", SCRUB_FILES, str(storage.directory(data_set)))

    def database_write_position(self, container: str) -> str:
        result = self.run_in(
            container,
            [
                "psql",
                "-XAt",
                "-U",
                "postgres",
                "-d",
                DATABASE_NAME,
                "-c",
                (
                    "SELECT system_identifier, extract(epoch FROM pg_postmaster_start_time()), "
                    "pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0') FROM pg_control_system() "
                    "WHERE NOT EXISTS (SELECT FROM pg_class WHERE relpersistence = 'u') "
                    "AND NOT EXISTS (SELECT FROM pg_prepared_xacts)"
                ),
            ],
        )
        position = f"{container} {result.output.strip()}"
        if not result.succeeded or not WRITE_POSITION.fullmatch(position):
            raise ContainerHostError("The candidate database cannot establish a write position for safe rollback.")
        return position

    def create_database(
        self,
        product: str,
        lane: str,
        data_set: str,
        network: str,
        volume: str,
        image: str,
        *,
        address: str | None = None,
        limit: Limit | None = None,
    ) -> None:
        with attempting(f"Making the database of the data set {data_set}", self.address):
            throwaway_password = new_password()
            self.secrets.note([throwaway_password])
            options = database_options(product, lane, data_set, network, volume, image, address)
            if limit:
                options = replace(options, limit=limit, command=limit.postgres())
            self.images.ensure(image)
            self.start_set_up(self.create(replace(options, environment=server_environment(throwaway_password))))

    def start_database(self, container: str) -> None:
        with attempting(f"Starting the database {container}", self.address):
            self.start_set_up(self.client.containers.get(container))

    # A server made and never started has no set-up yet, and one with data does not run it again.
    @staticmethod
    def start_set_up(database: Container) -> None:
        script = FIRST_SET_UP_SCRIPT if database.labels[DATA_SET_LABEL].startswith("first-") else SET_UP_SCRIPT
        database.put_archive(str(SET_UP_PATH.parent), tar_of(SET_UP_PATH.name, script.encode()))  # pyright: ignore[reportUnknownMemberType]
        database.start()

    @staticmethod
    def container_file(database: Container, path: PurePosixPath) -> bytes | None:
        try:
            chunks, _ = database.get_archive(str(path))  # pyright: ignore[reportUnknownMemberType]
        except NotFound:
            return None
        file = files_in(b"".join(chunks)).get(path.name)
        if file is None:
            raise ContainerHostError(f"Docker did not return the file {path} from {database.name}.")
        return file[0]

    def postgres_file(self, database: Container, name: str) -> bytes | None:
        details = checked(DOCKER_CONTAINER_DETAILS, database.attrs, f"description of {database.name}")
        directory = variable_value(details.config.environment or [], "PGDATA")
        if not directory or not PurePosixPath(directory).is_absolute():
            raise ContainerHostError(f"The database {database.name} does not name its PostgreSQL data directory.")
        return self.container_file(database, PurePosixPath(directory) / name)

    def stop_incomplete_database(self, found: DataSetDatabase) -> bool:
        if found.state not in (InstanceState.STOPPED, InstanceState.RESTARTING):
            return False
        database = self.client.containers.get(found.container)
        if database.status not in (*STOPPED, "restarting"):
            return False
        if self.postgres_file(database, SET_UP_COMPLETE) is not None:
            return False
        database.stop(timeout=DATABASE_STOP_GRACE_SECONDS)
        return True

    def start_part(self, container: str, by: Witness = NOBODY) -> None:
        with attempting(f"Starting {container}", self.address):
            found = self.client.containers.get(container)
            # Labels never change, so only a bot waits for bot_starts, and it reads its state again once it holds it.
            with self.bot_starts if TESTING_STATE in found.labels else nullcontext():
                if TESTING_STATE in found.labels:
                    found.reload()
                    product = found.labels[TESTING_STATE]
                    lane = found.labels.get(LANE_LABEL, "")
                    if found.labels.get(PRODUCT_LABEL) != product:
                        raise ContainerHostRefused(f"Cannot confirm the bot's product on {container}.")
                    private = self.bot_lane_inputs(product, lane, found.labels.get(BOT_SETTINGS_LABEL))
                    volume = self.bot_volume(product, private, production=lane == "production")
                    match found.attrs.get("Mounts"):
                        case [{"Type": "volume", "Name": name, "Destination": destination, "RW": True}] if (name, destination) == (
                            volume,
                            BOT_STATE,
                        ):
                            private["DISCORD_BLUE_STATE_DIR"] = BOT_STATE
                        case _:
                            raise ContainerHostRefused(f"Cannot confirm the bot state mount on {container}. Check its volume.")
                    environment = checked(DOCKER_CONTAINER_DETAILS, found.attrs, "bot identity").config.environment or []
                    delivered = found.labels.get(SECRET_VARIABLES_LABEL, "").split(",")
                    if any(variable_value(environment, key) != value for key, value in private.items()) or any(
                        key in delivered and key not in private for key in BOT_OPTIONAL_INPUTS
                    ):
                        raise ContainerHostRefused(f"{container} has stale bot settings. Replace it with the approved build.")
                    if found.attrs.get("Config", {}).get("Entrypoint") not in (list(FRESH_BOT_START), list(PREVIOUS_BOT_START)):
                        raise ContainerHostRefused(f"{container} would not start fresh. Replace it with a new move of its build.")
                    if found.status in STOPPED:
                        self.refuse_shared_lane_identity(product, lane, private)
                        self.refuse_running_identity(private, container)
                        self.bot_egress(product, lane, volume, container)
                with sent(by, "start", container, already=found.status == "running"):
                    found.start()

    def stop_part(self, container: str, by: Witness = NOBODY) -> None:
        self.stop(container, RETIRE_GRACE_SECONDS, by)

    def stop_database(self, container: str) -> None:
        self.stop(container, DATABASE_STOP_GRACE_SECONDS)

    def stop(self, container: str, grace_seconds: int, by: Witness = NOBODY) -> None:
        with attempting(f"Stopping {container}", self.address):
            found = self.find_container(container)
            if found is not None:
                with sent(by, "stop", container, already=found.status in STOPPED):
                    found.stop(timeout=BOT_GRACE_SECONDS if TESTING_STATE in found.labels else grace_seconds)

    def await_database(self, container: str) -> None:
        started = self.clock()
        while not (result := self.run_in(container, READY_COMMAND)).succeeded:
            if self.clock() - started >= DATABASE_DEADLINE_SECONDS:
                raise ContainerHostError(
                    f"The database {container} did not accept connections within {DATABASE_DEADLINE_SECONDS} s "
                    f"of being asked: {result.output or 'no answer'}. Its last log lines:\n{self.read_log_tail(container)}"
                )
            self.sleep(POLL_SECONDS)

    def delete_data_set(self, found: DataSet, *, automatic: bool = False) -> None:
        with attempting(f"Deleting the data set {found.data_set}", self.address):
            if automatic and self.storage is not None:
                self.storage.require_not_kept(found)
            if found.initializer:
                self.retire_container(found.initializer)
            for part in found.databases:
                self.retire_container(part.container)
            for name in (held_network(found.data_set), *(network.name for network in found.networks)):
                self.remove_network(name)
            if self.storage is not None:
                self.require_idle_storage(found.data_set, (*found.volumes, *found.files), stopped_too=True)
                self.storage.remove(found)
            # Last, since a copy is known as one by its volumes: one Docker refuses to delete whole is still read as a copy.
            for volume in (*found.volumes, *found.files, *([found.set_aside] if found.unfinished and found.set_aside else [])):
                with suppress(NotFound):
                    self.client.volumes.get(volume).remove()

    # A database server is retired with nobody told: only a command for a lane's instance or background service has a line.
    def retire_container(self, container: str, by: Witness = NOBODY) -> None:
        found = self.find_container(container)
        if found is None:
            by.sending("remove", container)(Said.ALREADY, None)
            return
        with sent(by, "stop", container, already=found.status in STOPPED):
            found.stop(timeout=BOT_GRACE_SECONDS if TESTING_STATE in found.labels else RETIRE_GRACE_SECONDS)
        if found.labels.get(PART_LABEL) == "web" and found.labels.get(LANE_LABEL) == "production":
            with suppress(NotFound):
                self.client.networks.get(live_network(container)).remove()
        private = found.labels.get(ODOO_PRIVATE_VOLUME)
        with sent(by, "remove", container):
            found.remove()
        if private:
            with suppress(NotFound):
                volume = self.client.volumes.get(private)
                known = checked(TypeAdapter(DockerVolumeSummary), volume.attrs, "retired Odoo private volume")
                if odoo_private_owner(known) == container:
                    volume.remove()

    def retire_instance(self, container: str, by: Witness = NOBODY) -> None:
        with attempting(f"Stopping and removing {container}", self.address):
            helper = self.find_container(egress_name(container))
            self.retire_container(container, by)
            if helper is not None and helper.labels.get(EGRESS_STAMP):
                with suppress(NotFound):
                    helper.remove(force=True)
                with suppress(NotFound):
                    self.client.networks.get(egress_name(container)).remove()

    # A read that fails is answered as unread and nothing is removed. A removal that fails is raised.
    def remove_unheld_logins(self, database: str, by: Witness = NOBODY, *, release_copy_of: str | None = None) -> Unread | None:
        try:
            with attempting(f"Reading the logins of the database {database} and who holds them", self.address):
                unheld = self.logins.unheld(database, release_copy_of=release_copy_of)
        except ContainerHostError as error:
            return Unread(asked=f"Which logins of the database {database} no container holds", why=str(error))
        with attempting(f"Removing the logins no container holds from the database {database}", self.address):
            self.logins.remove(database, unheld, by)
        return None

    # How often Docker has started the container again by itself since it was started: its first process is the one
    # that runs only while this is 0.
    def restarts(self, container: str) -> int:
        with attempting(f"Reading how often Docker started {container} again", self.address):
            return checked(DOCKER_CONTAINER_DETAILS, self.describe(container), f"description of {container}").restart_count

    def site_lane_said_by(self, container: str) -> str | None:
        with attempting(f"Reading which lane {container} says it is on", self.address):
            details = checked(DOCKER_CONTAINER_DETAILS, self.describe(container), f"description of {container}")
        return variable_value(details.config.environment or [], SITE_LANE_VARIABLE)

    def read_log_since(self, container: str, since: datetime) -> str:
        with attempting(f"Reading the log of {container}", self.address):
            found = self.find_container(container)
            return found.logs(since=since).decode(errors="replace") if found is not None else ""

    def read_log_tail(self, container: str, *, lines: int = LOG_TAIL_LINES) -> str:
        with attempting(f"Reading the log of {container}", self.address):
            found = self.find_container(container)
            return visible_log_tail(found, lines=lines) if found is not None else ""

    def prepare_helper(self, helper: HelperContainer) -> None:
        if helper.outside_network is not None:
            self.ensure_network(helper.outside_network, quiet=False)
        for network in helper.quiet_networks:
            self.ensure_network(network, quiet=True)
        self.images.ensure(helper.image)

    def ensure_helper(self, helper: HelperContainer) -> None:
        with attempting(f"Starting Launchplane's own container {helper.container}", self.address):
            found = self.find_container(helper.container)
            if found is None:
                self.prepare_helper(helper)
                try:
                    found = self.create(helper_options(helper))
                except APIError as error:
                    if error.status_code != HTTPStatus.CONFLICT:
                        raise
                    found = self.find_container(helper.container)
                    if found is None:
                        raise ContainerHostError(f"Docker reserved {helper.container} but cannot describe it yet.") from error
            if found.status != "running":
                found.start()

    @observing()
    def is_running(self, container: str) -> bool:
        with attempting(f"Reading the state of {container}", self.address):
            found = self.find_container(container)
            return found is not None and found.status == "running"

    async def check_addresses[T](
        self, container: str, addresses: Collection[str], check: AddressCheck[T], deadline: float
    ) -> dict[str, T]:
        pending = iter(addresses)
        answers: dict[str, T] = {}

        async def check_next(execute: RunCheck) -> None:
            for address in pending:
                answers[address] = await check(address, execute)

        remaining = inventory_time_left(deadline, "checking web addresses")

        async def run(command: list[str]) -> CommandResult:
            return await run_check(self, container, command, deadline)

        try:
            async with asyncio.timeout(remaining):
                try:
                    async with asyncio.TaskGroup() as group:
                        for _ in range(min(ADDRESS_CHECKS_AT_ONCE, len(addresses))):
                            # noinspection PyAsyncCall
                            group.create_task(check_next(run))
                except* (OSError, ContainerHostError) as errors:
                    raise ContainerHostError(f"Checking web addresses in {container} failed: {errors.exceptions[0]}") from errors
        except TimeoutError:
            raise InventoryDeadline("The inventory deadline expired while checking web addresses. Read the host again.") from None
        return answers

    def run_in(self, container: str, command: list[str]) -> CommandResult:
        with attempting(f"Running {command[0]} in {container}", self.address):
            return self.command_result_in(container, command)

    # Each of the `columns` by name, with the query that reads it. The values pass through the scanner and are kept nowhere.
    def columns_with_keys(self, database: str, columns: list[tuple[str, str]]) -> list[str]:
        def read(query: str, scanner: LineCounter) -> None:
            made = self.client.api.exec_create(database, psql_command(Ask(query)))  # pyright: ignore[reportUnknownMemberType]
            asked = made["Id"]
            for output, _ in self.client.api.exec_start(asked, stream=True, demux=True):
                scanner.write(output or b"")
            if self.client.api.exec_inspect(asked)["ExitCode"] != 0:
                unread = "A column of the copy could not be read."
                raise SecretScanUnavailable(unread)

        with attempting(f"Scanning the copy in {database} for keys", self.address):
            try:
                found = scan_fields(columns, read, binary=GITLEAKS, config=SCANNER_CONFIG, timeout=RUN_ONCE_DEADLINE_SECONDS)
            except SecretScanUnavailable as error:
                raise ContainerHostRefused(str(error)) from None
        return sorted({finding.field for finding in found})

    def command_result_in(self, container: str, command: list[str]) -> CommandResult:
        if self.restricted:
            return command_by_name(self.client, container, command)
        return command_result(self.client.containers.get(container), command)

    def read_folder(self, container: str, folder: PurePosixPath) -> dict[str, FileRead]:
        with attempting(f"Reading {folder} in {container}", self.address):
            found = self.find_container(container)
            if found is None:
                return {}
            try:
                if self.restricted:
                    chunks, _ = self.client.api.get_archive(container, str(folder))  # pyright: ignore[reportUnknownMemberType]
                else:
                    chunks, _ = found.get_archive(str(folder))
            except NotFound:
                return {}
            return {
                name: FileRead(content.decode(), changed_at) for name, (content, changed_at) in files_in(b"".join(chunks)).items()
            }
