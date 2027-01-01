from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from launchplane.control_roles import BACKGROUND_ROLES, control_background_name
from launchplane.gate import Answer as GateAnswer
from launchplane.instance import (
    DEFAULT_HTTP_PORT,
    LANE_NETWORK,
    DataSet,
    DataSetUse,
    FirstStartState,
    InstanceState,
    LaneBuild,
    LaneReading,
    OldSite,
    RunningBackgroundService,
    RunningInstance,
    Unread,
    Verdict,
    WrittenRoute,
    background_service_container_of,
)
from launchplane.job_egress import egress_name
from launchplane.judge import LOGIN_KINDS, Finding, Judgement, Kind, is_loaded_as_written, subjects_of
from launchplane.odoo import CHECK_WEBSITE_IMAGES, DestinationCheck, Odoo
from launchplane.overlay_copy import uses_restore_receipt
from launchplane.product import Database, DestinationChecks, Product, WebsiteDestinationCheck
from launchplane.sizing import Limit
from launchplane.steps import (
    PREVIOUS_CHECK_PROBLEM,
    Abandon,
    Action,
    AwaitBackgroundService,
    AwaitDatabase,
    AwaitRoute,
    BackgroundServiceRefused,
    Cancel,
    CannotPutBack,
    Check,
    CheckRefused,
    CloneDataSet,
    Command,
    ConnectTestingWebsite,
    CreateDatabase,
    CreateDataSetNetwork,
    CreateDataSetVolume,
    DeleteDataSet,
    DeletionRefused,
    DisarmControlBarrier,
    Discard,
    Discarded,
    Done,
    EditRoute,
    Event,
    FreshNames,
    GiveUp,
    Initialize,
    LoginsUnread,
    MoveResult,
    OpenControlDatabase,
    OpenControlDoor,
    Outcome,
    OverlayStep,
    PutBack,
    ReadLoginsAgain,
    ReadPageAgain,
    RemovalRefused,
    RemoveLogins,
    Result,
    Retire,
    RetireOutcome,
    RetireResult,
    SetAside,
    StartBackgroundService,
    StartDatabase,
    StartInstance,
    StartProxy,
    StartRefused,
    StartStopped,
    Stop,
    StopDatabase,
    Switch,
    Switched,
    TooLate,
    Update,
    UpdateRefused,
    Wait,
    completed_updates,
)

type Step[Answer] = Action | Done[Answer] | Stop
type StepBack = Step[PutBack] | TooLate
MADE_READY: Final = {Kind.NO_NETWORK, Kind.NO_VOLUME, Kind.NO_FILES, Kind.NO_DATABASE, Kind.STOPPED, Kind.NOT_ACCEPTING}
MOST_LOGIN_READS: Final = 3
LOGINS_UNKNOWN: Final = {Kind.LOGINS_UNREAD, Kind.NOT_ACCEPTING, Kind.NOT_ASKED}
WATCHED: Final = {Kind.STOPPED, Kind.NOT_RUNNING, Kind.UNSTEADY}


def failure_report(why: str, log_tail: str) -> str:
    if not log_tail:
        return f"{why} It wrote no log."
    return f"{why}\nIts last log lines:\n{log_tail}"


MOST_FIRST_INSTALLS: Final = 3
DESTINATION_CHECK: Final = "-destination-"

CHANGES: Final[dict[type, Callable[[Any], str | None]]] = {
    StartProxy: lambda _step: "started the proxy",
    CreateDataSetNetwork: lambda step: f"made the network of the data set {step.data_set}",
    CreateDataSetVolume: lambda step: f"made the {step.volume} of the data set {step.data_set}",
    CreateDatabase: lambda step: f"made the database server of the data set {step.data_set}",
    StartDatabase: lambda step: f"started the database {step.container}",
    OpenControlDatabase: lambda step: f"reopened the control database {step.database}",
    OpenControlDoor: lambda step: f"opened the sign-in door to {step.container}",
    DisarmControlBarrier: lambda step: f"lifted the unfinished write barrier from {step.database}",
    EditRoute: lambda step: f"sent {step.web_address} to {step.to}" if step.to else f"removed the route of {step.web_address}",
    StopDatabase: lambda step: f"stopped {step.container}",
    CloneDataSet: lambda step: f"copied the data set {step.source} to {step.destination}",
    OverlayStep: lambda step: {
        "seal": f"recorded the checked changes in {step.destination}",
        "merge": f"merged the checked changes into {step.source}",
        "discard": f"discarded the overlay for {step.destination}",
    }[step.operation],
    Initialize: lambda step: f"set aside the data set {step.found.data_set}" if not step.found.databases else None,
    GiveUp: lambda step: f"gave the copy up: {step.why}",
    Update: lambda step: f"updated the data of {step.data_set}" if step.use else None,
    Switched: lambda step: f"wrote the route to {step.container}" if step.won else None,
}


# What a taken step changed, but for a command for a part: a request's account of those is its saved lines.
def change_made_by(event: Event) -> str | None:
    return CHANGES[type(event)](event) if type(event) in CHANGES else None


def changes_made(done: tuple[Event, ...]) -> list[str]:
    return [change for change in map(change_made_by, done) if change is not None]


def changes_so_far(done: tuple[Event, ...]) -> str:
    changes = changes_made(done)
    if not changes:
        return "Nothing else was changed." if any(isinstance(each, Command) for each in done) else "Nothing was changed."
    return f"Before that, this call {', '.join(changes)}, and those changes stay."


def sentences(findings: list[Finding]) -> str:
    return "; ".join(finding.sentence for finding in findings)


def loading_step(judged: Judgement) -> Action | None:
    if judged.of_kind(Kind.PROXY_STOPPED):
        return StartProxy()
    if judged.of_kind(Kind.ROUTE_NOT_LOADED):
        route = judged.lane.route
        return AwaitRoute(
            judged.lane.web_address,
            route.written,
            port=route.file.port if isinstance(route.file, WrittenRoute) else DEFAULT_HTTP_PORT,
            events=route.events,
            private=route.private,
            public_host=route.public_host,
        )
    return None


