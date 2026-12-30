from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Final

from pydantic import BaseModel

from launchplane.control_roles import (
    BACKGROUND_ROLES,
    ControlRoleScope,
    ControlScopes,
    control_background_name,
    control_role_of,
)
from launchplane.data_set import DATA_PATH
from launchplane.instance import (
    BACK_SOON,
    BOT_STATE,
    LANE_NETWORK,
    PREVIEW,
    Conflicting,
    DataSet,
    DataSetDatabase,
    FirstStartState,
    InstanceState,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    Mount,
    PageFailure,
    PageState,
    Reading,
    RouteStatus,
    RunningBackgroundService,
    RunningInstance,
    Stamp,
    Unread,
    WrittenRoute,
    bot_testing_volume,
    live_network,
    odoo_private_mount,
    production_bot_volume,
    web_address_of,
)
from launchplane.job_egress import egress_name
from launchplane.product import Product, ProductError

BACKGROUND_SERVICE_STEADY_SECONDS: Final = 3.0


class Work(StrEnum):
    MOVE = "moving"
    REFRESH = "refreshing"
    CHECK = "checking"
    RETIRE = "retiring"
    BEGIN_MAINTENANCE = "beginning maintenance"
    END_MAINTENANCE = "ending maintenance"
    RESTART = "restarting web"
    COPY = "copying"

    @property
    def switches_route(self) -> bool:
        # A check stops before its switch, and is fenced and cancelled like the work it stops short of.
        return self in (Work.MOVE, Work.REFRESH, Work.CHECK)


class Kind(StrEnum):
    UNREAD = "could not be read"
    STAMP_UNREAD = "says a generation made it that is none"
    NO_VISITORS = "no instance receives visitors"
    PROXY_STOPPED = "the proxy is not running"
    ROUTE_NOT_LOADED = "the proxy has not loaded the routes file"
    ROUTE_DISABLED = "the proxy reports the route not enabled"
    BRIDGE_CLOSED = "the proxy has not opened the declared bridge"
    ROUTE_UNREAD = "the routes file is not one Launchplane writes"
    ROUTES_CONFLICT = "the proxy has more than one route for the web address"
    PUBLIC_PAGE = "public page verification"
    PAGE_NOT_CHECKED = "public page not checked yet"
    NOT_ANSWERING = "the web address does not answer"
    BACK_SOON_STOPPED = "the back soon page is not running"
    NO_BUILD = "no build label"
    STOPPED = "stopped"
    NOT_RUNNING = "neither running nor stopped"
    STILL_UP = "not stopped for maintenance"
    KILLED = "did not stop cleanly"
    WRONG_DATA_SET = "labelled for a data set it cannot have"
    MISPLACED = "attached or mounted where it must not be"
    BESIDE = "beside the active instance"
    UNWANTED = "a background service the product has none of"
    NO_BACKGROUND_SERVICE = "no background service"
    DOUBLED = "more than one"
    OF_ANOTHER_INSTANCE = "of another instance"
    OF_NO_ACTIVE_INSTANCE = "of an instance that receives no visitors"
    OF_ANOTHER_BUILD = "of another build"
    UNSTEADY = "not yet up as long as it must stay up"
    NO_NETWORK = "no network"
    NO_VOLUME = "no volume"
    NO_FILES = "no files volume"
    NOT_ITS_BUILD = "runs an image that is not its build"
    NO_DATABASE = "no database server"
    NOT_QUIET = "network not quiet"
    NOT_ACCEPTING = "does not accept connections"
    NOT_ASKED = "not asked whether it accepts connections"
    LOGINS_UNREAD = "logins could not be read"
    LOGIN_UNHELD = "a login no container holds"


LOGIN_KINDS: Final = {Kind.LOGINS_UNREAD, Kind.LOGIN_UNHELD}


class Weight(Enum):
    # Wrong whatever a call is doing.
    FAULT = auto()
    # Wrong, and under way while a call is at work on the lane.
    WRONG = auto()
    # A state a call passes through: under way while one is at work, left unfinished when none is.
    UNFINISHED = auto()
    UNREAD = auto()
    CONFLICT = auto()


# An unread answer and a conflicting one are each shown in their own word, whatever a call is doing.
class Shown(StrEnum):
    WRONG = "wrong"
    UNDER_WAY = "under way"
    LEFT_UNFINISHED = "left unfinished"
    UNREAD = "could not be read"
    CONFLICTING = "conflicting"


class Standing(StrEnum):
    GOOD = "good"
    WRONG = "wrong"
    ON_PURPOSE = "on purpose"
    UNREAD = "could not be read"
    CONFLICTING = "conflicting"


class Condition(StrEnum):
    GOOD = "good"
    IN_MAINTENANCE = "in maintenance"
    ENTERING_MAINTENANCE = "entering maintenance"
    UNDER_WAY = "work under way"
    UNFINISHED = "unfinished"
    WRONG = "wrong"
    UNREAD = "could not be read"
    CONFLICTING = "conflicting"