def route_step(judged: Judgement, done: tuple[Event, ...]) -> Action | Stop | None:
    if (step := loading_step(judged)) is not None:
        return step
    disabled = judged.of_kind(Kind.ROUTE_DISABLED)
    if disabled:
        return Stop(f"{sentences(disabled)}. {changes_so_far(done)} The proxy's log says why; retiring the lane removes the route.")
    return None


# A routes file that is not the route Launchplane writes is never taken for no route: what it sends visitors to is not
# known, so nothing of its lane is changed and no call on the lane answers success.
def unread_route(lane: LaneReading, attempted: str, done: tuple[Event, ...]) -> Stop | None:
    file = lane.route.file
    return Stop(f"{file}, so the lane is not {attempted}. {changes_so_far(done)}") if isinstance(file, Unread) else None


def is_fit(judged: Judgement, instance: RunningInstance, target: LaneBuild) -> bool:
    sized = instance.size_mark == target.run.size_mark
    run = target.run
    private = run.private_variables or run.background_variables
    named_settings = run.bot_settings is not None or run.odoo_bundle is not None or bool(private)
    settings = not named_settings or instance.settings_revision == target.settings_revision
    return (
        instance.build == target.build
        and sized
        and settings
        and (instance.events or not target.run.events)
        and not judged.about_instance(instance)
    )


def data_set_change(lane: LaneReading, switching_to: RunningInstance) -> list[str]:
    receiving = lane.active
    if receiving is None or receiving.data_set in (None, switching_to.data_set):
        return []
    return [
        f"The instance {switching_to.container} runs against the data set {switching_to.data_set}, "
        f"not {receiving.data_set}, which the instance receiving visitors runs against"
    ]


# Whether a check passed in this call, the host cannot show, so it is asked of what the call has done.
def is_checked(instance: RunningInstance, check: Check, done: tuple[Event, ...]) -> bool:
    return check in done and instance.state == InstanceState.RUNNING


def problems_switching_to(judged: Judgement, instance: RunningInstance, replacement: str | None = None) -> list[str]:
    in_the_way = [*judged.about_instance(instance), *judged.about_data_set(judged.lane.data_set(instance.data_set))]
    changes = [] if replacement is not None and instance.data_set == replacement else data_set_change(judged.lane, instance)
    return [*[finding.sentence for finding in in_the_way], *changes]


def lane_data_set(lane: LaneReading, fresh: str) -> str | Stop:
    receiving = next((instance for instance in lane.instances if instance.container == lane.route.written), None)
    if receiving is not None and receiving.data_set is not None:
        return receiving.data_set
    # A copy kept offline is never the data a lane starts on by being there. One given a server may be what a release
    # switched to, so it counts.
    eligible = [pair for pair in lane.data_sets if not lane.keeps_data(pair)]
    names = sorted(pair.data_set for pair in eligible if pair.copy_of is None or pair.databases)
    if len(names) > 1:
        return Stop(
            f"The lane has the data sets {', '.join(names)} and no instance receiving visitors that uses one, "
            "so Launchplane cannot tell which one to start the instance on. Nothing was changed."
        )
    return names[0] if names else fresh


def step_toward_ready(
    found: DataSet, kinds: set[Kind], lane: LaneReading, database: Database, generation: str | None, limit: Limit | None
) -> Action:
    if Kind.NO_NETWORK in kinds:
        return CreateDataSetNetwork(lane.product, lane.lane, found.data_set, found.first_start_generation or generation)
    if kinds & {Kind.NO_VOLUME, Kind.NO_FILES}:
        return CreateDataSetVolume(
            lane.product,
            lane.lane,
            found.data_set,
            files=Kind.NO_VOLUME not in kinds,
            generation=found.first_start_generation or generation,
        )
    if Kind.NO_DATABASE in kinds:
        return CreateDatabase(
            lane.product,
            lane.lane,
            found.data_set,
            found.networks[0].name,
            found.volumes[0],
            database.image,
            database.address,
            limit,
        )
    server = found.databases[0]
    return StartDatabase(server.container) if Kind.STOPPED in kinds else AwaitDatabase(server.container)


def prepared(
    judged: Judgement,
    data_set: str | None,
    fresh: str | None,
    product: Product,
    done: tuple[Event, ...],
    generation: str | None = None,
) -> Action | Stop | DataSetUse | None:
    if data_set is None or product.database is None:
        return None
    lane = judged.lane
    found = lane.data_set(data_set)
    if found is None and data_set != fresh:
        return Stop(
            f"The instance receiving visitors uses the data set {data_set}, which is not on the host. {changes_so_far(done)}"
        )
    if found is None:
        return CreateDataSetNetwork(lane.product, lane.lane, data_set, generation)
    findings = judged.about_data_set(found)
    beyond = [finding for finding in findings if finding.kind not in MADE_READY]
    # Nothing in a data set is made or started while it has a problem no step puts right.
    if beyond:
        return Stop(
            f"The data set {found.data_set} is not as it must be, and fixing it is not Launchplane's to choose: "
            f"{sentences(beyond)}. {changes_so_far(done)}"
        )
    if findings:
        return step_toward_ready(
            found, {finding.kind for finding in findings}, lane, product.database, generation, product.database_limit
        )
    return DataSetUse(
        found.data_set,
        found.networks[0].name,
        found.databases[0].container,
        *found.files[:1],
        database_address=product.database.address,
        release_copy_of=found.release_copy_of,
    )


# A move answers for the instance it serves from and that instance's data set, not for another data set of the lane.
def left_for_a_move(judged: Judgement, serving: RunningInstance) -> list[Finding]:
    of_other_data_sets = {
        subject for found in judged.lane.data_sets if found.data_set != serving.data_set for subject in subjects_of(found)
    }
    return [finding for finding in judged.findings if finding.kind not in LOGIN_KINDS and finding.subject not in of_other_data_sets]


# Reading again starts over, so only what failed since then is still unread.
def logins_unread(done: tuple[Event, ...]) -> dict[str, str]:
    since = takewhile(lambda event: not isinstance(event, ReadLoginsAgain), reversed(done))
    return {event.container: event.report for event in since if isinstance(event, LoginsUnread)}


# A login no container holds goes, from every server that told its logins. One that did not is never taken to have none.
# A move that ends well and `needs` its data set reads the list a few more times. No call waits or fails for it: its answer
# names the server, and the next call on the lane removes what is left.
def login_step(judged: Judgement, done: tuple[Event, ...], needs: DataSet | None = None) -> RemoveLogins | ReadLoginsAgain | None:
    unread = logins_unread(done)
    for pair in judged.lane.data_sets:
        for database in pair.databases:
            if database.orphaned_logins and database.container not in unread:
                return RemoveLogins(database.container, pair.release_copy_of)
    needed = [finding.sentence for finding in judged.about(subjects_of(needs)) if finding.kind in LOGINS_UNKNOWN]
    untold = [*needed, *(report for database, report in unread.items() if database in subjects_of(needs))]
    asked = sum(isinstance(event, ReadLoginsAgain) for event in done)
    return ReadLoginsAgain("; ".join(untold)) if untold and asked < MOST_LOGIN_READS else None


def is_turned_back(cancel: Cancel | None) -> bool:
    return cancel is not None and not cancel.refused


# The one end of every cancel, and its verdict is about this request alone, read from the host as it now is: nothing its
# generation made remains, and each part it put back is as it must be. What else is found on the lane is carried in the
# answer and is not the cancel's to answer for. A data set the generation made stays, and is named.
def put_back_or_what_is_left(judged: Judgement, generation: str | None, put_back: Collection[str] = ()) -> Done[PutBack] | Stop:
    lane = judged.lane
    left = judged.about(put_back)
    if left:
        return Stop(
            f"The cancel was carried out, and putting {lane.lane} of {lane.product} back left a part not as it must be, so "
            f"the request does not end as cancelled: {sentences(left)}."
        )
    kept = sorted(found.data_set for found in lane.data_sets if generation is not None and found.generation == generation)
    return Done(PutBack(data_sets_kept=kept, findings=[finding.sentence for finding in judged.findings]))


# One release of a lane: one reading of the host, and what the gate answers for the generation, asked after that
# reading. The gate's answer alone says whether the release is committed, abandoned or neither. The routes file and
# the proxy's loaded route say where visitors go, and never that.
@dataclass(frozen=True)
class Move:
    judged: Judgement
    target: LaneBuild
    product: Product
    fresh: FreshNames
    done: tuple[Event, ...]
    generation: str
    attempt: int
    gate: GateAnswer
    recover_first: bool = False
    resume_backup: bool = False
    replacement_data_set: str | None = None
    backup_registration: int | None = None
    backup_capture: str | None = None
    first_production: bool = False
    placed_data: str = ""
    old_site: OldSite | None = None
    first_live_release: bool = False
    original: Product | None = None
    testing_settings_change: bool = False
    rollback_verified: bool = False
    # Launchplane's own release opened its new database, so the earlier build cannot come back. Its door is still closed.
    open_to_new_writes: bool = False
    original_instance: RunningInstance | None = None
    public_address: str | None = None
    previous_public_host: str | Literal[False] | None = False
    production_alias: str | None = None
    check_website: bool = True
    destination_checks: DestinationChecks = field(default_factory=dict[str, DestinationCheck | WebsiteDestinationCheck])
    destination_refusal: str | None = None
    settings_only: bool = False
    requested_rollback: bool = False
    replacing_unhealthy: bool = False
    closed_generation: str = ""
    source_stays_closed: bool = False
    earlier_problems: dict[str, str | None] = field(default_factory=dict[str, str | None])
    previous_starts: tuple[str, ...] = ()

    @property
    def lane(self) -> LaneReading:
        return self.judged.lane

    def selected_data_set(self, fresh: str) -> str | Stop | None:
        if self.product.database is None:
            return None
        if self.placed_data:
            if self.lane.data_set(self.placed_data) is None:
                return Stop("The accepted live pair is missing from the production lane.")
            return self.placed_data
        return lane_data_set(self.lane, fresh)

    def instance(self, container: str | None) -> RunningInstance | None:
        return next((instance for instance in self.lane.instances if instance.container == container), None)

    # The instance this attempt started: a release makes its own, and one anything earlier left is never taken for it.
    @property
    def candidate(self) -> RunningInstance | None:
        started = {event.container for event in self.done if isinstance(event, StartInstance)}
        if started:
            return next((instance for instance in self.lane.instances if instance.container in started), None)
        return self.first_candidate()

    def first_candidate(self) -> RunningInstance | None:
        if (
            not self.recover_first
            or self.product.database is not None
            or self.lane.route.names
            or self.lane.background_services
            or self.lane.data_sets
            or len(self.lane.instances) != 1
        ):
            return None
        [instance] = self.lane.instances
        if (
            instance.generation == self.generation
            and instance.build == self.target.build
            and instance.other_image is None
            and not instance.is_update
            and not instance.mounts
            and not instance.data_set
            and instance.networks == (LANE_NETWORK,)
            and instance.state in {InstanceState.RUNNING, InstanceState.STOPPED}
        ):
            return instance
        return None

    def answer(self, **update: object) -> MoveResult:
        receiving, done = self.instance(self.lane.route.written), self.done
        settled = Outcome.REPAIRED if changes_made(done) else Outcome.UNCHANGED
        answer = MoveResult(
            product=self.target.product,
            lane=self.target.lane,
            build=self.target.build,
            web_address=self.lane.web_address,
            outcome=Outcome.SWITCHED if self.gate.verdict is Verdict.COMMITTED else settled,
            container_receiving_visitors=self.lane.route.written,
            data_set=None if receiving is None else receiving.data_set,
            did=changes_made(done),
        )
        answer = answer.model_copy(update=update)
        if answer.error and (problem := self.reopened_problem()):
            return answer.model_copy(
                update={
                    "error": f"{answer.error} {problem}",
                    "reopened_with_previous_problem": True,
                }
            )
        return answer

    @property
    def public_host(self) -> str | None:
        return None if self.product.single_instance else self.target.public_host

    @property
    def same_address(self) -> bool:
        return self.lane.route.public_host == self.public_host and self.lane.route.alias == self.production_alias

    def reopened_problem(self) -> str | None:
        route = self.lane.route
        active = self.instance(route.sends_visitors_to)
        if (
            active
            and not active.other_image
            and self.gate.verdict is not Verdict.COMMITTED
            and route.installed_by.partition(" ")[0] == self.generation
            and is_loaded_as_written(route)
            and (problem := self.earlier_problems.get(active.recovery_key))
        ):
            return PREVIOUS_CHECK_PROBLEM + problem
        return None