@dataclass(frozen=True)
class Found:
    weight: Weight
    subject: str
    kind: Kind
    sentence: str


class Finding(BaseModel, frozen=True):
    subject: str
    kind: Kind
    sentence: str
    shown: Shown


@dataclass(frozen=True)
class Judgement:
    lane: LaneReading
    work: Work | None
    condition: Condition
    findings: tuple[Finding, ...]
    parts: Mapping[str, Standing]
    control_roles: ControlScopes | None = None

    def requires_production_services(self, product: Product) -> bool:
        return self.control_roles is not None or product.has_production_jobs(self.lane.lane)

    def about(self, subjects: Collection[str]) -> list[Finding]:
        return [finding for finding in self.findings if finding.subject in subjects]

    def of_kind(self, *kinds: Kind) -> list[Finding]:
        return [finding for finding in self.findings if finding.kind in kinds]

    # Why the lane is not as it was before a release: a stamp that is unread or its own, or logins untold or without a holder.
    def left_by(self, generation: str) -> list[str]:
        made = [part.generation for part in (*self.lane.instances, *self.lane.background_services, *self.lane.data_sets)]
        unread = [str(stamp) for stamp in made if not isinstance(stamp, str | None)]
        logins = [finding.sentence for finding in self.of_kind(*LOGIN_KINDS, Kind.NOT_ACCEPTING, Kind.NOT_ASKED)]
        return [*unread, *logins, *(["A part its release made is on the lane"] * (generation in made))]

    # What is wrong with the instance itself. Starting another in its place does not make a web address answer.
    def about_instance(self, instance: RunningInstance) -> list[Finding]:
        return [finding for finding in self.about({instance.container}) if finding.kind not in {Kind.BESIDE, Kind.NOT_ANSWERING}]

    # Its logins are settled last, so they do not stand in the way of using it.
    def about_data_set(self, found: DataSet | None) -> list[Finding]:
        return [finding for finding in self.about(subjects_of(found)) if finding.kind not in LOGIN_KINDS]

    def about_background_services(self) -> list[Finding]:
        containers = {running.container for running in self.lane.background_services}
        return [finding for finding in self.findings if finding.subject in containers or finding.kind == Kind.NO_BACKGROUND_SERVICE]

    def shown_as(self, *shown: Shown) -> list[str]:
        return [finding.sentence for finding in self.findings if finding.shown in shown]


def subjects_of(found: DataSet | None) -> set[str]:
    return set() if found is None else {found.data_set, *(database.container for database in found.databases)}


def bot_mount(product: str, *, production: bool = False) -> Mount:
    return Mount(source=production_bot_volume(product) if production else bot_testing_volume(product), path=BOT_STATE)


def bot_mount_of(part: RunningInstance) -> Mount:
    return bot_mount(part.product, production=part.lane == "production")


@dataclass(frozen=True)
class Judged:
    lane: LaneReading
    product: Product | None
    stopped_is_meant: bool
    serving: RunningInstance | None
    control_roles: ControlScopes | None = None

    def control_scope(self, owner: RunningInstance, part: RunningInstance | RunningBackgroundService) -> ControlRoleScope | None:
        if self.control_roles is None or owner.is_update:
            return None
        role = control_role_of(owner.container, part.container) if isinstance(part, RunningBackgroundService) else "odoo"
        return self.control_roles.for_instance(role, owner.container, part.container, part.mounts, part.networks)

    def network_names(self, data_set: str | None) -> set[str]:
        found = self.lane.data_set(data_set)
        return set() if found is None else {network.name for network in found.networks}

    # Beside the data set the lane serves from, one no instance runs against is kept, and its server is meant to be stopped.
    def is_kept_offline(self, data_set: str) -> bool:
        used = {instance.data_set for instance in self.lane.instances}
        return self.serving is not None and data_set not in used

    # Where the product keeps files: its data set's files volume, mounted in the instance.
    def files_mounts(self, data_set: str | None) -> tuple[Mount, ...]:
        found, path = self.lane.data_set(data_set), None if self.product is None else self.product.run.files
        return () if found is None or path is None else tuple(Mount(source=volume, path=path) for volume in found.files)

    def private_mounts(
        self, container: str, mounts: tuple[Mount, ...], revision: str | None, *, jobs: bool = False
    ) -> tuple[Mount, ...]:
        product = self.product
        if self.lane.lane != "production" or not (product and product.odoo):
            return ()
        expected = odoo_private_mount(container)
        if revision != product.settings_revision:
            return (expected,) if expected in mounts else ()
        declared = product.odoo.production_secrets
        if jobs and (production_jobs := product.odoo.production_jobs) is not None:
            declared = tuple(production_jobs.settings.values())
        return (expected,) if product.odoo_bundle and declared else ()


type Part = RunningInstance | RunningBackgroundService | DataSetDatabase


def attachment_findings(part: str, item: Part, expected: set[str], of: Judged, web: RunningInstance | None = None) -> list[Found]:
    subject, lane = item.container, of.lane
    attached: tuple[str, ...] = item.networks
    outside = None
    if (
        web
        and lane.lane == "production"
        and not web.is_update
        and of.product
        and not of.product.single_instance
        and of.control_roles is None
    ):
        outside = live_network(web.container)
        if outside in web.networks:
            expected.add(outside)
    extra: list[str] = sorted(set(attached) - expected)
    missing = sorted(expected - set(attached))
    control = (
        of.control_scope(web, item) if web is not None and isinstance(item, RunningInstance | RunningBackgroundService) else None
    )
    control_networks = control.networks if control is not None else ()
    reaching_out = sorted(
        name for name in attached if lane.network_quiet.get(name) is False and name != outside and name not in control_networks
    )
    unread: list[str] = sorted(name for name in attached if name not in lane.network_quiet)
    sentences = [
        *([f"{part} is attached to {', '.join(extra)}, which it must not be"] if extra else []),
        *([f"{part} is not attached to {', '.join(missing)}"] if missing else []),
        *([f"{part} can reach out through {', '.join(reaching_out)}"] if reaching_out else []),
    ]
    why = f"{part} is attached to {', '.join(unread)}, which was not among the networks read, so whether it can reach out is unknown"
    return [
        *[Found(Weight.FAULT, subject, Kind.MISPLACED, sentence) for sentence in sentences],
        *([Found(Weight.UNREAD, subject, Kind.UNREAD, why)] if unread else []),
    ]


def described(mounts: Counter[Mount]) -> str:
    return ", ".join(
        f"{mount.source} mounted at {mount.path}" + (f" {times} times" if times > 1 else "")
        for mount, times in sorted(mounts.items(), key=lambda counted: (counted[0].path, counted[0].source))
    )


def mount_findings(part: str, subject: str, mounts: tuple[Mount, ...], expected: tuple[Mount, ...]) -> list[Found]:
    extra = Counter(mounts) - Counter(expected)
    missing = Counter(expected) - Counter(mounts)
    sentences = [
        *([f"{part} has {described(extra)}, which it must not have"] if extra else []),
        *([f"{part} does not have {described(missing)}"] if missing else []),
    ]
    return [Found(Weight.FAULT, subject, Kind.MISPLACED, sentence) for sentence in sentences]


def state_findings(part: str, each: Part, of: Judged, when_stopped: Weight) -> list[Found]:
    if of.stopped_is_meant:
        if each.state == InstanceState.STOPPED:
            return []
        return [Found(Weight.WRONG, each.container, Kind.STILL_UP, f"{part} is {each.state} and must stop for maintenance")]
    if each.state == InstanceState.RUNNING:
        return []
    kind, weight = (Kind.STOPPED, when_stopped) if each.state == InstanceState.STOPPED else (Kind.NOT_RUNNING, Weight.WRONG)
    return [Found(weight, each.container, kind, f"{part} is {each.state}")]


def data_set_label_findings(part: str, instance: RunningInstance, of: Judged) -> list[Found]:
    if of.product is None:
        return []
    if of.product.database is None:
        sentence = (
            None if instance.data_set is None else f"{part} runs against the data set {instance.data_set}; the product has none"
        )
    elif instance.data_set is None:
        sentence = f"{part} runs against no data set"
    elif of.lane.data_set(instance.data_set) is None:
        sentence = f"{part} runs against the data set {instance.data_set}, which is not on the host"
    else:
        sentence = None
    return [] if sentence is None else [Found(Weight.WRONG, instance.container, Kind.WRONG_DATA_SET, sentence)]


# A stamp that is not a generation is a fault of the part that carries it, and of nothing else on the host.
def stamp_findings(subject: str, stamp: Stamp | None) -> list[Found]:
    return [Found(Weight.FAULT, subject, Kind.STAMP_UNREAD, str(stamp))] if isinstance(stamp, Unread | Conflicting) else []


def instance_findings(instance: RunningInstance, of: Judged) -> list[Found]:
    part, subject = f"The {'update' if instance.is_update else 'instance'} {instance.container}", instance.container
    serves = of.serving is not None and of.serving.container == subject
    active, other = of.lane.active, instance.other_image
    beside = active is not None and active.container != subject
    # An update is on its data set's network alone: nobody is sent to it.
    of_the_lane: set[str] = set() if instance.is_update else {LANE_NETWORK}
    networks = of_the_lane | of.network_names(instance.data_set)
    control = of.control_scope(instance, instance)
    mounts = of.files_mounts(instance.data_set) + of.private_mounts(subject, instance.mounts, instance.settings_revision)
    if control is not None:
        networks.update(network for network in control.networks if network in instance.networks)
        mounts += control.mounts
    egress = egress_name(instance.container)
    # A preview may still hold the route to a sign-in the product stopped declaring. Its next version drops it.
    keeps_route = PREVIEW.fullmatch(of.lane.lane) or (
        of.lane.lane == "testing" and of.product and of.product.run.testing_web_endpoints
    )
    if (of.product and of.product.single_instance) or (serves and keeps_route and egress in instance.networks):
        networks.add(egress)
    return [
        *([Found(Weight.WRONG, subject, Kind.NO_BUILD, f"{part} does not say which build it is")] if instance.build is None else []),
        *stamp_findings(subject, instance.generation),
        *state_findings(part, instance, of, Weight.WRONG if serves else Weight.UNFINISHED),
        *data_set_label_findings(part, instance, of),
        *attachment_findings(part, instance, networks, of, instance),
        *mount_findings(
            part,
            subject,
            instance.mounts,
            (bot_mount_of(instance),) if of.product and of.product.single_instance else mounts,
        ),
        *([Found(Weight.UNFINISHED, subject, Kind.BESIDE, f"{part} runs beside the active one")] if beside else []),
        *([Found(Weight.FAULT, subject, Kind.NOT_ITS_BUILD, f"{part} runs {other}, which is not its build")] if other else []),
    ]