# Until the gate says a release is committed, nothing it made receives visitors. A routes file or a proxy that names
# its instance all the same contradicts the gate, and nothing is touched on a contradiction.
def own_named_by_route(move: Move) -> Wait | None:
    lane = move.lane
    made = {each.container for each in lane.instances if each.generation == move.generation}
    started = {event.container for event in move.done if isinstance(event, StartInstance)}
    named = sorted((made | started) & lane.route.names)
    if not named:
        return None
    return Wait(
        f"The gate does not say this release is committed, and the routes file or the proxy of {lane.web_address} names "
        f"its instance {named[0]}. Nothing was touched."
    )


def unread_owner(parts: Sequence[RunningInstance | RunningBackgroundService]) -> Wait | None:
    unread = next((part.generation for part in parts if isinstance(part.generation, Unread)), None)
    return None if unread is None else Wait(f"{unread}, so it was not touched.")


def removal_refused(done: tuple[Event, ...], container: str) -> str | None:
    for event in done:
        if isinstance(event, RemovalRefused) and event.container == container:
            return event.report
    return None


# The one way a part of a release goes. An instance goes through the gate, which either says its rename won, and then
# it stays, or takes away the permission to switch to it before it is removed. A part whose release cannot be read, or
# that the routes file or the proxy names, is waited on. A removal Docker refused is said, not tried again.
def discard(move: Move, instance: RunningInstance | RunningBackgroundService) -> Action | Stop | CannotPutBack:
    container = instance.container
    refusal = removal_refused(move.done, container)
    if refusal is not None and move.gate.verdict is Verdict.ABANDONED:
        return CannotPutBack(f"The cancel won, and {container} could not be removed to put the lane back: {refusal}")
    if refusal is not None:
        return Stop(f"{container} could not be removed: {refusal} {changes_so_far(move.done)}")
    if (wait := unread_owner([instance])) is not None:
        return wait
    if container in move.lane.route.names:
        return Wait(f"The routes file or the proxy of {move.lane.web_address} names {container}, so it was not removed.")
    made_by = instance.generation if isinstance(instance, RunningInstance) else None
    return Discard(move.lane.web_address, container, made_by if isinstance(made_by, str) else None, move.attempt)


# An instance an earlier release was renamed to is that release's winner, and goes only once this release is committed
# to another instance and the proxy sends visitors there.
def has_later_target_enabled(move: Move, winner: str) -> bool:
    target = move.gate.candidate
    return move.gate.verdict is Verdict.COMMITTED and target != winner and move.lane.route.sends_visitors_to == target


# Every part of the lane but the instance kept and its background service, background services first.
def old_part_step(move: Move, kept: str | None, *, background_services_only: bool = False) -> Action | Stop | CannotPutBack | None:
    lane = move.lane
    background_services = sorted(running.container for running in lane.background_services if running.instance != kept)
    if background_services:
        return Retire(background_services[0])
    if background_services_only:
        return None
    for instance in sorted((each for each in lane.instances if each.container != kept), key=lambda each: each.container):
        if Discarded(instance.container, kept=True) not in move.done:
            return discard(move, instance)
        if has_later_target_enabled(move, instance.container):
            return Retire(instance.container)
    return None


def in_service(move: Move) -> Action | Stop | None:
    lane, target = move.lane, move.target
    if lane.route.in_maintenance and not move.placed_data:
        return Stop(
            f"The routes file of {lane.web_address} points at the back "
            f"soon page. End maintenance first, with POST /lanes/{target.product}/{target.lane}/maintenance/end. Nothing was "
            "changed."
        )
    return unread_route(lane, "moved", move.done) or route_step(move.judged, move.done)


# The background service of the instance that serves: started where the product has one, watched while it comes up,
# and replaced when it is anything else that is wrong.
def background_service_step(judged: Judgement, start: StartBackgroundService, done: tuple[Event, ...]) -> Action | Stop | None:
    if judged.control_roles is not None:
        return control_background_step(judged, start, done)
    own = next((part for part in judged.lane.background_services if part.instance == start.instance), None)
    name = background_service_container_of(start.instance)
    for event in done:
        if not isinstance(event, BackgroundServiceRefused) or event.container != name:
            continue
        if not start.production_jobs:
            return Stop(event.report)
        if own and own.state != InstanceState.RUNNING:
            return Retire(own.container)
        return Stop(f"Production scheduled jobs could not start. {event.report}")
    if own is None:
        return start if start.command else None
    return check_background_service(judged, own, started=start in done)


def control_background_step(judged: Judgement, start: StartBackgroundService, done: tuple[Event, ...]) -> Action | Stop | None:
    names = [control_background_name(start.instance, role) for role in BACKGROUND_ROLES]
    for event in done:
        if isinstance(event, BackgroundServiceRefused) and event.container in names:
            return Stop(event.report)
    by_name = {part.container: part for part in judged.lane.background_services if part.instance == start.instance}
    for name in names:
        part = by_name.get(name)
        if part is None:
            return start
        if step := check_background_service(judged, part, started=start in done):
            return step
    return None


def check_background_service(judged: Judgement, part: RunningBackgroundService, *, started: bool) -> Action | None:
    kinds = {finding.kind for finding in judged.about({part.container})}
    if not kinds:
        return None
    watched = kinds == {Kind.UNSTEADY} or (kinds <= WATCHED and started)
    return AwaitBackgroundService(part.container) if watched else Retire(part.container)


def jobs_require_service(move: Move, serving: RunningInstance) -> bool:
    # Adoption can only reopen the same site. Its jobs stop with it even after an interrupted start.
    if (move.first_production and move.placed_data) or not move.judged.requires_production_services(move.product):
        return False
    name = background_service_container_of(serving.container)
    return (
        name in move.previous_starts
        or any(isinstance(event, BackgroundServiceRefused) and event.container == name for event in move.done)
        or any(part.instance == serving.container for part in move.lane.background_services)
        or any(isinstance(event, StartBackgroundService) and event.instance == serving.container for event in move.done)
    )


# One wrong answer about a page never decides anything. A good answer in between starts the count again.
def page_rereads(done: tuple[Event, ...]) -> int:
    return sum(1 for _ in takewhile(lambda event: isinstance(event, ReadPageAgain), reversed(done)))