def doubled_parts(found: DataSet) -> list[str]:
    parts: dict[str, tuple[str, ...]] = {
        "networks": tuple(network.name for network in found.networks),
        "volumes": found.volumes,
        "files volumes": found.files,
        "database servers": tuple(database.container for database in found.databases),
    }
    return [f"{len(names)} {kind} ({', '.join(names)})" for kind, names in parts.items() if len(names) > 1]


def database_state_findings(part: str, database: DataSetDatabase, of: Judged, kept_offline: bool) -> list[Found]:
    subject = database.container
    if of.stopped_is_meant and database.state == InstanceState.STOPPED and database.exit_code != 0:
        sentence = f"{part} did not stop cleanly: it exited with code {database.exit_code}, so it was killed or it crashed"
        return [Found(Weight.FAULT, subject, Kind.KILLED, sentence)]
    if kept_offline and (database.state, database.exit_code) == (InstanceState.STOPPED, 0):
        return []
    if of.stopped_is_meant or database.state != InstanceState.RUNNING:
        return state_findings(part, database, of, Weight.UNFINISHED)
    if database.accepts_connections is None:
        return [Found(Weight.UNREAD, subject, Kind.NOT_ASKED, f"{part} was not asked whether it accepts connections")]
    if not database.accepts_connections:
        return [Found(Weight.UNFINISHED, subject, Kind.NOT_ACCEPTING, f"{part} does not accept connections")]
    return []


def database_findings(found: DataSet, database: DataSetDatabase, of: Judged) -> list[Found]:
    part, subject = f"The database {database.container}", database.container
    names = {network.name for network in found.networks}
    if of.product is None:
        mounted: list[Found] = []
    else:
        own = tuple(Mount(source=volume, path=DATA_PATH) for volume in found.volumes) if of.product.database is not None else ()
        mounted = mount_findings(part, subject, database.mounts, own)
    return [
        *database_state_findings(part, database, of, of.is_kept_offline(found.data_set)),
        *attachment_findings(part, database, names, of),
        *mounted,
    ]


def data_set_findings(found: DataSet, of: Judged) -> list[Found]:
    part, subject = f"The data set {found.data_set}", found.data_set
    doubled = [
        Found(Weight.WRONG, subject, Kind.DOUBLED, f"{part} has {parts} where it must have one") for parts in doubled_parts(found)
    ]
    if found.first_start_state() is FirstStartState.SET_ASIDE and not any(each.data_set == subject for each in of.lane.instances):
        return doubled
    missing = [
        (kind, word)
        for kind, word, parts in (
            (Kind.NO_NETWORK, "network", found.networks),
            (Kind.NO_VOLUME, "volume", found.volumes),
            (Kind.NO_DATABASE, "database", found.databases),
        )
        # A copy is kept offline: it has a network and a server only once something is to run on it.
        if not parts and (found.copy_of is None or found.networks or found.databases)
    ]
    if of.product is not None and of.product.run.files and not found.files and found.copy_of is None:
        missing.append((Kind.NO_FILES, "files volume"))
    storage = (
        [Found(Weight.UNREAD, subject, Kind.UNREAD, f"{part}'s storage could not be read. {found.storage_error}")]
        if found.storage_error and of.serving is not None and of.serving.data_set == subject
        else []
    )
    return [
        *stamp_findings(subject, found.generation),
        *doubled,
        *storage,
        *[Found(Weight.UNFINISHED, subject, kind, f"{part} has no {word}") for kind, word in missing],
        *[
            Found(Weight.WRONG, subject, Kind.NOT_QUIET, f"{part}'s network {network.name} is not quiet")
            for network in found.networks
            if not network.is_quiet
        ],
        *[finding for database in found.databases for finding in database_findings(found, database, of)],
    ]