def public_failure(move: Move, serving: RunningInstance) -> Step[MoveResult] | None:
    if failure := move.lane.web_address_failure:
        jobs_started = jobs_require_service(move, serving)
        # Preserve an already open site after cleanup, but undo a failed reopening in this attempt.
        reopened = any(isinstance(event, EditRoute) and event.to == serving.container for event in move.done)
        only_winner = move.lane.instances == (serving,) and not move.first_production and not reopened
        if failure.unconfirmed or ((jobs_started or only_winner) and move.backup_registration is not None):
            return ReadPageAgain(failure.why, once=move.backup_registration is not None)
        if not page_rereads(move.done):
            return ReadPageAgain(failure.why, once=True)
        if move.gate.verdict is Verdict.COMMITTED:
            why = f"The route switched to {serving.container}, but the public page failed verification: {failure.why}"
            if jobs_started:
                why += " The serving build stays in place because scheduled jobs may have run."
            receiving = serving if jobs_started else move.instance(failure.responding_container)
            return Done(
                move.answer(
                    outcome=Outcome.PUBLIC_CHECK_FAILED,
                    container_receiving_visitors=receiving.container if receiving else None,
                    data_set=receiving.data_set if receiving else None,
                    error=why,
                )
            )
    return None


# Visitors don't wait for what the earlier build left to be removed, so what serves them is judged before they come back.
def open_control(move: Move, serving: RunningInstance) -> OpenControlDoor | Stop:
    judged = move.judged
    problems = [*judged.about_instance(serving), *judged.about_data_set(move.lane.data_set(serving.data_set))]
    if problems:
        return Stop(f"The site is not as it must be, so it stays closed: {sentences(problems)}. {changes_so_far(move.done)}")
    return OpenControlDoor(serving.container)


def finish(move: Move, serving: RunningInstance) -> Step[MoveResult] | CannotPutBack:
    judged, done = move.judged, move.done
    if step := public_failure(move, serving):
        return step
    odoo = move.product.odoo
    if (
        move.target.lane == "testing"
        and odoo is not None
        and odoo.testing.services
        and serving.settings_revision != move.target.settings_revision
    ):
        return Stop("Testing still serves its previous settings. Refresh testing to check and apply the declared services.")
    if (
        move.target.lane != "production"
        and (endpoints := move.product.run.testing_web_endpoints)
        and egress_name(serving.container) not in serving.networks
    ):
        return ConnectTestingWebsite(serving.container, endpoints)
    if (step := old_part_step(move, serving.container, background_services_only=True)) is not None:
        return step
    use = prepared(judged, serving.data_set, None, move.product, done)
    if not (use is None or isinstance(use, DataSetUse)):
        return use
    start = StartBackgroundService(
        move.target,
        serving.container,
        use,
        move.product.background_command(move.target.lane),
        move.generation,
        production_jobs=move.product.has_production_jobs(move.target.lane),
    )
    step = background_service_step(judged, start, done)
    if isinstance(step, Stop):
        if move.gate.verdict is Verdict.COMMITTED and not judged.requires_production_services(move.product):
            return Stop(f"The background service did not stay up: {step.reason}")
        return old_part_step(move, serving.container) or Done(
            move.answer(outcome=Outcome.BACKGROUND_SERVICE_FAILED, error=step.reason)
        )
    step = step or (open_control(move, serving) if move.open_to_new_writes else old_part_step(move, serving.container))
    if step is not None:
        return step
    left = left_for_a_move(judged, serving)
    if left:
        return Stop(f"The lane is not as it must be, so the move does not answer success: {sentences(left)}. {changes_so_far(done)}")
    return login_step(judged, done, move.lane.data_set(serving.data_set)) or Done(move.answer())


# The gate says the routes file was renamed to this instance. Visitors are waited for, then the rest is finished.
def finish_committed(move: Move) -> Step[MoveResult] | CannotPutBack:
    lane, serving = move.lane, move.instance(move.gate.candidate)
    if serving is None:
        return Stop(
            f"{lane.web_address} was switched to {move.gate.candidate} for this release, and that instance is not on the "
            "host. Nothing else of the lane was touched."
        )
    if not lane.route.proxy_runs:
        return StartProxy()
    if lane.route.sends_visitors_to != serving.container or not is_loaded_as_written(lane.route):
        return AwaitRoute(
            lane.web_address,
            serving.container,
            enabled=True,
            port=lane.route.file.port if isinstance(lane.route.file, WrittenRoute) else move.product.port,
            events=lane.route.events,
            private=lane.route.private,
            public_host=lane.route.public_host,
        )
    return finish(move, serving)


# The gate has no verdict for the generation. A candidate of this attempt is checked and switched to. One that failed its
# check goes. With none, an instance already receiving visitors on this build with nothing wrong is the lane as asked;
# otherwise what anything earlier left is cleaned up, and a candidate is made.
def prepare(move: Move) -> Step[MoveResult] | CannotPutBack:
    lane, candidate, done = move.lane, move.candidate, move.done
    if (wait := own_named_by_route(move)) is not None:
        return wait
    refused = next(
        (
            event
            for event in done
            if isinstance(event, CheckRefused | UpdateRefused) or (move.requested_rollback and isinstance(event, StartRefused))
        ),
        None,
    )
    if refused is not None:
        outcome = Outcome.NOT_UPDATED if isinstance(refused, UpdateRefused) else Outcome.CHECK_FAILED
        return Done(move.answer(outcome=outcome, error=refused.report)) if candidate is None else discard(move, candidate)
    if (step := in_service(move)) is not None:
        return step
    restarted = next((event for event in done if isinstance(event, StartStopped)), None)
    if move.recover_first and restarted is not None and (candidate is None or candidate.state != InstanceState.RUNNING):
        return Stop(f"The recovered preview {restarted.container} stopped again after it was started.")
    if candidate is not None:
        if start_refused := next((event for event in done if isinstance(event, StartRefused)), None):
            return Stop(start_refused.report)
        if candidate.state == InstanceState.STOPPED and move.first_candidate() == candidate:
            return StartStopped(candidate.container)
        return switch_or_check(move, candidate)
    receiving = move.instance(lane.route.written)
    if (
        not move.first_live_release
        and receiving is not None
        and is_fit(move.judged, receiving, move.target)
        and isinstance(lane.route.file, WrittenRoute)
        and lane.route.file.identified
        and lane.route.file.port == move.product.port
        and move.same_address
    ):
        return finish(move, receiving)
    if (step := old_part_step(move, lane.route.written)) is not None:
        return step
    return prepare_instance(move)


def prepare_instance(move: Move) -> Action | Stop:
    lane, fresh = move.lane, move.fresh.data_set
    odoo = move.product.odoo
    if move.target.lane == "testing" and odoo and odoo.testing.enabled_services(move.product.testing_settings):
        return Stop("This move cannot check the test accounts on a private copy. Refresh testing to prepare the declared services.")
    tried = pairs_tried(move)
    if odoo and odoo.first_start:
        fresh = f"first-{move.generation}-{tried + 1}"
    data_set = move.selected_data_set(fresh)
    if isinstance(data_set, Stop):
        return data_set
    found = lane.data_set(data_set)
    if interrupted := interrupted_first_start(move, found, odoo):
        return broken_pair_step(move) or interrupted
    if found is None and tried >= MOST_FIRST_INSTALLS:
        return Stop(f"The first install was interrupted {tried} times. Check the server, then ask again.")
    use = prepared(move.judged, data_set, fresh, move.product, move.done, move.generation)
    if not (use is None or isinstance(use, DataSetUse)):
        return use
    return (
        first_install_step(move, found, odoo)
        or private_destination_step(move, use)
        or StartInstance(move.target, move.fresh.container, use, move.generation)
    )


def private_destination_step(move: Move, use: DataSetUse | None) -> Update | None:
    completed = {event.private_destination for event in completed_updates(move.done) if event.use == use}
    for number, (name, check) in enumerate(move.destination_checks.items()):
        if name not in completed:
            run, command = move.product.destination_check(move.target.run, name, check)
            return Update(
                move.target.model_copy(update={"run": run}),
                f"{move.fresh.container}{DESTINATION_CHECK}{number}",
                use,
                command,
                move.generation,
                testing_endpoints=(check.endpoint,) if check.endpoint else (),
                private_destination=name,
            )
    return None


def interrupted_first_start(move: Move, found: DataSet | None, odoo: Odoo | None) -> Initialize | None:
    if not (
        odoo
        and odoo.first_start
        and found
        and found.first_start_generation
        and not found.set_aside
        and not found.initializer
        and found.commit_seen is None
        and not move.lane.instances
        and not move.lane.route.names
        and len(found.databases) == 1
    ):
        return None
    database = found.databases[0]
    if database.state != InstanceState.RESTARTING and not (database.state == InstanceState.STOPPED and database.exit_code):
        return None
    if any(
        finding.subject != database.container or finding.kind not in (Kind.STOPPED, Kind.NOT_RUNNING)
        for finding in move.judged.about_data_set(found)
    ):
        return None
    return Initialize(move.target, found, odoo.initialize(found.data_set), unopened=True)


# A broken pair goes only once the next one exists, so the highest number says how many this request tried.
def pairs_tried(move: Move) -> int:
    name = f"first-{move.generation}-"
    numbers = [found.data_set.removeprefix(name) for found in move.lane.data_sets if found.data_set.startswith(name)]
    return max((int(number) for number in numbers if number.isdecimal()), default=0)


def broken_pair_step(move: Move) -> DeleteDataSet | None:
    kept = {event.container for event in move.done if isinstance(event, DeletionRefused)}
    broken = next((each for each in move.lane.data_sets if each.unfinished and each.data_set not in kept), None)
    return DeleteDataSet(broken, automatic=True) if broken else None


def first_install_step(move: Move, found: DataSet | None, odoo: Odoo | None) -> Action | Wait | None:
    step = resolve_first_start(found, move.target, selected=True, odoo=odoo)
    installs = isinstance(step, Initialize) and step.command
    return (broken_pair_step(move) if installs else None) or step


def resolve_first_start(
    found: DataSet | None, target: LaneBuild, *, selected: bool = False, odoo: Odoo | None = None
) -> Initialize | Wait | None:
    if found is None:
        return None
    state = found.first_start_state(selected=selected)
    if isinstance(state, Unread):
        return Wait(str(state))
    if state is FirstStartState.IN_USE and odoo and odoo.first_start:
        return Initialize(target, found, odoo.initialize(found.data_set))
    if state in (FirstStartState.IN_USE, FirstStartState.SETTING_UP):
        return Initialize(target, found, ())
    return None


def move_check(move: Move, candidate: RunningInstance) -> Check:
    odoo = move.product.odoo
    check = move.product.check(candidate.container, events=move.target.run.events or candidate.events)
    if (
        move.check_website
        and not move.settings_only
        and odoo
        and odoo.website_path
        and move.target.lane in {"testing", "production"}
    ):
        production = move.target.lane == "production"
        address = move.public_address if production else f"https://{move.target.public_host or move.lane.web_address}"
        url = urlsplit(address)._replace(path=odoo.website_path).geturl() if address else None
        check = replace(check, website_url=url, match_origin=production)
    return check


def website_copy_step(move: Move, container: str, use: DataSetUse, stage: Literal["clean", "check"]) -> Update | Stop:
    commands = move.product.database.testing if move.product.database else None
    if commands is None:
        return Stop("This product does not declare how to scrub a restored data set.")
    command = commands.clean if stage == "clean" else commands.check
    return Update(move.target, container, use, tuple(command), move.generation, website_copy=stage)


# A website changes its data as it starts, so what people would open is checked, and not only what was restored.
def recheck_website_copy(move: Move, candidate: RunningInstance) -> Action | Stop | None:
    if move.product.odoo is not None or candidate.data_set is None or not uses_restore_receipt(candidate.data_set):
        return None
    use = prepared(move.judged, candidate.data_set, None, move.product, move.done)
    if not isinstance(use, DataSetUse):
        return use or Stop("The copy's database could not be identified for its check.")
    step = website_copy_step(move, f"{candidate.container}-recheck", use, "check")
    return None if step in move.done else step