def connection_findings(running: RunningBackgroundService, beside: RunningInstance, of: Judged) -> list[Found]:
    part, subject = f"The background service {running.container}", running.container
    data = of.lane.data_set(beside.data_set)
    expected = of.network_names(beside.data_set) if data is not None else {LANE_NETWORK}
    mounts: tuple[Mount, ...] = ()
    run = of.product.run if of.product else None
    jobs = of.product.jobs_for(of.lane.lane) if of.product else None
    if control := of.control_scope(beside, running):
        expected.update(control.networks)
        mounts = of.files_mounts(beside.data_set) + control.mounts
    elif run is not None and jobs is not None and data is not None:
        if jobs.endpoints:
            expected.add(egress_name(running.container))
        if run.files is not None and len(data.files) == 1:
            mounts = (Mount(source=data.files[0], path=run.files),)
    private = () if of.control_roles is not None else of.private_mounts(subject, running.mounts, beside.settings_revision, jobs=True)
    labelled = f"{part} says it runs against the data set {running.data_set}, not {beside.data_set}"
    return [
        *([] if running.data_set == beside.data_set else [Found(Weight.FAULT, subject, Kind.MISPLACED, labelled)]),
        *attachment_findings(part, running, expected, of, beside),
        *mount_findings(part, subject, running.mounts, mounts + private),
    ]


def steadiness_findings(part: str, running: RunningBackgroundService, of: Judged) -> list[Found]:
    if of.stopped_is_meant:
        return []
    if running.state != InstanceState.RUNNING or running.running_for_seconds is None:
        stopped = running.state == InstanceState.STOPPED
        kind, weight = (Kind.STOPPED, Weight.UNFINISHED) if stopped else (Kind.NOT_RUNNING, Weight.WRONG)
        return [Found(weight, running.container, kind, f"{part} is {running.state}")]
    if running.running_for_seconds < BACKGROUND_SERVICE_STEADY_SECONDS:
        sentence = (
            f"{part} has run {running.running_for_seconds:.1f} s of the {BACKGROUND_SERVICE_STEADY_SECONDS:g} s it must stay up"
        )
        return [Found(Weight.UNFINISHED, running.container, Kind.UNSTEADY, sentence)]
    return []


# Which instance a background service must belong to, and whether it does.
def belonging_findings(part: str, running: RunningBackgroundService, owner: RunningInstance | None, of: Judged) -> list[Found]:
    subject = running.container
    if owner is None:
        sentence = f"{part} belongs to {running.instance or 'no instance'}, which is not on the host"
        return [Found(Weight.WRONG, subject, Kind.OF_ANOTHER_INSTANCE, sentence)]
    if of.serving is None:
        # In maintenance no instance receiving visitors is meant, and which instance will again is not known of several.
        # Under two routers which instance receives them is not known, and is not said to be none.
        if of.lane.route.in_maintenance or isinstance(of.lane.route.loaded, Conflicting):
            return []
        sentence = f"{part} belongs to {owner.container}, which does not receive visitors: no instance does"
        return [Found(Weight.UNFINISHED, subject, Kind.OF_NO_ACTIVE_INSTANCE, sentence)]
    if owner.container != of.serving.container:
        sentence = f"{part} belongs to {owner.container}, not {of.serving.container}"
        return [Found(Weight.UNFINISHED, subject, Kind.OF_ANOTHER_INSTANCE, sentence)]
    if of.serving.build in (None, running.build):
        return []
    return [Found(Weight.WRONG, subject, Kind.OF_ANOTHER_BUILD, f"{part} runs {running.build}, not {of.serving.build}")]


# Each is judged for itself, however many the lane has: one more than it must have makes none of them good.
def one_background_service_findings(running: RunningBackgroundService, of: Judged) -> list[Found]:
    part = f"The background service {running.container}"
    owner = next((instance for instance in of.lane.instances if instance.container == running.instance), None)
    still_up = state_findings(part, running, of, Weight.UNFINISHED) if of.stopped_is_meant else []
    beside = owner or of.serving
    connected = [] if beside is None else connection_findings(running, beside, of)
    belonging = belonging_findings(part, running, owner, of)
    of_the_serving_instance = of.serving is not None and not belonging
    return [
        *stamp_findings(running.container, running.generation),
        *belonging,
        *still_up,
        *connected,
        *(steadiness_findings(part, running, of) if of_the_serving_instance else []),
    ]


def background_service_count_findings(containers: list[str], of: Judged) -> list[Found]:
    if of.serving is None or of.product is None:
        return []
    if of.control_roles is not None:
        expected = {control_background_name(of.serving.container, role) for role in BACKGROUND_ROLES}
        missing, extra = expected - set(containers), set(containers) - expected
        return [
            *(
                Found(Weight.UNFINISHED, of.lane.web_address, Kind.NO_BACKGROUND_SERVICE, f"The control lane has no {name}.")
                for name in sorted(missing)
            ),
            *(
                Found(Weight.WRONG, name, Kind.DOUBLED, f"{name} is not part of the serving control build.")
                for name in sorted(extra)
            ),
        ]
    if not of.product.background_command(of.lane.lane):
        sentences = [(container, f"The background service {container} runs; the product has none") for container in containers]
        return [Found(Weight.WRONG, container, Kind.UNWANTED, sentence) for container, sentence in sentences]
    if len(containers) == 1:
        return []
    must = f"where it must have one, belonging to {of.serving.container}"
    if not containers:
        return [
            Found(
                Weight.UNFINISHED,
                of.lane.web_address,
                Kind.NO_BACKGROUND_SERVICE,
                f"The lane has 0 background services (none) {must}",
            )
        ]
    names = ", ".join(containers)
    return [
        Found(
            Weight.WRONG, container, Kind.DOUBLED, f"The background service {container} is one of {len(containers)} ({names}) {must}"
        )
        for container in containers
    ]


def background_service_findings(of: Judged) -> list[Found]:
    running = sorted(of.lane.background_services, key=lambda each: each.container)
    return [
        *background_service_count_findings([each.container for each in running], of),
        *[finding for each in running for finding in one_background_service_findings(each, of)],
    ]


def login_findings(lane: LaneReading) -> list[Found]:
    findings: list[Found] = []
    for database in lane.databases:
        subject, unheld = database.container, database.unheld_logins
        if database.state != InstanceState.RUNNING or not (database.accepts_connections or isinstance(unheld, Unread)):
            continue
        if isinstance(unheld, tuple):
            held_by_none = [
                f"The database {subject} has the login {login}, which no container holds" for login in database.orphaned_logins
            ]
            findings += [Found(Weight.UNFINISHED, subject, Kind.LOGIN_UNHELD, sentence) for sentence in held_by_none]
        else:
            sentence = str(unheld or Unread(asked=f"The logins of the database {subject}", why="they were not asked for"))
            findings.append(Found(Weight.UNREAD, subject, Kind.LOGINS_UNREAD, sentence))
    return findings


def is_loaded_as_written(route: LaneRoute) -> bool:
    if not route.proxy_runs or isinstance(route.file, Unread):
        return False
    if isinstance(route.loaded, LoadedRoute) and isinstance(route.file, WrittenRoute):

        def target(part: LoadedRoute | WrittenRoute) -> tuple[object, ...]:
            return part.container, part.port, part.events, part.private, part.public_host, part.alias

        return target(route.loaded) == target(route.file)
    return (route.loaded.container if isinstance(route.loaded, LoadedRoute) else route.loaded) == route.written


def page_finding(web_address: str, container: str, failure: PageFailure) -> Found:
    if failure.state is PageState.DOWN:
        return Found(Weight.WRONG, container, Kind.NOT_ANSWERING, f"{web_address} does not answer with success: {failure.why}")
    if failure.state is PageState.NOT_CHECKED:
        return Found(Weight.UNREAD, web_address, Kind.PAGE_NOT_CHECKED, PageState.NOT_CHECKED.value)
    return Found(Weight.UNREAD if failure.unconfirmed else Weight.WRONG, web_address, Kind.PUBLIC_PAGE, failure.why)


def proxy_findings(lane: LaneReading) -> list[Found]:
    route, web_address = lane.route, lane.web_address
    if not route.proxy_runs:
        down = (
            f"The proxy is not running, so {web_address} cannot show the maintenance page"
            if route.in_maintenance
            else "No instance receives visitors: the proxy is not running"
        )
        return [Found(Weight.UNFINISHED, web_address, Kind.PROXY_STOPPED, down)]
    loaded = route.loaded
    if isinstance(loaded, Conflicting):
        return [Found(Weight.CONFLICT, web_address, Kind.ROUTES_CONFLICT, str(loaded))]
    unloaded = (
        f"The proxy has not loaded the routes file of {web_address}: the file sends it to {route.written or 'no instance'} "
        f"and the proxy to {'no instance' if loaded is None else loaded.container}"
    )
    return [
        *(
            []
            if route.in_maintenance or lane.active is not None
            else [Found(Weight.UNFINISHED, web_address, Kind.NO_VISITORS, "No instance receives visitors")]
        ),
        *([] if is_loaded_as_written(route) else [Found(Weight.UNFINISHED, web_address, Kind.ROUTE_NOT_LOADED, unloaded)]),
        *(
            []
            if loaded is None or loaded.status == RouteStatus.ENABLED
            else [
                Found(
                    Weight.WRONG,
                    web_address,
                    Kind.ROUTE_DISABLED,
                    f"The proxy has loaded the route of {web_address} to {loaded.container} and reports it {loaded.status}, "
                    "so the web address reaches no instance",
                )
            ]
        ),
        *bridge_findings(route, web_address),
    ]


def bridge_findings(route: LaneRoute, web_address: str) -> list[Found]:
    loaded = route.loaded
    if not route.bridge or not isinstance(loaded, LoadedRoute) or not is_loaded_as_written(route):
        return []
    if loaded.bridge == RouteStatus.ENABLED:
        return []
    why = (
        f"The proxy reports the bridge of {web_address} on port 8787 {loaded.bridge or 'not loaded'}, so its callers reach "
        "nothing. A proxy started before bots took bridge callers has no port 8787: remove it so Launchplane starts it again"
    )
    return [Found(Weight.WRONG, web_address, Kind.BRIDGE_CLOSED, why)]