def switch_or_check(
    move: Move, candidate: RunningInstance, *, legacy: bool = False, merged_from: str | None = None
) -> Action | Stop:
    settings, odoo = move.product.testing_settings, move.product.odoo
    if move.target.lane == "testing" and odoo is not None:
        proofs = set(odoo.service_proofs(settings))
        completed = {
            (event.command, event.testing_endpoints)
            for event in completed_updates(move.done)
            if event.target == move.target
            and event.generation == move.generation
            and event.data_set in (candidate.data_set, merged_from)
            and event.testing_endpoints
        }
        if proofs - completed:
            return Stop("The candidate has unchecked services. Refresh testing to verify the test accounts before switching.")
    check = replace(move_check(move, candidate), lane=move.target.lane)
    if not is_checked(candidate, check, move.done):
        return check
    if legacy and odoo and (detail := odoo.testing.image_detail):
        command = ("python3", "-c", CHECK_WEBSITE_IMAGES, str(move.product.port), move.lane.web_address, detail)
        pictures = Check(candidate.container, "/", command, port=move.product.port)
        if not is_checked(candidate, pictures, move.done):
            return pictures
    if (step := recheck_website_copy(move, candidate)) is not None:
        return step
    problems = problems_switching_to(move.judged, candidate, move.replacement_data_set)
    if problems:
        return Stop(
            f"The instance {candidate.container} passed its check and the lane is not as it must be to switch to it, so the "
            f"web address was not switched: {'; '.join(problems)}. {changes_so_far(move.done)} Asking again replaces the instance."
        )
    write_database = None
    empty_data = move.product.guest_backup_only and candidate.data_set is None
    if move.backup_registration is not None and not empty_data:
        copy = move.lane.data_set(candidate.data_set)
        if copy is None or len(copy.databases) != 1:
            return Stop("The candidate database could not be identified to save its write position.")
        write_database = copy.databases[0].container
    return Switch(
        move.lane.web_address,
        candidate.container,
        move.generation,
        move.attempt,
        move.product.port,
        write_database,
        events=check.events,
        private=move.product.single_instance,
        bridge=move.product.bridge_sources,
        public_host=move.public_host,
        empty_data=empty_data and move.backup_registration is not None,
        expected_route=move.old_site.route if move.old_site else move.lane.route.installed.rstrip("\n") if move.placed_data else "",
    )


def too_late_to_cancel(web_address: str) -> str:
    return (
        f"The routes file of {web_address} was already renamed for this release, and the rename is the point from which a "
        "move is not cancelled, so the move is finished as asked. Moving the lane to its earlier build puts that build back."
    )


# What the generation made is read from the stamp on each part, and goes: its background service, then its instance.
# A background service started before the switch repairs the instance that serves: a cancel takes it back, a failure leaves it.
def own_part_step(move: Move, *, repairs: bool) -> Action | Stop | CannotPutBack | None:
    lane = move.lane
    wait = own_named_by_route(move) or unread_owner([*lane.background_services, *lane.instances])
    if wait is not None:
        return wait
    parts = (*lane.background_services, *lane.instances) if repairs else lane.instances
    own = [each for each in parts if each.generation == move.generation]
    return discard(move, min(own, key=lambda each: (isinstance(each, RunningInstance), each.container))) if own else None


def discard_first_data(move: Move, *, after_switch: bool = False) -> Action | Wait | None:
    if move.lane.instances or move.lane.background_services:
        return Wait("The first release's data still has web or background containers. It was kept.") if after_switch else None
    route = move.lane.route
    ours = route.in_maintenance and route.installed_by.partition(" ")[0] == move.generation
    if (route.file is not None or route.loaded is not None) and not ours:
        return Wait("The production route is still present. The first release's data was kept.") if after_switch else None
    for data in move.lane.data_sets:
        if move.lane.keeps_data(data):
            continue
        if data.generation != move.generation or any(owner not in {move.generation, None} for owner in data.other_generations):
            if after_switch:
                return Wait("A data set outside this first release was found. It was kept.")
            continue
        if any(isinstance(event, DeletionRefused) and event.container == data.data_set for event in move.done):
            return Wait("The first release's data could not be removed. It was kept.")
        return DeleteDataSet(data, automatic=True)
    return None


# After a move failed with no verdict and its attempt is fenced: the instance it made goes, and each login read as unheld.
def decide_clean_up(move: Move, *, logins: bool) -> Step[Result] | CannotPutBack:
    if move.gate.verdict is not Verdict.NONE:
        return Wait(f"The gate answers {move.gate.verdict} for this release, so nothing of it was cleaned up.")
    if step := own_part_step(move, repairs=move.first_production):
        return step
    if move.first_production:
        return discard_first_data(move) or Done(Result())
    return (login_step(move.judged, move.done) if logins else None) or Done(Result())


# A cancel won. Remove its instances and keep data that could have been in use.
def put_lane_back(move: Move) -> Step[PutBack] | CannotPutBack:
    if (step := own_part_step(move, repairs=True)) is not None:
        return step
    if not any(isinstance(event, Abandon) for event in move.done):
        return Abandon(move.lane.web_address, move.generation)
    if move.placed_data:
        return Done(PutBack())
    if move.first_production:
        return discard_first_data(move) or put_back_or_what_is_left(move.judged, move.generation)
    selected = move.selected_data_set(move.fresh.data_set)
    if isinstance(selected, str) and (resolution := resolve_first_start(move.lane.data_set(selected), move.target, selected=True)):
        return resolution
    put_back = put_back_or_what_is_left(move.judged, move.generation)
    if isinstance(put_back, Done):
        if step := login_step(move.judged, move.done):
            return step
        if problem := move.reopened_problem():
            put_back.answer.earlier_problem = problem
            put_back.answer.findings.append(problem)
    return put_back


# The gate's answer picks what a move does, and nothing else does. A cancel that was asked and that the gate has not
# answered is carried there, where a rename already sent may still win; the gate is a command in the proxy's container.
def decide_move(move: Move, cancel: Cancel | None = None) -> Step[MoveResult] | StepBack | CannotPutBack:
    asked = is_turned_back(cancel)
    if move.gate.verdict is Verdict.ABANDONED:
        return put_lane_back(move)
    if move.gate.verdict is Verdict.COMMITTED:
        return TooLate(too_late_to_cancel(move.lane.web_address)) if asked else finish_committed(move)
    if move.first_production and not move.placed_data and not move.lane.is_unopened(move.generation, move.old_site):
        return Stop("Production gained a route or data outside this first release.")
    if asked:
        return Abandon(move.lane.web_address, move.generation) if move.lane.route.proxy_runs else StartProxy()
    return prepare(move)


# Once a cancel was asked, a data set named for deleting is kept, also where the rest is too late to put back.
def decide_retire(
    judged: Judgement,
    delete_data_set: str | None,
    done: tuple[Event, ...],
    cancel: Cancel | None = None,
    *,
    prelaunch: bool = False,
    delete_all_data: bool = False,
) -> Step[RetireResult] | StepBack:
    if (unread := unread_route(judged.lane, "retired", done)) is not None:
        return unread
    if is_turned_back(cancel):
        return retire_step_back(judged, delete_data_set)
    named = judged.lane.data_set(delete_data_set)
    if named and judged.lane.keeps_data(named):
        return Stop(f"The data set {named.data_set} is set aside and kept. This request leaves the lane in place.")
    if cancel:
        delete_data_set, delete_all_data = None, False
    return retire_step(judged, delete_data_set, done, prelaunch=prelaunch, delete_all_data=delete_all_data)


# A copy goes before what it was copied from. Data set aside, or with a part twice, stays for a person.
def deletable_data(judged: Judgement) -> DataSet | None:
    data_sets = judged.lane.data_sets
    copied = {found.copy_of for found in data_sets if found.copy_of != found.data_set}
    return next(
        (
            found
            for found in data_sets
            if found.data_set not in copied
            and not judged.lane.keeps_data(found)
            and not any(finding.kind == Kind.DOUBLED for finding in judged.about(subjects_of(found)))
        ),
        None,
    )


# The first thing a retire changes is the route, and nothing it removes after that can be put back.
def retire_step_back(judged: Judgement, delete_data_set: str | None) -> StepBack:
    lane = judged.lane
    if (step := loading_step(judged)) is not None:
        return step
    if lane.route.written is not None:
        return put_back_or_what_is_left(judged, None)
    kept = lane.data_set(delete_data_set)
    saved = ""
    if kept is not None:
        parts = [
            *kept.volumes,
            *kept.files,
            *(network.name for network in kept.networks),
            *(db.container for db in kept.databases),
        ]
        if kept.initializer:
            parts.append(kept.initializer)
        saved = f" Remaining parts of the named data set {kept.data_set}: {', '.join(sorted(parts))}. Deletion stops here."
    return TooLate(
        f"{lane.web_address} has no route, so retiring {lane.lane} of {lane.product} could not be cancelled and is finished "
        "as asked: a retire removes the route first, and Launchplane does not make a removed instance again by itself. "
        f"Moving the lane to a build brings it back on its data set.{saved}"
    )


def retire_data(lane: LaneReading, data: DataSet, *, prelaunch: bool) -> Action | Stop | None:
    if not prelaunch:
        return resolve_first_start(data, LaneBuild(product=lane.product, lane=lane.lane, build=""))
    if data.initializer:
        return Retire(data.initializer)
    for database in data.databases:
        if database.state != InstanceState.STOPPED:
            return StopDatabase(database.container)
    if not data.overlay_offline:
        return Stop(f"Confirm storage for {data.data_set} is readable and its overlay is offline before retrying retirement.")
    if data.set_aside:
        return None
    return SetAside(data.data_set, data.generation if isinstance(data.generation, str) else None)


def running_database_set_aside(lane: LaneReading) -> str | None:
    databases = (database for found in lane.data_sets if found.set_aside for database in found.databases)
    return next((database.container for database in databases if database.state != InstanceState.STOPPED), None)


def remaining_data_step(judged: Judgement, *, prelaunch: bool, delete_all: bool) -> Action | Stop | None:
    if delete_all and (left := deletable_data(judged)) is not None:
        return DeleteDataSet(left, automatic=True)
    if delete_all and (database := running_database_set_aside(judged.lane)) is not None:
        return StopDatabase(database)
    steps = (retire_data(judged.lane, kept, prelaunch=prelaunch) for kept in judged.lane.data_sets)
    return next(filter(None, steps), None)


def retire_step(
    judged: Judgement, delete_data_set: str | None, done: tuple[Event, ...], *, prelaunch: bool, delete_all_data: bool
) -> Step[RetireResult]:
    lane = judged.lane
    route, web_address = lane.route, lane.web_address
    step = loading_step(judged)
    if step and not (prelaunch and route.written and isinstance(step, AwaitRoute)):
        return step
    if (written := route.written) is not None:
        return EditRoute(web_address, None, route.installed, written)
    if lane.background_services:
        return Retire(min(running.container for running in lane.background_services))
    if lane.instances:
        return Retire(min(instance.container for instance in lane.instances))
    named = lane.data_set(delete_data_set)
    doubled = [finding for finding in judged.about(subjects_of(named)) if finding.kind == Kind.DOUBLED]
    if doubled:
        return Stop(
            f"{sentences(doubled)}, so nothing of the data set was deleted: which is its data is not known. {changes_so_far(done)}"
        )
    copies = sorted(found.data_set for found in lane.data_sets if named is not None and found.copy_of == named.data_set)
    if copies:
        return Stop(
            f"The data set {delete_data_set} has the copy {', '.join(copies)}. "
            f"Delete the copy first, by name. {changes_so_far(done)}"
        )
    if named is not None:
        return DeleteDataSet(named)
    if resolution := remaining_data_step(judged, prelaunch=prelaunch, delete_all=delete_all_data):
        return resolution
    route_removed_to = next((event.was for event in done if isinstance(event, EditRoute)), None)
    deleted = next((event.found.data_set for event in done if isinstance(event, DeleteDataSet)), None)
    changed = any(isinstance(event, EditRoute) for event in done)
    return login_step(judged, done) or Done(
        RetireResult(
            product=lane.product,
            lane=lane.lane,
            web_address=web_address,
            outcome=RetireOutcome.DELETED if deleted else RetireOutcome.RETIRED if changed else RetireOutcome.UNCHANGED,
            route_removed_to_container=route_removed_to,
            deleted_data_set=deleted,
            kept_data_sets=sorted(found.data_set for found in lane.data_sets),
        )
    )