def route_findings(lane: LaneReading, *, private: bool = False) -> list[Found]:
    page = f"The maintenance page's container {BACK_SOON} is not running, so the web address answers the proxy's own error"
    page_down = lane.route.in_maintenance and not lane.route.back_soon_runs
    active, failure = lane.active, lane.web_address_failure
    file = lane.route.file
    findings: list[Found] = []
    if private and active and isinstance(file, WrittenRoute) and not file.private:
        reason = "The bot has a web route. Move it again to make the route private."
        findings.append(Found(Weight.WRONG, active.container, Kind.MISPLACED, reason))
    return [
        *findings,
        *([Found(Weight.FAULT, lane.web_address, Kind.ROUTE_UNREAD, str(file))] if isinstance(file, Unread) else []),
        *proxy_findings(lane),
        *([Found(Weight.FAULT, BACK_SOON, Kind.BACK_SOON_STOPPED, page)] if page_down else []),
        *([] if active is None or failure is None else [page_finding(lane.web_address, active.container, failure)]),
    ]


# In maintenance no instance receives visitors, and a lane's one instance is the one that will again.
def serving_instance(lane: LaneReading) -> RunningInstance | None:
    web = [each for each in lane.instances if not each.is_update]
    if lane.active is not None or not lane.route.in_maintenance or len(web) != 1:
        return lane.active
    return web[0]


def serving_data_set(lane: LaneReading, *, stateless: bool = False) -> str | Unread | None:
    route = lane.route
    asked = f"The data set serving {lane.web_address}"
    if not route.proxy_runs:
        return Unread(asked=asked, why="the scratch proxy is stopped")
    if isinstance(route.file, Unread):
        return route.file
    if route.file is None and route.loaded is None:
        return None
    instance = lane.active
    if route.in_maintenance and route.sends_visitors_to == BACK_SOON:
        instance = serving_instance(lane)
    if instance is None or instance.is_update or (instance.data_set is None and not stateless):
        return Unread(asked=asked, why="the loaded route does not identify a data set")
    return instance.data_set


def everything_found(
    lane: LaneReading, product: Product | ProductError, work: Work | None, control_roles: ControlScopes | None = None
) -> list[Found]:
    described_product = None if isinstance(product, ProductError) else product
    stopped_is_meant = lane.route.in_maintenance and work is not Work.END_MAINTENANCE
    of = Judged(lane, described_product, stopped_is_meant, serving_instance(lane), control_roles)
    served = None if of.serving is None else of.serving.container
    used = None if of.serving is None else of.serving.data_set
    others = sorted((instance for instance in lane.instances if instance.container != served), key=lambda each: each.container)
    return [
        *([Found(Weight.UNREAD, lane.product, Kind.UNREAD, str(product))] if described_product is None else []),
        *route_findings(lane, private=bool(described_product and described_product.single_instance)),
        *([] if of.serving is None else instance_findings(of.serving, of)),
        *[finding for found in lane.data_sets if found.data_set == used for finding in data_set_findings(found, of)],
        *background_service_findings(of),
        *[finding for instance in others for finding in instance_findings(instance, of)],
        *[finding for found in lane.data_sets if found.data_set != used for finding in data_set_findings(found, of)],
        *login_findings(lane),
    ]


def shown_for(weight: Weight, work: Work | None) -> Shown:
    if weight == Weight.CONFLICT:
        return Shown.CONFLICTING
    if weight == Weight.FAULT:
        return Shown.WRONG
    if weight == Weight.UNREAD:
        return Shown.UNREAD
    if work is not None:
        return Shown.UNDER_WAY
    return Shown.WRONG if weight == Weight.WRONG else Shown.LEFT_UNFINISHED


def standing_of(shown_about: set[Shown], unremarked: Standing) -> Standing:
    if shown_about & {Shown.WRONG, Shown.LEFT_UNFINISHED}:
        return Standing.WRONG
    if Shown.UNREAD in shown_about:
        return Standing.UNREAD
    return Standing.ON_PURPOSE if Shown.UNDER_WAY in shown_about else unremarked


def maintenance_phase(lane: LaneReading, work: Work | None) -> Condition | None:
    if lane.in_maintenance:
        return Condition.IN_MAINTENANCE
    if work is Work.BEGIN_MAINTENANCE or (lane.route.in_maintenance and work is None):
        return Condition.ENTERING_MAINTENANCE
    return None


def condition_of(lane: LaneReading, work: Work | None, shown_in_lane: set[Shown]) -> Condition:
    if Shown.CONFLICTING in shown_in_lane:
        return Condition.CONFLICTING
    if Shown.WRONG in shown_in_lane:
        return Condition.WRONG
    if Shown.UNREAD in shown_in_lane:
        return Condition.UNREAD
    phase = maintenance_phase(lane, work)
    if phase is Condition.ENTERING_MAINTENANCE and work is Work.BEGIN_MAINTENANCE:
        return phase
    if work is not None:
        return Condition.UNDER_WAY
    if Shown.LEFT_UNFINISHED in shown_in_lane:
        return Condition.UNFINISHED
    return phase or Condition.GOOD


def judge(
    lane: LaneReading, product: Product | ProductError, work: Work | None, *, control_roles: ControlScopes | None = None
) -> Judgement:
    findings = tuple(
        Finding(subject=each.subject, kind=each.kind, sentence=each.sentence, shown=shown_for(each.weight, work))
        for each in everything_found(lane, product, work, control_roles)
        if each.kind is not Kind.PAGE_NOT_CHECKED or work is None
    )
    if isinstance(product, ProductError):
        unremarked = Standing.UNREAD
    else:
        unremarked = Standing.ON_PURPOSE if lane.route.in_maintenance and work is not Work.END_MAINTENANCE else Standing.GOOD
    parts = [*lane.instances, *lane.background_services, *lane.databases]
    return Judgement(
        lane,
        work,
        condition_of(lane, work, {finding.shown for finding in findings}),
        findings,
        {
            part.container: standing_of({finding.shown for finding in findings if finding.subject == part.container}, unremarked)
            for part in parts
        },
        control_roles=control_roles,
    )


class WebAddressJudged(BaseModel):
    web_address: str
    product: str | None
    lane: str | None
    sends_to_container: str | None
    answers: bool | None
    shows_back_soon_page: bool
    error: str | None
    says: str
    standing: Standing
    maintenance_generation: str | None = None
    public_host: str | None = None


ANSWERING, BACK_SOON_SHOWN, UNASKED = "answering", "shows the maintenance page", "was not asked"


def address_answer(web_address: str, reading: Reading, sends_to: str | None) -> tuple[str, Standing, str | None, bool | None]:
    loaded = reading.proxy.loaded.get(web_address)
    if isinstance(loaded, Conflicting):
        return Standing.CONFLICTING, Standing.CONFLICTING, str(loaded), None
    if not reading.proxy.runs:
        return "not answering", Standing.WRONG, f"The proxy is not running, so {web_address} answers nothing.", False
    if sends_to is None:
        return "not answering", Standing.WRONG, f"The proxy sends {web_address} to no instance.", False
    if sends_to == BACK_SOON:
        if reading.proxy.back_soon_runs:
            return BACK_SOON_SHOWN, Standing.ON_PURPOSE, None, False
        return "not answering", Standing.WRONG, f"The maintenance page's container {BACK_SOON} is not running.", False
    if web_address not in reading.web_address_failures:
        return UNASKED, Standing.UNREAD, f"{web_address} was not asked, so whether it answers is unknown.", None
    failure = reading.web_address_failures[web_address]
    if failure is None:
        return ANSWERING, Standing.GOOD, None, True
    finding = page_finding(web_address, sends_to, failure)
    says = ANSWERING if failure.state in (PageState.NO_HEADER, PageState.UNCOMPARED) else failure.state.value
    return says, Standing.UNREAD if failure.unconfirmed else Standing.WRONG, finding.sentence, failure.answers


def web_address_judged(web_address: str, owner: tuple[str, str | None] | None, reading: Reading) -> WebAddressJudged:
    sends_to = reading.proxy.sends_visitors_to().get(web_address) if reading.proxy.runs else None
    says, standing, error, answers = address_answer(web_address, reading, sends_to)
    route = reading.proxy.route_of(web_address)
    maintenance = says == BACK_SOON_SHOWN and is_loaded_as_written(route)
    return WebAddressJudged(
        web_address=web_address,
        public_host=route.loaded.public_host if sends_to and isinstance(route.loaded, LoadedRoute) else None,
        maintenance_generation=(route.installed_by.partition(" ")[0] or None) if maintenance else None,
        product=None if owner is None else owner[0],
        lane=None if owner is None else owner[1],
        sends_to_container=sends_to,
        answers=answers,
        shows_back_soon_page=says == BACK_SOON_SHOWN,
        error=error,
        says=says,
        standing=standing,
    )


def web_addresses_judged(reading: Reading) -> list[WebAddressJudged]:
    by_container = {instance.container: instance for instance in reading.parts.instances}
    owners: dict[str, tuple[str, str | None] | None] = {
        web_address: None if (instance := by_container.get(container)) is None else (instance.product, instance.lane)
        for web_address, container in reading.proxy.sends_visitors_to().items()
    }
    owners |= {web_address: None for web_address, route in reading.proxy.loaded.items() if isinstance(route, Conflicting)}
    for product, lane in reading.lanes():
        owners[web_address_of(product, lane)] = (product, lane)
    return [web_address_judged(web_address, owners[web_address], reading) for web_address in sorted(owners)]
