import time
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import astuple, dataclass, field, replace
from datetime import UTC, datetime
from functools import cache, partial
from time import monotonic
from typing import Any, Final, Literal, Protocol

from pydantic import TypeAdapter

from launchplane import copying, maintenance, plan, steps, updating
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost, PartStopped
from launchplane.control_barrier import BarrierBusy, BarrierReceipt, BarrierUnproven, ControlDoor, ControlWriteBarrier, DoorNotOpen
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_roles import ControlScopes
from launchplane.data_set import Ask, psql_command
from launchplane.docker_answers import CommandResult, ContainerHostError, ContainerHostRefused, observing
from launchplane.gate import ALREADY, LOST, GateAddressTaken, GateRouteChanged
from launchplane.gate import Answer as GateAnswer
from launchplane.guest_backup import (
    OTHER_BACKUP,
    GuestBackup,
    GuestBackupError,
    GuestBackupTaskFailed,
    GuestBackupUnavailable,
    GuestSnapshotPending,
)
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    DEFAULT_HTTP_PORT,
    SITE_LANE_VARIABLE,
    Conflicting,
    DataSet,
    DataSetUse,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    OldSite,
    OnHost,
    PageFailure,
    PageState,
    ProxySeen,
    Reading,
    RunningInstance,
    Unread,
    Verdict,
    WrittenRoute,
    background_service_container_of,
    lane_at_address,
    new_container_name,
    new_data_set_name,
    site_lane,
    web_address_of,
)
from launchplane.judge import (
    BACKGROUND_SERVICE_STEADY_SECONDS,
    Judgement,
    WebAddressJudged,
    Work,
    is_loaded_as_written,
    judge,
    web_addresses_judged,
)
from launchplane.product import DestinationChecks, Product, ProductError
from launchplane.proxy import CONTROL_HEALTH_PATH, POLL_SECONDS, CheckFailed, ProxyError, TraefikProxy, kind_check_failure
from launchplane.record import RELEASE_HELD, Kept, RecordError, Request, Stands
from launchplane.sizing import Limit
from launchplane.steps import (
    Action,
    Cancel,
    CopyResult,
    Done,
    Event,
    FreshNames,
    MaintenanceOutcome,
    MaintenanceResult,
    MoveResult,
    PutBack,
    RetireResult,
    Stop,
    TooLate,
)
from launchplane.telling import (
    BOT_RESTART_REFUSED,
    CAPACITY_CHECK,
    EARLIER_CHECK,
    EARLIER_PROBLEM,
    NOBODY,
    OF_A_PART,
    PREVIOUS_RESTART_EXHAUSTED,
    PREVIOUS_RESTART_FAILED,
    TO_PUT_BACK,
    Said,
    Witness,
    named,
    observed_for_deletion,
    told,
)
from launchplane.test_settings import TestEndpoint
from launchplane.website_copy import refuse_what_was_left

HOST_OPERATOR: Final = "Host operator"
MOST_STEPS: Final = 50
SECONDS_BETWEEN_REFUSALS: Final = 5.0
PUBLIC_REREADS: Final = 4
LOG_TAIL_LINES: Final = 20
DATA_UPDATE_EXIT: Final = "The update of the data, run in "
INVENTORY_SECONDS: Final = 15
# About a minute. After that the attempt ends with the reason, and the next one goes on or brings the site back.
MOST_STORAGE_READS: Final = 12
MOST_READS_OF_LEFTOVERS: Final = 3
INVENTORY_RESULT_SECONDS: Final = 1
type Lane = tuple[str, str]


class InstanceHost(Protocol):
    def deployment_room(self, limit: Limit, by: Witness, *, first: bool) -> None: ...
    def prepare_build(self, target: LaneBuild) -> None: ...
    def read_odoo_update(self, action: steps.ReadOdooUpdate) -> steps.ReadOdooUpdate: ...
    def run_in(self, container: str, command: list[str], /) -> CommandResult: ...
    def columns_with_keys(self, database: str, columns: list[tuple[str, str]], /) -> list[str]: ...
    def read(self, lane: Lane | None = None) -> OnHost: ...
    def read_for_move(self, lane: Lane | str) -> OnHost: ...
    def inspect_data(self, found: DataSet) -> DataSet: ...
    def database_write_position(self, container: str) -> str: ...
    def connect_live(self, container: str) -> None: ...
    def connect_testing_website(self, container: str, endpoints: tuple[TestEndpoint, ...], /) -> None: ...
    def start_instance(self, to: LaneBuild, name: str, use: DataSetUse | None, generation: str | None, by: Witness, /) -> None: ...
    def start_background_service(
        self, target: LaneBuild, instance: str, use: DataSetUse | None, command: list[str], generation: str | None, by: Witness
    ) -> None: ...
    def await_background_service(self, container: str, steady_seconds: float) -> None: ...
    def create_data_set_network(self, product: str, lane: str, data_set: str, generation: str | None = None) -> None: ...
    def create_data_set_volume(
        self,
        product: str,
        lane: str,
        data_set: str,
        files: bool = False,
        copy_of: str | None = None,
        generation: str | None = None,
        release_copy: bool = False,
    ) -> None: ...
    def clone_data_set(self, copy: steps.CloneDataSet) -> None: ...
    def overlay_step(self, step: steps.OverlayStep) -> None: ...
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
    ) -> None: ...
    def start_database(self, container: str) -> None: ...
    def await_database(self, container: str) -> None: ...
    def start_part(self, container: str, by: Witness) -> None: ...
    def stop_part(self, container: str, by: Witness) -> None: ...
    def stop_database(self, container: str) -> None: ...
    def open_guest_backup(self) -> GuestBackup | None: ...

    def delete_data_set(self, found: DataSet, *, automatic: bool = False) -> None: ...
    def retire_instance(self, container: str, by: Witness) -> None: ...
    def remove_unheld_logins(self, database: str, by: Witness, *, release_copy_of: str | None = None) -> Unread | None: ...
    def read_log_tail(self, container: str) -> str: ...
    def restarts(self, container: str) -> int: ...
    def site_lane_said_by(self, container: str) -> str | None: ...
    def initialize(self, step: steps.Initialize, by: Witness, /) -> None: ...
    def run_once(self, update: steps.Update, by: Witness, /) -> CommandResult: ...


# What is asked of the gate. Every call answers the verdict that then holds for the generation.
class AskedGate(Protocol):
    def verdict(self, web_address: str, generation: str) -> GateAnswer: ...
    def abandon(self, web_address: str, generation: str) -> GateAnswer: ...
    def discard(self, web_address: str, generation: str, attempt: int, candidate: str) -> GateAnswer: ...
    def fence(self, web_address: str, generation: str, attempt: int) -> GateAnswer: ...


class Proxy(Protocol):
    @property
    def prelaunch(self) -> bool: ...
    @property
    def production_alias(self) -> str | None: ...
    def is_running(self) -> bool: ...
    def has_bridge_listener(self) -> bool: ...
    def start(self) -> None: ...
    def read(self) -> ProxySeen: ...
    def await_route(
        self,
        web_address: str,
        container: str | None,
        *,
        enabled: bool = False,
        port: int = DEFAULT_HTTP_PORT,
        events: bool = False,
        private: bool = False,
        public_host: str | None = None,
    ) -> None: ...
    def edit(
        self,
        web_address: str,
        generation: str,
        attempt: int,
        read: str,
        container: str | None,
        port: int = DEFAULT_HTTP_PORT,
        *,
        events: bool = False,
        private: bool = False,
        bridge: tuple[str, ...] = (),
        public_host: str | Literal[False] | None = False,
    ) -> str: ...
    def switch(
        self,
        web_address: str,
        generation: str,
        attempt: int,
        candidate: str,
        port: int = DEFAULT_HTTP_PORT,
        *,
        events: bool = False,
        private: bool = False,
        bridge: tuple[str, ...] = (),
        public_host: str | None = None,
        expected_route: str = "",
    ) -> GateAnswer: ...
    @property
    def gate(self) -> AskedGate: ...
    def heartbeat(self, container: str, path: str, port: int, *, wait: bool) -> None: ...
    def check_instance(
        self,
        container: str,
        health_path: str,
        command: Sequence[str] = (),
        port: int = DEFAULT_HTTP_PORT,
        *,
        updated_copy: bool = False,
        events: bool = False,
    ) -> None: ...
    def check_canonical(self, container: str, port: int, website_url: str, *, match_origin: bool) -> None: ...
    def why_control_health_fails(self, web_address: str, container: str) -> PageFailure | None: ...
    def why_web_address_fails(
        self, web_address: str, container: str, port: int = DEFAULT_HTTP_PORT, health_path: str = "/"
    ) -> PageFailure | None: ...
    def check_web_addresses(self, routes: dict[str, tuple[str, int, str]], deadline: float) -> dict[str, PageFailure | None]: ...


type ProductReader = Callable[[str], Product]


@dataclass(frozen=True)
class LaneDescription:
    product: Product | ProductError
    health_path: str | None


type DescriptionReader = Callable[[str], Product | ProductError]
type LaneDescriptionReader = Callable[[str, str], LaneDescription]
type KeptReader = Callable[[], list[Kept]]


class Stopped(Exception):
    pass


# Nothing was done and nothing failed: the call is to be planned again from a later reading.
class Waiting(Stopped):
    pass


class NeedsOperator(Waiting):
    pass


class ReleaseRecoveryWaiting(NeedsOperator):
    pass


class StorageUnreadError(Exception):
    pass


class RefreshWaiting(Waiting):
    def __init__(self, why: str, actor: str) -> None:
        super().__init__(why)
        self.actor = actor


class HostBackupWaiting(RefreshWaiting):
    def __init__(self, refusal: BackupRefusal, *, recovered: bool = False) -> None:
        super().__init__(refusal.reason, "Launchplane" if refusal is BackupRefusal.STORAGE else "Infrastructure operator")
        self.refusal = refusal
        self.recovered = recovered


class ReturnedToLegacy(Stopped):
    pass


# A cancel won at the gate, and Docker refused to remove a part of its release, which is still there.
class CouldNotPutBack(Exception):
    pass


# A cancel was carried out and the lane is put back, so the call has no answer of its own to give.
class Cancelled(Exception):
    def __init__(self, put_back: PutBack) -> None:
        super().__init__("The call was cancelled and its lane put back.")
        self.put_back = put_back


@dataclass
class ReleaseWriteCheck:
    save: Callable[[str], str | None]
    verify: Callable[[str], None]
    verified: bool = False


# What a caller needs read. A reading never holds more than was asked for, and never stands for what was not.
@dataclass(frozen=True)
class Scope:
    parts: bool = True
    # The one lane whose containers, volumes and database servers are read, or every lane's.
    lane: Lane | None = None
    web_addresses: bool = False
    storage: bool = True


ROUTES_ONLY: Final = Scope(parts=False)
EVERY_LANE: Final = Scope(web_addresses=True)


@dataclass(frozen=True)
class Status:
    reading: Reading
    lanes: list[Judgement]
    web_addresses: list[WebAddressJudged]
    requests: list[Kept] = field(default_factory=list[Kept])
    cancels: list[Request] = field(default_factory=list[Request])


# Only the process that was started is switched to. One Docker started in its place may answer where the first did not.
NOT_THE_FIRST: Final = (
    "{container} answers and passed its check, but its first process ended and Docker has started it again {restarts} "
    "time(s) since it was started, so what answers is not what was started and it is not switched to."
)


def fresh_names(target: LaneBuild) -> FreshNames:
    return FreshNames(container=new_container_name(target), data_set=new_data_set_name())


def private_check_failure(name: str) -> str:
    return f"The private check for {name} did not confirm the production destination."


# The stopped source and its fresh copy are identical here. Count all fields in one scan per table, without reading values out.
STORED_FIELDS: Final = r"""
SELECT CASE WHEN :before THEN format('SELECT json_build_array(%L, %L, json_strip_nulls(row_to_json(r))) FROM
    (SELECT %s FROM public.%I HAVING count(*) > 0) r', c.relname, coalesce(m.name->>'en_US', c.relname),
    string_agg(format('CASE WHEN count(%I)>0 THEN %L END AS %I',
                      a.attname, coalesce(f.field_description->>'en_US', a.attname), a.attname), ','), c.relname)
    ELSE format('SELECT %L', json_build_array(c.relname, '', json_object_agg(a.attname, ''))) END
FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
LEFT JOIN public.ir_model m ON replace(m.model, '.', '_')=c.relname
LEFT JOIN public.ir_model_fields f ON f.model_id=m.id AND f.name=a.attname
WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
  AND a.attnum>0 AND NOT a.attisdropped AND m.transient IS NOT TRUE
GROUP BY c.oid, m.id
\gexec
"""


def stored_fields(host: InstanceHost, database: str, *, before: bool) -> dict[str, tuple[str, dict[str, str]]]:
    setup = "BEGIN READ ONLY; SET LOCAL ROLE app; SET LOCAL search_path=pg_catalog;"
    row = TypeAdapter(tuple[str, str, dict[str, str]])
    with suppress(ContainerHostError, ValueError):
        read = host.run_in(database, psql_command(Ask(setup + STORED_FIELDS), before=str(before)))
        if read.succeeded:
            return {table: (name, fields) for table, name, fields in map(row.validate_json, read.output.splitlines())}
    return {}


# A lost reply is no answer: only what the command itself answered says the update failed.
def run_update(host: InstanceHost, action: steps.Update, by: Witness) -> steps.UpdateRefused | None:
    if action.private_destination:
        try:
            confirmed = host.run_once(action, by).succeeded
        except ContainerHostRefused:
            confirmed = False
        return None if confirmed else steps.UpdateRefused(action.container, private_check_failure(action.private_destination))
    if action.website_copy:
        return refuse_what_was_left(host, action, host.run_once(action, by))
    database = action.on_data.database_container
    saved = stored_fields(host, database, before=True) if action.keep_fields else None
    if saved == {}:
        return steps.StorageRefused(action.container, "Couldn't check what people saved before the update.")
    ran = host.run_once(action, by)
    if ran.succeeded and saved:
        if not (present := stored_fields(host, database, before=False)):
            return steps.StorageRefused(action.container, "Couldn't check what the requested version kept.")
        for table, (name, fields) in saved.items():
            missing = fields.keys() - present.get(table, ("", {}))[1].keys()
            if table not in present or missing:
                loss = f"{name} records" if table not in present else f"{fields[min(missing)]} on {name} records"
                version = action.target.build.rsplit(":", 1)[-1][:12]
                reason = f"Version {version} would erase {loss}. Test a fix that keeps this data and start a hotfix."
                return steps.StorageRefused(action.container, reason)
    if ran.succeeded:
        return None
    prefix = "The testing service check, run in " if action.testing_endpoints else DATA_UPDATE_EXIT
    why = f"{prefix}{action.container}, ended with code {ran.exit_code}."
    return steps.UpdateRefused(action.container, plan.failure_report(why, "\n".join(ran.output.splitlines()[-LOG_TAIL_LINES:])))


def start_background(host: InstanceHost, _proxy: Proxy, step: steps.StartBackgroundService, by: Witness) -> Event | None:
    try:
        host.start_background_service(step.target, step.instance, step.use, list(step.command), step.generation, by)
    except ContainerHostRefused as error:
        if step.production_jobs:
            return steps.BackgroundServiceRefused(background_service_container_of(step.instance), str(error))
        raise
    return None


TAKE: Final[dict[type, Callable[[InstanceHost, Proxy, Any, Witness], object]]] = {
    steps.ConnectTestingWebsite: lambda host, _proxy, step, _by: host.connect_testing_website(step.container, step.endpoints),
    steps.StartProxy: lambda _host, proxy, _step, _by: proxy.start(),
    steps.AwaitRoute: lambda _host, proxy, step, _by: proxy.await_route(
        step.web_address,
        step.container,
        enabled=step.enabled,
        port=step.port,
        events=step.events,
        private=step.private,
        public_host=step.public_host,
    ),
    steps.CreateDataSetNetwork: lambda host, _proxy, step, _by: host.create_data_set_network(*astuple(step)),
    steps.CreateDataSetVolume: lambda host, _proxy, step, _by: host.create_data_set_volume(*astuple(step)),
    steps.CreateDatabase: lambda host, _proxy, step, _by: host.create_database(
        step.product,
        step.lane,
        step.data_set,
        step.network,
        step.volume,
        step.image,
        **({"address": step.address} if step.address else {}),
        **({"limit": step.limit} if step.limit else {}),
    ),
    steps.StartDatabase: lambda host, _proxy, step, _by: host.start_database(step.container),
    steps.AwaitDatabase: observing()(lambda host, _proxy, step, _by: host.await_database(step.container)),
    steps.DeleteDataSet: lambda host, _proxy, step, _by: host.delete_data_set(step.found, automatic=step.automatic),
    steps.PrepareBuild: lambda host, _proxy, step, _by: host.prepare_build(step.target),
    steps.ReadOdooUpdate: lambda host, _proxy, step, _by: host.read_odoo_update(step),
    steps.StartInstance: lambda host, _proxy, step, by: host.start_instance(
        step.target, step.container, step.use, step.generation, by
    ),
    steps.StartBackgroundService: start_background,
    steps.Retire: lambda host, _proxy, step, by: host.retire_instance(step.container, by),
    steps.Abandon: lambda _host, proxy, step, _by: proxy.gate.abandon(step.web_address, step.generation),
    steps.StopPart: lambda host, _proxy, step, by: host.stop_part(step.container, by),
    steps.StopDatabase: lambda host, _proxy, step, _by: host.stop_database(step.container),
    steps.GiveUp: lambda _host, _proxy, _step, _by: None,
    steps.CloneDataSet: lambda host, _proxy, step, _by: host.clone_data_set(step),
    steps.OverlayStep: lambda host, _proxy, step, _by: host.overlay_step(step),
    steps.Initialize: lambda host, _proxy, step, by: host.initialize(step, by),
    steps.Update: lambda host, _proxy, step, by: run_update(host, step, by),
}


# Nothing is told as done before it is done: a change that put a lane back is marked so once the host has made it.
def taken_and_told(action: Action, take: Take, witness: Witness, *, back: bool) -> Event:
    witness.hold()
    if isinstance(action, steps.EditRoute | steps.Switch):
        return route_changed(action, take, witness)
    by = replace(witness, purpose=TO_PUT_BACK if back else "")
    try:
        event = take(action, by)
    except (ContainerHostError, ProxyError) as error:
        by.tell_of_step(named(action), str(error))
        raise
    if isinstance(event, steps.ReadOdooUpdate) and event.rollback == "live" and event.modules is None:
        by.tell("The serving addon list could not be read. The rollback will check its copy.", None)
    if (
        isinstance(action, steps.PrepareBuild | steps.ReadOdooUpdate)
        or (isinstance(action, steps.Check) and action.earlier and action.earlier[1] == "before maintenance")
        or (isinstance(event, steps.Check) and event.earlier_problem is not None)
    ):
        return event
    did, refusal = told(action, event)
    if not isinstance(action, OF_A_PART) or refusal is not None:
        by.tell_of_step(f"{did}{TO_PUT_BACK}" if back and plan.change_made_by(event) is not None else did, refusal)
    return event


# A change of the route is written down before it is sent, and what the gate answered is written to the same line. An
# error is no answer: only a later reading of the routes file says whether the change was made.
def route_changed(action: steps.EditRoute | steps.Switch, take: Take, witness: Witness) -> Event:
    to = action.to if isinstance(action, steps.EditRoute) else action.container
    was = action.was if isinstance(action, steps.EditRoute) and to is None else None
    answered = witness.write(named(action), steps.Sent(web_address=action.web_address, to=to, was=was))
    try:
        event = take(action, witness)
    except (ContainerHostError, ProxyError) as error:
        answered(None, str(error))
        raise
    refusal = told(action, event)[1]
    already = isinstance(event, steps.EditRoute) and event.already
    answered(Said.ALREADY if already else Said.CHANGED if refusal is None else Said.REFUSED, refusal)
    return event


type Take = Callable[[Action, Witness], Event]
type Decided[Answer] = Action | Done[Answer] | Done[PutBack] | Stop | TooLate | steps.CannotPutBack
type Decide[Answer] = Callable[[Judgement, tuple[Event, ...], Cancel | None], Decided[Answer]]


def finished_answer[Answer](answer: Answer | PutBack, judged: Judgement, unread: list[str]) -> Answer:
    if isinstance(answer, steps.Result):
        answer.logins_not_read = [*(finding.sentence for finding in judged.of_kind(*plan.LOGINS_UNKNOWN)), *unread]
    if isinstance(answer, PutBack):
        raise Cancelled(answer)
    return answer


def stopped_at(step: Stop, unread: list[str]) -> Stopped:
    if isinstance(step, steps.OperatorWait):
        return NeedsOperator(step.reason)
    return (Waiting if isinstance(step, steps.Wait) else Stopped)(" ".join([step.reason, *unread]))


# No step of a release is decided from a storage of its own that did not answer. What an earlier release left is asked a few
# times, and never keeps a site closed.
def once_storage_is_read(decide: Decide[MoveResult], generation: str) -> Decide[MoveResult]:
    asked_of_others = 0

    def decided(judged: Judgement, done: tuple[Event, ...], cancel: Cancel | None) -> updating.Decided:
        nonlocal asked_of_others
        unread = [found for found in judged.lane.data_sets if found.storage_error]
        own = next((found for found in unread if updating.is_rested_on(judged.lane, found, generation)), None)
        if own is None and asked_of_others < MOST_READS_OF_LEFTOVERS:
            own = next(iter(unread), None)
            asked_of_others += own is not None
        return steps.Reread(updating.storage_problem(own)) if own else decide(judged, done, cancel)

    return decided


def wait_to_read_again(step: steps.Reread, witness: Witness, unread_in_a_row: int) -> int:
    witness.hold()
    if unread_in_a_row == MOST_STORAGE_READS:
        raise RefreshWaiting(step.reason, "Launchplane")
    if not unread_in_a_row:
        witness.tell("read the storage", step.reason)
    if witness.wait_for_read is not None:
        witness.wait_for_read()
    return unread_in_a_row + 1


def require_step_budget(lane: LaneReading, done: list[Event], rereads: int, step: Action | str) -> None:
    if rereads + sum(not isinstance(each, steps.Command) for each in done) >= MOST_STEPS:
        raise Waiting(
            f"{lane.lane} of {lane.product} was not finished after {MOST_STEPS} steps, so Launchplane "
            f"stopped before {step}. What was done stays done, and asking again goes on from there."
        )


# The host is read first and the cancel after it, so no step is decided from a reading older than the cancel it missed.
# From a cancel on, the same planner takes the steps back, with the lane judged for that, and the call ends by saying so;
# unless the host shows it is too late: then the cancel is refused and the call goes on as asked.
def settle[Answer](
    read: Callable[[], LaneReading],
    judged_as: Callable[[LaneReading, bool], Judgement],
    next_step: Decide[Answer],
    take: Take,
    witness: Witness,
) -> Answer:
    done: list[Event] = []
    witness = replace(witness, credit=done.append)
    cancel: Cancel | None = None
    unread_in_a_row = 0
    rereads = 0
    while True:
        lane = read()
        witness.look(lane.route, lane.made_by(witness.generation))
        if isinstance(lane.route.loaded, Conflicting):
            raise Waiting(f"{lane.route.loaded}. The lane is held as it is until the proxy has one. Nothing more was done.")
        cancel = cancel or (Cancel() if witness.cancel_asked() else None)
        back = plan.is_turned_back(cancel)
        judged = judged_as(lane, back)
        step = next_step(judged, tuple(done), cancel)
        if isinstance(step, steps.Reread) and witness.wait_for_read is not None:
            unread_in_a_row = wait_to_read_again(step, witness, unread_in_a_row)
            continue
        unread_in_a_row = 0
        if isinstance(step, TooLate):
            witness.refuse_cancel(step.reason)
            cancel = Cancel(refused=True)
            continue
        unread = list(plan.logins_unread(tuple(done)).values())
        if isinstance(step, Done):
            return finished_answer(step.answer, judged, unread)
        if isinstance(step, steps.ReadPageAgain):
            require_step_budget(lane, done, rereads, step.reason)
            witness.hold()
            time.sleep(POLL_SECONDS)
            rereads += 1
            done.extend(step.remembered())
            continue
        if isinstance(step, steps.ReadLoginsAgain):
            witness.hold()
            time.sleep(POLL_SECONDS)
            done.append(step)
            continue
        if isinstance(step, Stop):
            raise stopped_at(step, unread)
        if isinstance(step, steps.CannotPutBack):
            raise CouldNotPutBack(step.reason)
        require_step_budget(lane, done, rereads, step)
        done.append(taken_and_told(step, take, witness, back=back))


def check_guest_release_backup(
    guest: GuestBackup,
    facts: BackupFacts,
    read_task: Callable[[], str | None],
    record_task: Callable[[str], None],
    site_state: str,
) -> Snapshot:
    task = read_task()
    result = guest.check_backup(task, facts) if task else guest.start_backup(facts)
    if isinstance(result, str):
        record_task(result)
    if result is None and not task:
        raise RefreshWaiting(OTHER_BACKUP, "Launchplane")
    if not isinstance(result, Snapshot):
        reason = f"The release is waiting for its PBS backup. {site_state}"
        raise RefreshWaiting(reason, "Launchplane")
    return result


def require_idle_storage(host: ContainerHost) -> None:
    try:
        guest = host.open_guest_backup()
        busy = guest is not None and guest.storage_busy()
    except (GuestBackupError, OSError) as error:
        raise RefreshWaiting(str(error), "Storage operator") from error
    if busy:
        raise RefreshWaiting(OTHER_BACKUP, "Launchplane")


def check_release_storage(guest: GuestBackup, facts: BackupFacts, *, in_maintenance: bool) -> None:
    if facts.data_set and not in_maintenance and guest.storage_busy():
        raise RefreshWaiting(OTHER_BACKUP, "Launchplane")
    if not facts.data_set:
        name = facts.snapshot_name
        try:
            guest.check_snapshot(name, facts, guest.snapshot(name, facts))
        except GuestSnapshotPending as error:
            raise RefreshWaiting(str(error), "Launchplane") from error


def release_backup_check(check: Callable[[], None], record_wait: Callable[[BackupRefusal], None]) -> Callable[..., None]:
    checked = False

    def check_once(*, before_close: bool = False) -> None:
        nonlocal checked
        if checked:
            return
        try:
            check()
        except (GuestBackupTaskFailed, RefreshWaiting) as error:
            if before_close:
                if isinstance(error, GuestBackupTaskFailed):
                    raise Stopped(str(error)) from error
                raise
            defer = HostBackupWaiting(BackupRefusal.UNREAD)
            record_wait(defer.refusal)
            raise defer from error
        checked = True

    return check_once


def owns_maintenance(route: LaneRoute, witness: Witness) -> bool:
    return route.in_maintenance and route.installed_by.partition(" ")[0] == witness.generation


def release_can_start(route: LaneRoute, verdict: Verdict, witness: Witness) -> bool:
    return verdict is Verdict.NONE and not owns_maintenance(route, witness) and not witness.cancel_asked()


@dataclass(frozen=True)
class ReleaseBackupRecovery:
    refusal: BackupRefusal | None
    reopened: bool
    save_wait: Callable[..., None]

    def pending(self, route: LaneRoute, verdict: Verdict, witness: Witness, check: Callable[[], None]) -> BackupRefusal | None:
        if self.refusal is not None and not self.reopened:
            return self.refusal
        if verdict is Verdict.NONE and owns_maintenance(route, witness) and not witness.cancel_asked():
            try:
                check()
            except HostBackupWaiting as error:
                return error.refusal
        return None

    def reopening(self, refusal: BackupRefusal) -> None:
        self.save_wait(refusal, discard_capture=True)

    def resume(self) -> None:
        self.save_wait(self.refusal, resuming=True)

    def verified(self, *, switching: bool) -> None:
        if self.reopened and not switching:
            self.save_wait(None)


@contextmanager
def recover_deferred_backup(
    lanes: Lanes, target: LaneBuild, original: str, witness: Witness, recovery: ReleaseBackupRecovery
) -> Generator[None]:
    try:
        yield
    except HostBackupWaiting as error:
        if error.recovered:
            lane = lanes.read(Scope(lane=(target.product, target.lane))).lane(target.product, target.lane)
            witness.hold()
            clear_unpublished_copy(lanes.host, lane, original, witness.generation)
            recovery.save_wait(error.refusal, reopened=True)
        raise


def clear_unpublished_copy(host: InstanceHost, lane: LaneReading, original: str, generation: str) -> None:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or serving.container != original or not serving.data_set:
        reason = "Confirm the original production instance is serving before clearing the unused release copy."
        raise NeedsOperator(reason)
    copies = [pair for pair in lane.data_sets if pair.generation == generation]
    if any(not pair.release_copy or pair.copy_of != serving.data_set or pair.data_set == serving.data_set for pair in copies):
        reason = "Could not identify the unused release copy on production."
        raise NeedsOperator(reason)
    for pair in copies:
        host.delete_data_set(pair, automatic=True)


# During a verified return this release restarts the earlier build's background service.
def writer_generations(barrier: ControlWriteBarrier | None, witness: Witness, earlier: RunningInstance | None) -> set[str]:
    try:
        receipt = barrier.receipt() if barrier is not None else None
    except BarrierUnproven:
        receipt = None
    if receipt is None or receipt.phase != "returning" or earlier is None or not isinstance(earlier.generation, str):
        return {witness.generation}
    return {witness.generation, earlier.generation}


def is_open_to_new_writes(barrier: ControlWriteBarrier | None) -> bool:
    try:
        receipt = barrier.receipt() if barrier is not None else None
    # A receipt that can't be read may say it is open, and the door is closed either way.
    except BarrierUnproven:
        return True
    return receipt is not None and receipt.phase == "checked"


# A receipt another release left, or one that cannot be read, still means the door is closed.
def is_door_closed_by(barrier: ControlWriteBarrier | None) -> bool:
    if barrier is None:
        return False
    try:
        return barrier.receipt() is not None
    except BarrierUnproven:
        return True


# A bridge counts whether its routes file says it or the proxy has one loaded from a file Launchplane cannot read.
def has_bridge(seen: ProxySeen, address: str) -> bool:
    loaded = seen.loaded.get(address)
    return bool(seen.route_of(address).bridge) or (isinstance(loaded, LoadedRoute) and loaded.bridge is not None)


class Lanes:
    def __init__(
        self,
        host: InstanceHost,
        proxy: Proxy,
        read_product: ProductReader = lambda _product: Product(),
        name_fresh: Callable[[LaneBuild], FreshNames] = fresh_names,
        read_unfinished: KeptReader = lambda: [],
        read_cancels: Callable[[], list[Request]] = lambda: [],
        read_working: Callable[[], dict[Lane, Work]] = lambda: {},
        read_move_product: Callable[[str], Product] | None = None,
        control_door: ControlDoor | None = None,
    ) -> None:
        self.host = host
        self.release_start: Callable[[str], str | None] | None = None
        self.control_door = control_door
        self.proxy = proxy
        self.read_product = read_product
        self.read_move_product = read_move_product
        self.name_fresh = name_fresh
        self.read_unfinished = read_unfinished
        self.read_cancels = read_cancels
        self.read_working = read_working

    @observing()
    def read(
        self,
        scope: Scope,
        deadline: float | None = None,
        *,
        select: Callable[[Reading], Reading] | None = None,
        describe: DescriptionReader | None = None,
        describe_lane: LaneDescriptionReader | None = None,
        previous: tuple[RunningInstance, Product] | None = None,
    ) -> Reading:
        if deadline is None:
            deadline = monotonic() + INVENTORY_SECONDS
        read_at = datetime.now(UTC)
        with ThreadPoolExecutor(max_workers=1) as beside:
            # Leaving the block waits for the containers, so what is secret is known before a proxy error is told.
            routes = beside.submit(self.proxy.read) if scope.parts and scope.lane is None else None
            if scope.lane and not scope.storage:
                on_host = self.host.read_for_move(scope.lane)
            else:
                on_host = self.host.read(scope.lane) if scope.parts else None
        reading = Reading(read_at, routes.result() if routes else self.proxy.read(), on_host)
        if select is not None:
            reading = select(reading)
        if not scope.web_addresses:
            return reading
        if previous is not None and scope.lane:
            prior, product = previous
            serving = reading.lane(*scope.lane).active
            if serving and (serving.container, serving.generation, serving.build) == (
                prior.container,
                prior.generation,
                prior.build,
            ):

                def previous_description(_name: str) -> Product:
                    return product

                describe = previous_description

        failures = self.web_address_failures(reading.proxy, scope, deadline, describe, describe_lane=describe_lane)
        return replace(reading, web_address_failures=failures)

    def web_address_failures(
        self,
        proxy: ProxySeen,
        scope: Scope,
        deadline: float,
        describe: DescriptionReader | None = None,
        *,
        describe_lane: LaneDescriptionReader | None = None,
    ) -> dict[str, PageFailure | None]:
        only = None if scope.lane is None else web_address_of(*scope.lane)
        by_name = describe or cache(self.description_of)
        failures: dict[str, PageFailure | None] = {}
        probes: dict[str, tuple[str, int, str]] = {}
        for address, route in proxy.enabled_routes():
            if not proxy.runs or route.container == BACK_SOON or only not in (None, address):
                continue
            lane = lane_at_address(address)
            if lane and describe_lane:
                configured = describe_lane(*lane)
                description = configured.product
                path = configured.health_path
                if path is None:
                    continue
            else:
                description = by_name(lane[0]) if lane else None
                path = description.health_path if isinstance(description, Product) else "/"
            if isinstance(description, Product) and description.single_instance:
                failures[address] = self.check_heartbeat(route.container, path, route.port, deadline)
            else:
                probes[address] = (route.container, route.port, path)
        return failures | self.website_failures(proxy, probes, only, deadline)

    def website_failures(
        self, proxy: ProxySeen, probes: dict[str, tuple[str, int, str]], only: str | None, deadline: float
    ) -> dict[str, PageFailure | None]:
        if not (proxy.runs and probes):
            return {}
        hosts = {address: route.public_host or address for address, route in proxy.enabled_routes() if address in probes}
        if only is not None:
            return {only: self.proxy.why_web_address_fails(hosts[only], *probes[only])}
        answers = self.proxy.check_web_addresses({host: probes[address] for address, host in hosts.items()}, deadline)
        return {address: answers[host] for address, host in hosts.items() if host in answers}

    def check_heartbeat(self, container: str, path: str, port: int, deadline: float) -> PageFailure | None:
        if monotonic() >= deadline:
            return PageFailure(PageState.NOT_CHECKED, "The host deadline expired before the heartbeat check.")
        try:
            self.proxy.heartbeat(container, path, port, wait=False)
        except CheckFailed as error:
            return PageFailure(PageState.DOWN, str(error))
        return None

    def operation_product(self, name: str, generation: str) -> Product:
        return self.read_move_product(generation) if self.read_move_product else self.read_product(name)

    def description_of(self, product: str, generation: str = "") -> Product | ProductError:
        try:
            return self.operation_product(product, generation) if generation else self.read_product(product)
        except ProductError as error:
            return error
        except RecordError as error:
            return ProductError(str(error))

    def read_status(
        self,
        only: Lane | None = None,
        *,
        deadline: float | None = None,
        select: Callable[[Reading], Reading] | None = None,
        describe_lane: LaneDescriptionReader | None = None,
    ) -> Status:
        # A request taken up or ended while the host is read is at work on what was read.
        if deadline is None:
            deadline = monotonic() + INVENTORY_SECONDS
        at_work = self.read_working()
        by_name = cache(self.description_of)
        reading = self.read(
            EVERY_LANE if only is None else Scope(lane=only, web_addresses=True),
            deadline - INVENTORY_RESULT_SECONDS,
            select=select,
            describe=by_name,
            describe_lane=describe_lane,
        )
        cancels = self.read_cancels()
        requests = self.read_unfinished()
        at_work.update({(each.product, each.lane): each.work for each in requests if each.stands is Stands.WORKING})
        observed = [lane for lane in reading.lanes() if only is None or lane == only]

        def observed_lane(product: str, lane: str) -> Judgement:
            description = describe_lane(product, lane).product if describe_lane else by_name(product)
            roles = self.control_roles_for(product, lane)
            return judge(reading.lane(product, lane), description, at_work.get((product, lane)), control_roles=roles)

        judgements = [observed_lane(product, lane) for product, lane in observed]
        return Status(reading, judgements, web_addresses_judged(reading), requests, cancels)

    # The lane is read, and then the gate is asked, so the gate's answer is never older than the reading it is set beside.
    def move(
        self, target: LaneBuild, generation: str, attempt: int, witness: Witness = NOBODY, *, recover_first: bool = False
    ) -> MoveResult:
        return self.move_with_backup(target, generation, attempt, witness, recover_first=recover_first)

    def move_with_backup(
        self,
        target: LaneBuild,
        generation: str,
        attempt: int,
        witness: Witness,
        *,
        recover_first: bool = False,
        backup: tuple[int, Callable[[steps.VerifyReleaseBackup], None]] | None = None,
        first_production: bool = False,
        placed_data: str = "",
        old_site: OldSite | None = None,
        first_live_release: bool = False,
        check_host_backup: Callable[[], None] | None = None,
        recover_backup: BackupRefusal | None = None,
        backup_capture: str | None = None,
        save_deferral: Callable[[BackupRefusal], None] = lambda _refusal: None,
        release_reopening: Callable[[BackupRefusal], None] = lambda _refusal: None,
        resume_backup: Callable[[], None] | None = None,
        check_idle: Callable[[], None] | None = None,
        original: Product | None = None,
        testing_settings_change: bool = False,
        original_instance: RunningInstance | None = None,
        writes: ReleaseWriteCheck | None = None,
        forward: Callable[[], str | None] | None = None,
        public_address: str | None = None,
        previous_public_host: str | Literal[False] | None = False,
        check_website: bool = True,
        destination_checks: DestinationChecks | None = None,
        destination_refusal: str | None = None,
        settings_only: bool = False,
        requested_rollback: bool = False,
        replacing_unhealthy: bool = False,
        closed_generation: str = "",
        source_stays_closed: bool = False,
        control_permission: Callable[[str], str | None] | None = None,
    ) -> MoveResult:
        product = self.operation_product(target.product, generation)
        product = (
            product.model_copy(update={"sizing": original.sizing})
            if backup and original and original.odoo and target.lane == "production"
            else product
        )
        write_barrier = self.control_barrier(target, generation, backed=backup is not None)
        self.require_control_barrier(
            write_barrier,
            target,
            product,
            original,
            original_instance,
            backup,
            check_host_backup,
            first_production,
            (generation, witness.generation),
        )
        if backup is not None and target.settings_revision != product.settings_revision:
            raise Stopped("The accepted release settings no longer match the requested settings.")
        self.refuse_unusable_bridge(target, product, witness)
        copy_required = backup is not None or testing_settings_change or updating.tests_services_on_copy(product, target.lane)
        self.check_deployment_room(
            target.product,
            target.lane,
            product,
            witness,
            build=None if first_live_release else target.build,
            public_host=target.public_host,
            protected=copy_required,
        )
        check_copy_room = (
            None
            if copy_required
            else partial(self.check_deployment_room, target.product, target.lane, product, build=target.build, protected=True)
        )
        of = (
            target.model_copy(
                update={"run": product.run_for(target.lane), "settings_revision": product.settings_revision_for(target.lane)}
            ),
            product,
            generation,
            attempt,
            witness,
        )

        reserved: FreshNames | None = None
        recovery = (steps.BackupDeferred(recover_backup.reason, recover_backup),) if recover_backup is not None else ()

        def next_step(judged: Judgement, done: tuple[Event, ...], cancel: Cancel | None) -> updating.Decided:
            nonlocal reserved
            move = self.release(judged, (*recovery, *done), *of, fresh=reserved)
            self.check_public_host(move, cancel)
            receipt = write_barrier.receipt() if write_barrier is not None else None
            open_database, rollback_verified = self.control_release_state(write_barrier, receipt, move, writes, original_instance)
            if open_database is not None:
                return open_database
            protected = replace(
                move,
                recover_first=recover_first,
                resume_backup=resume_backup is not None,
                backup_registration=backup[0] if backup else None,
                backup_capture=backup_capture,
                first_production=first_production,
                placed_data=placed_data,
                old_site=old_site,
                first_live_release=first_live_release,
                original=original,
                testing_settings_change=testing_settings_change,
                original_instance=original_instance,
                rollback_verified=rollback_verified,
                open_to_new_writes=receipt is not None and receipt.phase == "checked",
                public_address=public_address,
                previous_public_host=previous_public_host,
                check_website=check_website,
                destination_checks=destination_checks or {},
                destination_refusal=destination_refusal,
                settings_only=settings_only,
                requested_rollback=requested_rollback,
                replacing_unhealthy=replacing_unhealthy or requested_rollback,
                closed_generation=closed_generation,
                source_stays_closed=source_stays_closed,
            )
            step = self.protect_first_start(self.decide_release(protected, cancel), witness)
            self.require_public_confirmation(protected, step)
            taking_closed = closed_generation and move.lane.route.installed_by.partition(" ")[0] == closed_generation
            if (
                not done
                and cancel is None
                and move.gate.verdict is Verdict.NONE
                and (taking_closed or placed_data or not move.lane.route.in_maintenance)
            ):
                if not target.published and isinstance(literal := product.named_build(target.product, target.build), Stop):
                    return literal
                if not isinstance(step, Done | Stop):
                    # Preparing the build uses neither proposed lane name.
                    reserved = move.fresh
                    return steps.PrepareBuild(of[0])
            reserved = None
            return step

        take = partial(
            self.take_release,
            target,
            backup[1] if backup else None,
            writes,
            forward=forward,
            check_host_backup=check_host_backup,
            first_production=first_production,
            write_barrier=write_barrier,
            placed_data=placed_data,
        )
        deferred = next(iter(recovery), None)

        def take_step(action: Action, by: Witness) -> Event:
            nonlocal deferred
            if isinstance(action, steps.EditRoute) and action.to == BACK_SOON and action.was is None:
                return self.take_release_close(
                    take,
                    action,
                    by,
                    check_host_backup,
                    resume_backup,
                    check_idle,
                    control=write_barrier is not None,
                    control_permission=control_permission,
                )
            self.invalidate_backup_before_reopening(action, deferred, release_reopening, by)
            event = self.try_release_step(
                take, action, by, check_copy_room, record_start_refusal=requested_rollback and product.guest_backup_only
            )
            if isinstance(event, steps.BackupDeferred):
                save_deferral(event.refusal)
                deferred = event
            return event

        with self.keep_control_in_maintenance(target, witness, write_barrier, original_instance):
            result = self.settle_move(
                target,
                product,
                once_storage_is_read(next_step, generation),
                take_step,
                witness,
                ran=(generation, attempt),
                earlier=original,
                write_barrier=write_barrier,
                previous_release=(original_instance, original)
                if (write_barrier is not None or replacing_unhealthy or requested_rollback) and original_instance and original
                else None,
                requested_rollback=requested_rollback,
                judged_work=Work.END_MAINTENANCE if placed_data else None,
            )
            self.finish_control_barrier(target, write_barrier, result, original_instance)
        self.wait_after_release_recovery(target, generation, attempt, witness, result, None if source_stays_closed else deferred)
        return result

    def control_barrier(self, target: LaneBuild, generation: str, *, backed: bool) -> ControlWriteBarrier | None:
        if not backed or (target.product, target.lane) != (CONTROL_PRODUCT, "production"):
            return None
        if self.control_door is None or not isinstance(self.host, ContainerHost) or not isinstance(self.proxy, TraefikProxy):
            raise Stopped("Run the production control release on its host with the NGINX write barrier.")
        try:
            return self.control_door.barrier(self.host, self.proxy, generation)
        except BarrierUnproven as error:
            raise Stopped(str(error)) from error

    @staticmethod
    def require_control_barrier(
        barrier: ControlWriteBarrier | None,
        target: LaneBuild,
        product: Product,
        original: Product | None,
        original_instance: RunningInstance | None,
        backup: tuple[int, Callable[[steps.VerifyReleaseBackup], None]] | None,
        check_host_backup: Callable[[], None] | None,
        first: bool,
        generations: tuple[str, str],
    ) -> None:
        if barrier is None:
            return
        if product.health_path != CONTROL_HEALTH_PATH:
            raise Stopped("The control write barrier needs the database-free /web/health route check.")
        if generations != (barrier.generation, barrier.generation):
            raise Stopped("The write barrier belongs to another release request.")
        if (
            (target.product, target.lane) != (CONTROL_PRODUCT, "production")
            or backup is None
            or check_host_backup is None
            or first
            or original is None
            or original_instance is None
            or product.database is None
        ):
            raise Stopped("The write barrier needs a backed-up move of the existing production control site.")
        # The route check reads no data, so only the Odoo checks show that the earlier build can read the current data.
        if product.odoo is None or original.odoo is None:
            raise Stopped("The control write barrier needs the Odoo checks of both builds.")

    @classmethod
    def control_release_state(
        cls,
        barrier: ControlWriteBarrier | None,
        receipt: BarrierReceipt | None,
        move: plan.Move,
        writes: ReleaseWriteCheck | None,
        earlier: RunningInstance | None,
    ) -> tuple[steps.OpenControlDatabase | steps.DisarmControlBarrier | steps.Check | steps.ReadPageAgain | None, bool]:
        if barrier is None:
            return None, bool(writes and writes.verified)
        if receipt is not None and receipt.phase == "fenced" and move.gate.verdict is not Verdict.COMMITTED:
            return cls.interrupted_control_switch(move, receipt, earlier), False
        if receipt is not None and receipt.phase == "arming" and move.gate.verdict is not Verdict.COMMITTED:
            data = cls.control_base_data(move, earlier)
            return steps.DisarmControlBarrier(data.databases[0].container), False
        if move.gate.verdict is Verdict.COMMITTED and move.lane.route.in_maintenance:
            cls.require_control_predecessor(move, earlier)
        if receipt is None and move.gate.verdict is Verdict.COMMITTED:
            return cls.require_open_control(move, barrier), False
        checked = cls.open_checked_control(move, receipt)
        if checked is None and receipt is not None and receipt.phase == "checked":
            return cls.check_open_control_database(move), False
        return checked, receipt is not None and receipt.phase == "returning"

    @classmethod
    def interrupted_control_switch(
        cls, move: plan.Move, receipt: BarrierReceipt, earlier: RunningInstance | None
    ) -> steps.DisarmControlBarrier:
        route = move.lane.route
        if (
            move.gate.verdict is not Verdict.NONE
            or receipt.attempt is None
            or not 0 < receipt.attempt < move.attempt
            or not route.in_maintenance
            or route.installed_by.partition(" ")[0] != move.generation
            or not is_loaded_as_written(route)
        ):
            reason = "The database is fenced and the control switch was not confirmed."
            raise BarrierUnproven(reason)
        data = cls.control_base_data(move, earlier)
        candidates = [
            part.container
            for part in move.lane.instances
            if part.generation == move.generation and not part.is_update and part.data_set == data.data_set
        ]
        if len(candidates) > 1:
            reason = "The interrupted control switch named more than one candidate on current data."
            raise BarrierUnproven(reason)
        return steps.DisarmControlBarrier(data.databases[0].container, receipt.attempt, next(iter(candidates), None))

    @classmethod
    def control_base_data(cls, move: plan.Move, earlier: RunningInstance | None) -> DataSet:
        cls.require_control_predecessor(move, earlier)
        data = move.lane.data_set(earlier.data_set) if earlier is not None else None
        if data is None or len(data.databases) != 1:
            raise BarrierUnproven("The database under the unfinished write barrier could not be identified.")
        return data

    @staticmethod
    def check_open_control_database(move: plan.Move) -> steps.Check | None:
        candidate = move.lane.active
        if candidate is None or candidate.container != move.gate.candidate or move.lane.web_address_failure is not None:
            return None
        for event in reversed(move.done):
            if isinstance(event, steps.OpenControlDatabase):
                break
            if isinstance(event, steps.CheckRefused) and event.container == candidate.container:
                raise BarrierUnproven(f"The switched control build failed on current data. {event.report}")
            if isinstance(event, steps.Check) and event.container == candidate.container:
                return None
        return move.product.check(candidate.container, events=candidate.events)

    @staticmethod
    def require_control_predecessor(move: plan.Move, earlier: RunningInstance | None) -> None:
        found = move.instance(earlier.container) if earlier is not None else None
        if (
            earlier is None
            or found is None
            or found.other_image
            or (found.build, found.generation, found.data_set, found.settings_revision)
            != (
                earlier.build,
                earlier.generation,
                earlier.data_set,
                earlier.settings_revision,
            )
        ):
            raise BarrierUnproven("The earlier control build on current data could not be confirmed.")

    # A switched release keeps its receipt until its door opens. Without one, the release finished or a person opened the
    # site, and nothing here may close it again.
    @staticmethod
    def require_open_control(move: plan.Move, barrier: ControlWriteBarrier) -> steps.ReadPageAgain | None:
        lane = move.lane
        serving = move.instance(lane.route.sends_visitors_to)
        data = lane.data_set(serving.data_set) if serving is not None else None
        if data is None or len(data.databases) != 1:
            raise NeedsOperator("The control release has no barrier receipt and its serving database could not be identified.")
        if not barrier.await_open(partial(barrier.is_open, data.databases[0].container)):
            raise NeedsOperator(
                "The control release has no barrier receipt, and NGINX and PostgreSQL did not both confirm the site is open. "
                "Nothing was changed. Asking again checks once more."
            )
        failure = lane.web_address_failure
        if failure is None:
            return None
        if failure.unconfirmed or not plan.page_rereads(move.done):
            return steps.ReadPageAgain(failure.why, once=True)
        raise NeedsOperator("The control release finished and its site is open, and it now fails its public check.")

    @staticmethod
    def open_checked_control(move: plan.Move, receipt: BarrierReceipt | None) -> steps.OpenControlDatabase | None:
        lane = move.lane
        if (
            move.gate.verdict is not Verdict.COMMITTED
            or move.gate.candidate is None
            or move.gate.candidate != lane.route.written
            or move.gate.candidate != lane.route.sends_visitors_to
            or not is_loaded_as_written(lane.route)
            or lane.web_address_failure is not None
            or (receipt is not None and receipt.phase == "checked")
        ):
            return None
        candidate = move.instance(move.gate.candidate)
        data = lane.data_set(candidate.data_set) if candidate is not None else None
        if data is None or len(data.databases) != 1:
            raise BarrierUnproven("The switched control database could not be identified.")
        return steps.OpenControlDatabase(data.databases[0].container)

    def finish_control_barrier(
        self, target: LaneBuild, barrier: ControlWriteBarrier | None, result: MoveResult, earlier: RunningInstance | None
    ) -> None:
        if barrier is None:
            return
        if result.outcome is steps.Outcome.BACKGROUND_SERVICE_FAILED and barrier.receipt() is not None:
            problem = result.error or "The control worker failed to start."
            raise RefreshWaiting(f"The control site is still in maintenance. {problem}", "Control administrator")
        if result.outcome not in (steps.Outcome.SWITCHED, steps.Outcome.PUBLIC_CHECK_FAILED):
            return
        returned = result.outcome is steps.Outcome.PUBLIC_CHECK_FAILED
        if not returned and barrier.receipt() is None:
            return
        if returned and (
            earlier is None or (result.container_receiving_visitors, result.data_set) != (earlier.container, earlier.data_set)
        ):
            raise BarrierUnproven("The release did not put the earlier control build back on current data.")
        self.open_control_door(target, barrier, result.container_receiving_visitors, earlier, returned=returned)

    def open_control_door(
        self,
        target: LaneBuild,
        barrier: ControlWriteBarrier,
        serving: str | None,
        earlier: RunningInstance | None = None,
        *,
        returned: bool = False,
    ) -> None:
        if serving is not None:
            try:
                barrier.host.prove_control_roles(serving, earlier=earlier)
            except ContainerHostError as error:
                raise RefreshWaiting(str(error), "Control administrator") from error
        receipt, door = barrier.receipt(), self.control_door
        # Without this release's receipt the door is open already, and people are on the site.
        if not returned and receipt and receipt.phase == "checked" and door and door.update_proxy:
            door.update_proxy()
            # The door is proven through one exact proxy, now and for the rest of the release, and that may be another one now.
            if renewed := self.control_barrier(target, barrier.generation, backed=True):
                barrier.door = renewed.door
        barrier.open_door(returned=returned)

    @contextmanager
    def keep_control_in_maintenance(
        self, target: LaneBuild, witness: Witness, barrier: ControlWriteBarrier | None, earlier: RunningInstance | None
    ) -> Generator[None]:
        try:
            yield
        except BarrierBusy as error:
            raise Waiting(str(error)) from error
        except DoorNotOpen as error:
            raise NeedsOperator(f"The control release finished. {error}") from error
        except (BarrierUnproven, Stopped, ContainerHostError, ProxyError) as error:
            if self.is_control_released(target, witness, barrier):
                if not isinstance(error, BarrierUnproven):
                    raise
                raise NeedsOperator(f"The control site is open. {error}") from error
            if not isinstance(error, BarrierUnproven) and not is_door_closed_by(barrier):
                raise
            # A wait or a host that did not answer is asked again and goes on from the same route; anything else leaves
            # the site in maintenance. Once the new build's database is open there is no way back, so the route stays on it.
            waiting = isinstance(error, Waiting | ContainerHostError | ProxyError)
            try:
                writers = writer_generations(barrier, witness, earlier)
                self.isolate_control_lane(target, witness, writers, close_route=not (waiting or is_open_to_new_writes(barrier)))
            except (Stopped, ContainerHostError, ProxyError) as failure:
                raise NeedsOperator(
                    f"The control site is behind its closed door, and its background service could not be confirmed stopped: "
                    f"{failure} {error}"
                ) from error
            if waiting:
                raise
            raise NeedsOperator(f"The control site is in maintenance. {error}") from error

    # A switched release keeps its receipt until its door opens. From then on visitors write, and nothing closes the site again.
    def is_control_released(self, target: LaneBuild, witness: Witness, barrier: ControlWriteBarrier | None) -> bool:
        if barrier is None or is_door_closed_by(barrier):
            return False
        gate = self.proxy.gate.verdict(web_address_of(target.product, target.lane), witness.generation)
        return gate.verdict is Verdict.COMMITTED

    # Behind the closed door nothing serves visitors, but a background service runs its jobs on its own. Only the
    # writers this release started are touched: a stale attempt must not stop a newer release's.
    def isolate_control_lane(self, target: LaneBuild, witness: Witness, writers: set[str], *, close_route: bool) -> None:
        address = web_address_of(target.product, target.lane)
        route = self.proxy.read().route_of(address)
        own_route = route.installed_by.partition(" ")[0] == witness.generation
        if close_route and own_route and not route.in_maintenance and route.written:
            self.take(steps.EditRoute(address, BACK_SOON, route.installed, was=route.written), witness)
        for part in self.host.read_for_move((target.product, target.lane)).background_services:
            if part.generation in writers and part.state is not InstanceState.STOPPED:
                self.take(steps.StopPart(part.container), witness)

    def check_public_host(self, move: plan.Move, cancel: Cancel | None) -> None:
        host = move.public_host
        if move.done or cancel or move.gate.verdict is not Verdict.NONE or move.lane.route.in_maintenance:
            return
        if self.proxy.production_alias and (not host or host == self.proxy.production_alias):
            reason = "The production alias needs a separate public hostname."
            raise Stopped(reason)
        if not host:
            return
        names = {name for name in (host, self.proxy.production_alias) if name}
        seen = self.proxy.read()
        for address in sorted((seen.written.keys() | seen.loaded.keys()) - {move.lane.web_address}):
            route = seen.route_of(address)
            loaded = route.loaded.seen if isinstance(route.loaded, Conflicting) else (route.loaded,)
            for part in (route.file, *loaded):
                if isinstance(part, (WrittenRoute, LoadedRoute)) and (shared := names.intersection((part.public_host, part.alias))):
                    reason = f"{address} still routes {shared.pop()}. Move or retire that lane first."
                    raise Stopped(reason)

    # The bridge port carries one bot's web part, so a second declaration on a host would let callers reach either.
    # A stopped proxy is started first, as the move would, so its listener and every loaded bridge can be read.
    def refuse_unusable_bridge(self, target: LaneBuild, product: Product, by: Witness) -> None:
        if not product.bridge or target.lane != "production":
            return
        own = web_address_of(target.product, target.lane)
        self.gate(by)
        seen = self.proxy.read()
        others = sorted(address for address in {*seen.written, *seen.loaded} if address != own and has_bridge(seen, address))
        if others:
            raise Stopped(f"Only one bot on a host may declare bridge, and {others[0]} already does. Nothing was started.")
        if not self.proxy.has_bridge_listener():
            raise RefreshWaiting(
                "The host's proxy has no port 8787 for bridge callers yet. The nightly proxy update opens it. To have it sooner, "
                "remove the launchplane-proxy container so Launchplane starts it again; that briefly interrupts every lane on "
                "the host. Nothing was started.",
                HOST_OPERATOR,
            )

    def read_data(self, found: DataSet) -> DataSet:
        read = self.host.inspect_data(found)
        if read.storage_error:
            raise StorageUnreadError(updating.storage_problem(read))
        return read

    def decide_release(self, move: plan.Move, cancel: Cancel | None) -> updating.Decided:
        try:
            step = updating.decide(move, cancel, self.read_data)
        except StorageUnreadError as error:
            return steps.Reread(str(error))
        if move.open_to_new_writes and isinstance(step, steps.EditRoute) and step.to == BACK_SOON:
            failure = move.lane.web_address_failure
            why = failure.why if failure else "It did not pass its public check."
            return steps.OperatorWait(f"The new site's database is open, so the earlier build can't come back. {why}")
        if isinstance(step, Done) and (copy := updating.unmerged_copy_in_use(move)):
            return steps.OperatorWait(
                f"The live site runs on {copy}, a copy that was never merged into its own data. Don't release it again or "
                "delete anything."
            )
        return step

    # A recovered bot is checked as its own accepted release described it, not as the failed candidate does.
    def settle_move(
        self,
        target: LaneBuild,
        product: Product,
        decide: Decide[MoveResult],
        take: Take,
        witness: Witness,
        *,
        ran: tuple[str, int],
        earlier: Product | None = None,
        write_barrier: ControlWriteBarrier | None = None,
        previous_release: tuple[RunningInstance, Product] | None = None,
        requested_rollback: bool = False,
        judged_work: Work | None = None,
    ) -> MoveResult:
        previous = self.previous_writer(target.product, target.lane, ran[0], witness) if product.single_instance else None
        recovery = earlier or product

        def handoff(action: Action, by: Witness) -> Event:
            nonlocal previous
            if isinstance(action, steps.StartStopped):
                self.require_restart(action.container, by, waiting=requested_rollback)
            if isinstance(action, steps.StartInstance | steps.StartStopped):
                current = self.writer(target.product, target.lane, previous=previous_release[0] if previous_release else None)
                previous = previous or current
                self.pause_writer(current, previous, action, by)
            event = take(action, by)
            if isinstance(event, steps.CheckRefused) and self.is_earlier_part(target, event.container, ran[0]):
                by.tell(f"{BOT_RESTART_REFUSED}{event.container}", event.report)
            return event

        try:
            result: MoveResult = settle(
                *self.judging(
                    target.product,
                    target.lane,
                    product,
                    Work.MOVE,
                    judged_work=judged_work,
                    write_barrier=write_barrier,
                    previous=previous_release,
                    pause_witness=witness if target.lane == "production" and write_barrier is None else None,
                ),
                decide,
                handoff if product.single_instance else take,
                witness,
            )
        except Cancelled, CouldNotPutBack, Stopped, ContainerHostError, ProxyError:
            if previous is not None and (
                not requested_rollback or not self.proxy.read().route_of(web_address_of(target.product, target.lane)).in_maintenance
            ):
                self.return_to_previous(target, ran, previous, recovery, witness)
            raise
        if previous and result.outcome is steps.Outcome.CHECK_FAILED and not requested_rollback:
            self.resume_writer(previous, recovery, witness)
        return result

    # A candidate the gate never switched to holds the lane's Discord identity without being accepted there, so it stops
    # before the earlier copy reconnects. The fence keeps a switch still on its way from landing on it afterwards; a
    # switched candidate is the lane's release and stays.
    def return_to_previous(
        self, target: LaneBuild, ran: tuple[str, int], previous: RunningInstance, product: Product, by: Witness
    ) -> None:
        current = self.writer(target.product, target.lane)
        if current is not None and current.container == previous.container:
            return
        if self.fence(target.product, target.lane, *ran, by).verdict is Verdict.COMMITTED:
            return
        if current is not None:
            by.hold()
            self.host.stop_part(current.container, by)
        self.resume_writer(previous, product, by)

    # Each lane of a bot has its own Discord identity, so a bot's writer is the one running copy in its lane.
    def writer(self, name: str, lane: str, *, previous: RunningInstance | None = None) -> RunningInstance | None:
        host = self.host.read_for_move((name, lane))
        copies = [
            part for part in host.instances if part.product == name and part.lane == lane and part.state != InstanceState.STOPPED
        ]
        if any(service.product == name for service in host.background_services) or len(copies) > 1:
            raise Stopped(f"Confirm the single writer for {lane} of {name}. The host reported conflicting copies.")
        if not copies:
            return None
        current = copies[0]
        known_restart = (
            previous is not None
            and current.state is InstanceState.RESTARTING
            and (current.container, current.generation, current.build) == (previous.container, previous.generation, previous.build)
        )
        if (
            current.is_update
            or not current.lane
            or current.other_image
            or (current.state != InstanceState.RUNNING and not known_restart)
        ):
            raise Stopped(f"Confirm the current writer {current.container} before moving {name}.")
        return current

    # This request's own candidates are stopped too when a move returns early; they are never the earlier writer.
    def previous_writer(self, name: str, lane: str, generation: str, by: Witness) -> RunningInstance | None:
        stops = by.commanded("stop")
        if not stops:
            return None
        candidates = {
            part.container: part
            for part in self.host.read_for_move((name, lane)).instances
            if part.product == name
            and part.lane == lane
            and part.state == InstanceState.STOPPED
            and part.generation != generation
            and not part.is_update
            and not part.other_image
        }
        return next((candidates[key] for key in stops if key in candidates), None)

    @staticmethod
    def resuming_bot(writer: RunningInstance | None, by: Witness) -> bool:
        if writer and writer.state != InstanceState.STOPPED:
            return writer.generation == by.generation
        # A stopped writer confirms a stop with a missing reply. A sent start cannot prove it came back.
        for command, confirmed in reversed(by.previous_commands):
            if confirmed or command.verb == "stop":
                return writer is None or command.verb != "start" or command.container != writer.container
        return bool(by.previous_commands)

    def pause_writer(self, current: RunningInstance | None, previous: RunningInstance | None, action: Action, by: Witness) -> None:
        if isinstance(action, steps.StartInstance) and not self.resuming_bot(current or previous, by):
            self.check_release_close(by.generation, self.release_start)
        if current is None or current.lane is None:
            return
        by.hold()
        self.host.stop_part(current.container, by)
        if active := self.writer(current.product, current.lane):
            raise Stopped(f"Could not confirm that {active.container} stopped. The next copy was not started.")
        by.tell(f"Confirmed {current.container} stopped before handoff", None)

    def is_earlier_part(self, target: LaneBuild, container: str, generation: str) -> bool:
        parts = self.host.read_for_move((target.product, target.lane)).instances
        return any(part.container == container and part.generation != generation for part in parts)

    @staticmethod
    def require_restart(container: str, by: Witness, *, waiting: bool = False) -> None:
        if container in by.failed_bot_restarts:
            if waiting:
                raise NeedsOperator(PREVIOUS_RESTART_EXHAUSTED if by.cancel_asked() else PREVIOUS_RESTART_FAILED)
            raise Stopped(
                f"{container} failed its heartbeat after an earlier restart by this request. Starting the bot again opens "
                "another Discord session, so the Director checks it first."
            )

    def resume_writer(self, previous: RunningInstance, product: Product, by: Witness) -> None:
        self.require_restart(previous.container, by)
        if previous.lane is None or self.writer(previous.product, previous.lane):
            raise Stopped("The failed copy is still running. Recovery cannot start another writer.")
        stopped = previous.model_copy(update={"state": InstanceState.STOPPED})
        if stopped not in self.host.read_for_move((previous.product, previous.lane)).instances:
            raise Stopped("The earlier instance changed. Check its identity before recovery.")
        by.hold()
        self.host.start_part(previous.container, by)
        self.verify_restarted_writer(previous, product, by)

    def verify_restarted_writer(self, previous: RunningInstance, product: Product, by: Witness) -> None:
        result = self.check(product.check(previous.container), with_log=False)
        if isinstance(result, steps.CheckRefused):
            by.tell(f"{BOT_RESTART_REFUSED}{previous.container}", result.report)
            by.hold()
            self.host.stop_part(previous.container, by)
            raise Stopped(f"The previous version couldn't restart on today's data. {result.report}")
        by.tell(f"Verified the earlier build on {previous.lane} after the failed handoff", None)

    def first_start_recorded(self, _step: steps.Initialize) -> bool:
        return False

    @staticmethod
    def require_public_confirmation(move: plan.Move, step: updating.Decided) -> None:
        if (
            isinstance(step, steps.ReadPageAgain)
            and move.gate.verdict is Verdict.COMMITTED
            and move.target.lane == "production"
            and move.target.product != CONTROL_PRODUCT
            and move.backup_registration is not None
            and plan.page_rereads(move.done) >= PUBLIC_REREADS
        ):
            reason = f"{step.reason} The route stayed open."
            raise ReleaseRecoveryWaiting(reason)

    def protect_first_start(self, step: updating.Decided, witness: Witness) -> updating.Decided:
        if isinstance(step, steps.Initialize) and step.unopened and self.first_start_was_used(step, witness):
            return Stop(f"The data set {step.found.data_set} was initialized or served before. Its database needs the operator.")
        return step

    def first_start_was_used(self, step: steps.Initialize, witness: Witness) -> bool:
        generation = step.found.first_start_generation
        return self.first_start_recorded(step) or (
            generation is not None
            and self.gate(witness).verdict(web_address_of(step.target.product, step.target.lane), generation).verdict
            is Verdict.COMMITTED
        )

    @staticmethod
    def try_release_step(
        take: Take,
        action: Action,
        by: Witness,
        check_copy_room: Callable[[Witness], None] | None = None,
        *,
        record_start_refusal: bool = False,
    ) -> Event:
        try:
            event = take(action, by)
        except ContainerHostRefused as error:
            if record_start_refusal and isinstance(action, steps.StartInstance):
                return steps.StartRefused(action.container, str(error))
            raise
        except GuestBackupUnavailable as error:
            if not isinstance(action, steps.OverlayStep) or action.operation != "seal":
                raise
            if by.wait_for_read is None:
                raise Waiting(str(error)) from error
            by.tell(named(action), str(error))
            by.wait_for_read()
            by.hold()
            if by.cancel_asked():
                return steps.GiveUp("The release was cancelled while waiting for storage.")
            try:
                return take(action, by)
            except GuestBackupUnavailable as pending:
                return steps.BackupDeferred(str(pending), BackupRefusal.STORAGE)
        if check_copy_room and isinstance(event, steps.ReadOdooUpdate) and event.modules:
            check_copy_room(by)
        return event

    def invalidate_backup_before_reopening(
        self,
        action: Action,
        deferred: steps.BackupDeferred | None,
        reopening: Callable[[BackupRefusal], None],
        witness: Witness,
    ) -> None:
        if deferred is None or not isinstance(action, steps.EditRoute) or action.to in (None, BACK_SOON):
            return
        verdict = self.gate(witness).verdict(action.web_address, witness.generation).verdict
        if verdict is Verdict.NONE:
            reopening(deferred.refusal)

    def take_release_close(
        self,
        take: Take,
        action: Action,
        by: Witness,
        check_host_backup: Callable[[], None] | None,
        resume_backup: Callable[[], None] | None,
        check_idle: Callable[[], None] | None,
        *,
        control: bool,
        control_permission: Callable[[str], str | None] | None,
    ) -> Event:
        permission = self.require_control_permission(control_permission) if control else self.release_start
        self.check_release_close(by.generation, permission)
        if check_host_backup is not None:
            check_host_backup()
        # Preparing the build can take long enough for the server's own backup to begin.
        if check_idle is not None:
            check_idle()
        if resume_backup is not None:
            resume_backup()
        self.check_release_close(by.generation, permission)
        return take(action, by)

    @staticmethod
    def require_control_permission(check: Callable[[str], str | None] | None) -> Callable[[str], str | None]:
        if check is None:
            reason = "The control release needs Launchplane's hold check before it can start."
            raise Stopped(reason)
        return check

    def check_release_close(self, generation: str, check: Callable[[str], str | None] | None) -> None:
        if check is not None:
            self.require_release_close(check(generation))

    @staticmethod
    def require_release_close(refusal: str | None) -> None:
        if refusal == RELEASE_HELD:
            raise RefreshWaiting(refusal, "Control administrator")
        if refusal:
            raise Stopped(refusal)

    def wait_after_release_recovery(
        self,
        target: LaneBuild,
        generation: str,
        attempt: int,
        witness: Witness,
        result: MoveResult,
        deferred: steps.BackupDeferred | None,
    ) -> None:
        if deferred is not None and result.outcome is steps.Outcome.NOT_UPDATED:
            if self.fence(target.product, target.lane, generation, attempt, witness).verdict is not Verdict.NONE:
                raise Waiting("Could not confirm the release stopped before switching.")
            raise HostBackupWaiting(deferred.refusal, recovered=True)

    def check_deployment_room(
        self,
        product: str,
        lane: str,
        description: Product,
        by: Witness,
        *,
        build: str | None = None,
        protected: bool = False,
        public_host: str | None = None,
    ) -> None:
        size = description.sizing
        if size is None or by.cancel_asked():
            return
        checked = f"{CAPACITY_CHECK}{size.label} ({size.mark})"
        if protected:
            checked += " with a database copy"
        if checked in by.capacity_checks:
            return
        found = self.read(Scope(lane=(product, lane), storage=False)).lane(product, lane)
        if by.generation and found.route.installed_by.partition(" ")[0] == by.generation:
            return
        active = found.active
        app, database = size.parts(database=description.database is not None)
        if active and build is not None:
            same_name = (found.route.public_host, found.route.alias) == (public_host, self.proxy.production_alias)
            same_build = active.build == build and same_name
            if same_build and active.settings_revision == description.settings_revision_for(lane) and active.size_mark == size.mark:
                return
            if active.data_set and not protected:
                database = None
        demand = app if database is None else Limit(app.cpu_millis + database.cpu_millis, app.memory + database.memory)
        # The checked copy starts only after the serving web has stopped. Both databases still need room.
        if (
            protected
            and lane == "production"
            and description.odoo
            and active
            and active.data_set
            and active.state == InstanceState.RUNNING
            and active.size_mark == size.mark
        ):
            demand = database or Limit(0, 0)
        self.host.deployment_room(demand, by, first=found.route.file is None and found.route.loaded is None)
        by.tell(checked, None)

    def take_release(
        self,
        target: LaneBuild,
        verify_backup: Callable[[steps.VerifyReleaseBackup], None] | None,
        writes: ReleaseWriteCheck | None,
        action: Action,
        witness: Witness,
        *,
        forward: Callable[[], str | None] | None = None,
        check_host_backup: Callable[[], None] | None = None,
        first_production: bool = False,
        write_barrier: ControlWriteBarrier | None = None,
        placed_data: str = "",
    ) -> Event:
        self.require_overlay_maintenance(action, target, witness)
        if isinstance(action, steps.OverlayStep) and action.operation == "seal":
            return self.seal_overlay(action, witness, forward)
        if isinstance(action, steps.VerifyReleaseBackup):
            if verify_backup is None:
                raise Stopped("No PBS backup verifier was supplied for the accepted release.")
            try:
                verify_backup(action)
            except HostBackupWaiting as error:
                return steps.BackupDeferred(str(error), error.refusal)
            except (ContainerHostError, Stopped) as error:
                return steps.GiveUp(str(error))
            return action
        if isinstance(action, steps.OpenControlDatabase | steps.VerifyRollback):
            return self.verify_release_writes(action, writes, write_barrier)
        if isinstance(action, steps.OpenControlDoor | steps.DisarmControlBarrier) and write_barrier is not None:
            self.lift_control_barrier(action, write_barrier, target, witness)
            return action
        if isinstance(action, steps.Switch) and verify_backup is not None:
            return self.take_release_switch(action, witness, writes, write_barrier, forward, check_host_backup, first_production)
        if placed_data:
            return self.take_placed_release(action, witness, forward)
        return self.take_behind_back_soon(web_address_of(target.product, target.lane), action, witness, with_logs=True)

    def lift_control_barrier(
        self,
        action: steps.OpenControlDoor | steps.DisarmControlBarrier,
        barrier: ControlWriteBarrier,
        target: LaneBuild,
        witness: Witness,
    ) -> None:
        if isinstance(action, steps.OpenControlDoor):
            self.open_control_door(target, barrier, action.container)
        else:
            self.disarm_control_barrier(action, barrier, target, witness)

    def disarm_control_barrier(
        self, action: steps.DisarmControlBarrier, barrier: ControlWriteBarrier, target: LaneBuild, witness: Witness
    ) -> None:
        if action.fenced_attempt is not None:
            address = web_address_of(target.product, target.lane)
            answer = self.fence(target.product, target.lane, witness.generation, witness.attempt - 1, witness)
            if answer.verdict is Verdict.COMMITTED:
                reason = "The control switch settled while recovery was checking it. Retrying from the gate's result."
                raise Waiting(reason)
            if answer.verdict is not Verdict.NONE:
                reason = "The database is fenced and the control switch was not confirmed."
                raise BarrierUnproven(reason)
            if action.candidate is not None:
                result = self.discard(steps.Discard(address, action.candidate, witness.generation, witness.attempt), witness)
                if not isinstance(result, steps.Discarded) or result.kept:
                    reason = "The unswitched control candidate could not be retired."
                    raise BarrierUnproven(reason)
        barrier.disarm(action.database, fenced_attempt=action.fenced_attempt)

    def take_placed_release(self, action: Action, witness: Witness, forward: Callable[[], str | None] | None) -> Event:
        if isinstance(action, steps.EditRoute) and action.was == BACK_SOON and action.to not in (None, BACK_SOON):
            if forward is not None and (refusal := forward()):
                return steps.CheckRefused(action.to, refusal)
            closed = self.proxy.read().route_of(action.web_address)
            host = closed.public_host or action.web_address
            # A refusal here stops a good site, so one missed answer is asked again.
            if self.proxy.why_web_address_fails(host, BACK_SOON) and (failure := self.proxy.why_web_address_fails(host, BACK_SOON)):
                return steps.CheckRefused(action.to, failure.why)
            if self.gate(witness).verdict(action.web_address, witness.generation) != GateAnswer(Verdict.COMMITTED, action.to):
                return steps.CheckRefused(action.to, "The gate could not confirm the checked site. The route stays closed.")
            if refusal := self.connect_live(lane_at_address(action.web_address), action.to, private=action.private):
                return steps.CheckRefused(action.to, refusal)
        if isinstance(action, steps.StartBackgroundService) and (
            refusal := self.connect_live((action.target.product, action.target.lane), action.instance)
        ):
            return steps.BackgroundServiceRefused(background_service_container_of(action.instance), refusal)
        return self.take(action, witness, behind_back_soon=True)

    def verify_release_writes(
        self,
        action: steps.OpenControlDatabase | steps.VerifyRollback,
        writes: ReleaseWriteCheck | None,
        barrier: ControlWriteBarrier | None,
    ) -> Event:
        if barrier is not None:
            barrier.reopen_database(action.database, returning=isinstance(action, steps.VerifyRollback))
            return action
        if not isinstance(action, steps.VerifyRollback) or writes is None:
            raise NeedsOperator("Production is in maintenance. No write position was saved for this release.")
        try:
            writes.verify(self.host.database_write_position(action.database))
        except ContainerHostError as error:
            raise NeedsOperator(
                "Production is in maintenance on the candidate data. Its write position could not be verified."
            ) from error
        writes.verified = True
        return action

    def take_release_switch(
        self,
        action: steps.Switch,
        witness: Witness,
        writes: ReleaseWriteCheck | None,
        barrier: ControlWriteBarrier | None,
        forward: Callable[[], str | None] | None,
        check_host_backup: Callable[[], None] | None,
        first_production: bool,
    ) -> Event:
        if barrier is None:
            return self.switch_with_write_position(
                action,
                witness,
                writes,
                forward=forward,
                check_host_backup=None if action.after_merge else check_host_backup,
                first_production=first_production,
            )
        if action.write_database is None or not action.after_merge:
            raise BarrierUnproven("The switch could not identify the checked control database on plain data.")
        self.require_release_close(forward() if forward else None)
        barrier.arm(action.write_database, witness.attempt)
        return self.take_behind_back_soon(action.web_address, action, witness, with_logs=True)

    def seal_overlay(self, action: steps.OverlayStep, witness: Witness, forward: Callable[[], str | None] | None) -> Event:
        if forward and (refusal := forward()):
            return steps.CopyRefused(action.destination, refusal)
        try:
            return self.take(action, witness, behind_back_soon=False)
        except ContainerHostRefused as error:
            return steps.CopyRefused(action.destination, str(error))

    def require_overlay_maintenance(self, action: Action, target: LaneBuild, witness: Witness) -> None:
        if not isinstance(action, steps.OverlayStep):
            return
        route = self.proxy.read().route_of(web_address_of(target.product, target.lane))
        if not route.in_maintenance or not is_loaded_as_written(route) or route.installed_by.partition(" ")[0] != witness.generation:
            raise Waiting("The overlay action needs this release's installed maintenance route.")

    def switch_with_write_position(
        self,
        action: steps.Switch,
        witness: Witness,
        writes: ReleaseWriteCheck | None,
        *,
        forward: Callable[[], str | None] | None = None,
        check_host_backup: Callable[[], None] | None = None,
        first_production: bool = False,
    ) -> Event:
        if action.empty_data:
            if check_host_backup is not None:
                check_host_backup()
            self.require_release_close(forward() if forward else None)
            if writes:
                self.require_release_close(writes.save(""))
            elif forward:
                raise Stopped("The worker cannot record this release switch.")
            return self.take(action, witness, behind_back_soon=False)
        if writes is None or action.write_database is None:
            return steps.GiveUp("The candidate database could not be identified to save its write position.")
        try:
            position = self.host.database_write_position(action.write_database)
        except ContainerHostError as error:
            if first_production:
                raise Stopped(str(error)) from error
            return steps.GiveUp(str(error))
        return self.switch_database(action, witness, writes, position, forward, check_host_backup, first_production)

    def switch_database(
        self,
        action: steps.Switch,
        witness: Witness,
        writes: ReleaseWriteCheck,
        position: str,
        forward: Callable[[], str | None] | None,
        check_host_backup: Callable[[], None] | None,
        first_production: bool,
    ) -> Event:
        refusal = forward() if forward else None
        if not refusal:
            try:
                if check_host_backup is not None:
                    check_host_backup()
            except HostBackupWaiting as error:
                if first_production:
                    raise
                return steps.BackupDeferred(str(error), error.refusal)
            refusal = writes.save(position)
        if first_production:
            self.require_release_close(refusal)
        elif refusal:
            return steps.GiveUp(refusal)
        return self.take_behind_back_soon(action.web_address, action, witness, with_logs=True)

    def release(
        self,
        judged: Judgement,
        done: tuple[Event, ...],
        to: LaneBuild,
        product: Product,
        generation: str,
        attempt: int,
        by: Witness,
        *,
        fresh: FreshNames | None = None,
    ) -> plan.Move:
        verdict = self.gate(by).verdict(web_address_of(to.product, to.lane), generation)
        return plan.Move(
            judged,
            to,
            product,
            fresh or self.name_fresh(to),
            done,
            generation,
            attempt,
            verdict,
            production_alias=self.proxy.production_alias,
            earlier_problems=by.earlier_problems,
            previous_starts=by.commanded("start"),
        )

    def restart(self, _request: Request, _witness: Witness, /) -> MaintenanceResult:
        reason = "Restart requires the production worker."
        raise Stopped(reason)

    def refresh(self, request: Request, attempt: int, witness: Witness = NOBODY) -> MoveResult:
        raise Stopped("No backup storage is configured for testing refresh.")

    # The gate is a command in the proxy's container, so a proxy that is absent or stopped is started before a move asks.
    def gate(self, by: Witness = NOBODY) -> AskedGate:
        if not self.proxy.is_running():
            by.hold()
            self.proxy.start()
        return self.proxy.gate

    # After a move failed with no verdict and its attempt was fenced. It reads nothing of the product's description:
    # what the generation made is known by its stamp.
    def clean_up(
        self,
        product: str,
        lane: str,
        generation: str,
        attempt: int,
        by: Witness = NOBODY,
        *,
        logins: bool,
        first_production: bool = False,
    ) -> list[str]:
        of = (LaneBuild(product=product, lane=lane, build=""), Product(), generation, attempt, by)
        return settle(
            *self.judging(product, lane, self.description_of(product, generation), Work.MOVE),
            lambda judged, done, _cancel: plan.decide_clean_up(
                replace(self.release(judged, done, *of), first_production=first_production), logins=logins
            ),
            self.take,
            by,
        ).logins_not_read

    # Names what it deleted. What the server won't delete now goes with the next update that ends.
    def clear_old_copies(self, product: str, lane: str, generation: str, by: Witness = NOBODY) -> set[str]:
        gone: set[str] = set()

        def take(action: Action, witness: Witness) -> Event:
            event = self.take_behind_back_soon(web_address_of(product, lane), action, witness)
            if isinstance(event, steps.DeleteDataSet):
                gone.add(event.found.data_set)
            return event

        try:
            settle(
                *self.judging(product, lane, self.description_of(product, generation), Work.MOVE),
                lambda judged, done, _cancel: updating.old_copy_step(judged, done) or Done(gone),
                take,
                by,
            )
        except (Stopped, ContainerHostError, ProxyError) as error:
            by.tell("clear the old copies", str(error))
        return gone

    # Before an ending that is no release is written: the gate confirms none, and no switch of this attempt or an earlier
    # one can rename after it. A host that refuses to run it has given no answer.
    @observing()
    def fence(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY) -> GateAnswer:
        return self.gate(by).fence(web_address_of(product, lane), generation, attempt)

    # A route that cannot be read may be the back soon page's.
    def is_closed(self, product: str, lane: str, generation: str) -> bool:
        route = self.read(ROUTES_ONLY).proxy.route_of(web_address_of(product, lane))
        return BACK_SOON in route.names or isinstance(route.file, Unread) or isinstance(route.loaded, Conflicting)

    # A cancel of a move, carried to the gate by whoever asks. Why it came too late, or None when it won there.
    def abandon(self, product: str, lane: str, generation: str) -> str | None:
        web_address = web_address_of(product, lane)
        answer = self.gate().abandon(web_address, generation)
        return plan.too_late_to_cancel(web_address) if answer.verdict is Verdict.COMMITTED else None

    def retire(
        self,
        product: str,
        lane: str,
        delete_data_set: str | None = None,
        witness: Witness = NOBODY,
        *,
        delete_all_data: bool = False,
    ) -> RetireResult:
        def take(action: Action, by: Witness) -> Event:
            if isinstance(action, steps.DeleteDataSet):
                by.tell(observed_for_deletion(action.found.data_set), None)
                by.hold()
            return self.take(action, by)

        return settle(
            *self.judging(product, lane, self.description_of(product, witness.generation), Work.RETIRE),
            lambda judged, done, cancel: plan.decide_retire(judged, delete_data_set, done, cancel, delete_all_data=delete_all_data),
            take,
            witness,
        )

    def begin_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        judging = self.judging(product, lane, self.operation_product(product, witness.generation), Work.BEGIN_MAINTENANCE)
        return settle(*judging, maintenance.decide_begin, self.take, witness)

    def end_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        # The mark is looked at first: on a lane that is not in maintenance nothing is changed and no part is read. A mark
        # that is no answer is not taken for no mark.
        web_address = web_address_of(product, lane)
        route = self.read(ROUTES_ONLY).proxy.route_of(web_address)
        witness.look(route, ())
        if not (route.in_maintenance or isinstance(route.file, Unread) or isinstance(route.loaded, Conflicting)):
            if not route.proxy_runs and isinstance(route.file, WrittenRoute):
                self.gate(witness)
            if (route.proxy_runs or isinstance(route.file, WrittenRoute)) and not is_loaded_as_written(route):
                self.proxy.await_route(
                    web_address,
                    route.written,
                    port=route.file.port if isinstance(route.file, WrittenRoute) else DEFAULT_HTTP_PORT,
                    events=route.events,
                    private=route.private,
                    public_host=route.public_host,
                )
            return maintenance.answer_for(LaneReading(product, lane, route), MaintenanceOutcome.NOT_IN_MAINTENANCE)
        description = self.operation_product(product, witness.generation)

        def reopen(action: Action, by: Witness) -> Event:
            return self.take(action, by, behind_back_soon=True)

        return settle(
            # Turned back, it is stopping the lane again, and the lane is judged as one going into maintenance.
            *self.judging(product, lane, description, Work.END_MAINTENANCE, Work.BEGIN_MAINTENANCE),
            lambda judged, done, cancel: maintenance.decide_end(judged, description, done, cancel),
            reopen,
            witness,
        )

    def copy(self, product: str, lane: str, generation: str, witness: Witness = NOBODY) -> CopyResult:
        description = self.operation_product(product, generation)
        fresh = self.name_fresh(LaneBuild(product=product, lane=lane, build="")).data_set
        return settle(
            *self.judging(product, lane, description, Work.COPY),
            lambda judged, done, cancel: copying.decide(copying.Copying(judged, description, generation, fresh, done), cancel),
            partial(self.take_behind_back_soon, web_address_of(product, lane)),
            witness,
        )

    # How a call reads its lane, and how it judges what it read. A move answers from what the status call sees, so it
    # asks its lane's web address too.
    def judging(
        self,
        product: str,
        lane: str,
        description: Product | ProductError,
        work: Work,
        turned_back: Work | None = None,
        *,
        judged_work: Work | None = None,
        write_barrier: ControlWriteBarrier | None = None,
        pause_witness: Witness | None = None,
        previous: tuple[RunningInstance, Product] | None = None,
    ) -> tuple[Callable[[], LaneReading], Callable[[LaneReading, bool], Judgement]]:
        scope = Scope(lane=(product, lane), web_addresses=work.switches_route, storage=work is not Work.MOVE)

        def read_lane() -> LaneReading:
            receipt = write_barrier.receipt() if write_barrier is not None else None
            if receipt is not None and receipt.phase == "fenced":
                found = self.read(replace(scope, web_addresses=False)).lane(product, lane)
                loaded = found.route.loaded
                if isinstance(loaded, LoadedRoute) and found.route.sends_visitors_to not in (None, BACK_SOON):
                    failure = self.proxy.why_control_health_fails(found.web_address, loaded.container)
                    return replace(found, web_address_failure=failure)
                return found
            found = self.read(scope, describe=lambda _: description, previous=previous).lane(product, lane)
            if pause_witness is not None:
                self.observe_release_pause(found, pause_witness)
            return found

        normal = judged_work or work
        roles = self.control_roles_for(product, lane, previous[0] if previous is not None else None)

        return (
            read_lane,
            lambda read, back: judge(read, description, (turned_back or normal) if back else normal, control_roles=roles),
        )

    def control_roles_for(self, product: str, lane: str, earlier: RunningInstance | None = None) -> ControlScopes | None:
        if (product, lane) == (CONTROL_PRODUCT, "production") and isinstance(self.host, ContainerHost):
            roles = self.host.control_roles
            return roles.scopes(earlier) if roles is not None else None
        return None

    @staticmethod
    def observe_release_pause(lane: LaneReading, witness: Witness) -> None:
        route = lane.route
        if route.sends_visitors_to == BACK_SOON:
            started = route.back_soon_since
            if route.back_soon_runs and route.installed_by.partition(" ")[0] == witness.generation and started is not None:
                witness.observe_pause(True, started)
        elif (
            isinstance(route.file, WrittenRoute)
            and lane.active is not None
            and is_loaded_as_written(route)
            and lane.web_address_failure is None
        ):
            witness.observe_pause(False, route.file.written_at)

    # A check of its own, whatever the step was decided from: read from the routes the proxy has loaded at the moment
    # of the action, and from no stamp or mark. A retire has removed the route by then, and the old instance of a
    # move is retired once the proxy has loaded the switch, so neither is stopped by it.
    def refuse_to_take_from_visitors(self, action: Action) -> None:
        if isinstance(action, steps.Retire | steps.StopPart | steps.StopDatabase):
            containers = {action.container}
        elif isinstance(action, steps.DeleteDataSet):
            containers = {database.container for database in action.found.databases}
        else:
            return
        proxy = self.proxy.read()
        if not proxy.runs:
            raise Waiting(f"Launchplane was about to {named(action)}. Loaded routes could not be read because the proxy is stopped.")
        for web_address, route in sorted(proxy.loaded.items()):
            if isinstance(route, Conflicting):
                why = f"{route}, so where those visitors go is not known"
            elif route.container in containers:
                why = f"The proxy sends the visitors of {web_address} to what it would take away, so that was left running"
            else:
                continue
            raise Waiting(f"Launchplane was about to {named(action)}. {why}. Nothing more was done.")

    # A part that fails behind the back soon page is stopped before its log is read, so its refusal carries no log yet.
    def take(self, action: Action, witness: Witness, *, behind_back_soon: bool = False) -> Event:
        self.refuse_to_take_from_visitors(action)
        if isinstance(action, steps.EditRoute):
            return self.edit_route(action, witness)
        if isinstance(action, steps.Check):
            return self.check_for_move(action, witness, with_log=not behind_back_soon)
        if isinstance(action, steps.AwaitBackgroundService):
            return self.await_background_service(action.container, with_log=not behind_back_soon)
        if isinstance(action, steps.ReadLog):
            return self.read_log(action.container)
        if isinstance(action, steps.RemoveLogins):
            unread = self.host.remove_unheld_logins(action.database, witness, release_copy_of=action.release_copy_of)
            return action if unread is None else steps.LoginsUnread(action.database, str(unread))
        if isinstance(action, steps.StartStopped):
            try:
                self.host.start_part(action.container, witness)
            except ContainerHostRefused as error:
                return steps.StartRefused(action.container, str(error))
            return action
        if isinstance(action, steps.Switch):
            return self.switch_route(action)
        if isinstance(action, steps.Discard):
            return self.discard(action, witness)
        result = TAKE[type(action)](self.host, self.proxy, action, witness)
        return result if isinstance(result, steps.Refused | steps.ReadOdooUpdate) else action

    # Whether a step makes something for the copy of the update at work, before its switch is decided. The way back makes
    # the same kinds of parts for the version that was serving, and after a switch the site itself runs on such a copy.
    def makes_an_undecided_copy(self, web_address: str, action: Action, witness: Witness) -> bool:
        if not isinstance(action, steps.CreateDataSetNetwork | steps.CreateDatabase) or not witness.generation:
            return False
        lane = self.read(Scope(lane=(action.product, action.lane), storage=False)).lane(action.product, action.lane)
        copy = lane.data_set(action.data_set)
        if copy is None or copy.copy_of is None or copy.generation != witness.generation:
            return False
        return self.gate(witness).verdict(web_address, witness.generation).verdict is Verdict.NONE

    # Behind the back soon page Docker's no ends nothing: a copy refused is given up, as is one refused a part three times
    # in a row, and any other step is tried again from a later reading until the lane is back. While the routes file sends
    # visitors elsewhere, a refusal fails the request as any does.
    def take_behind_back_soon(self, web_address: str, action: Action, witness: Witness, *, with_logs: bool = False) -> Event:
        try:
            return self.take(action, witness, behind_back_soon=not with_logs)
        except ContainerHostError as error:
            # An old copy's deletion that Docker did not answer counts as one it refused, so it too is given up on.
            if isinstance(action, steps.DeleteDataSet):
                return steps.DeletionRefused(action.found.data_set, str(error))
            if isinstance(action, steps.PrepareBuild) or not isinstance(error, ContainerHostRefused):
                raise
            if isinstance(action, steps.CloneDataSet):
                return steps.CopyRefused(action.destination, str(error))
            if isinstance(action, steps.Retire) and action.may_stay:
                return steps.RemovalRefused(action.container, str(error))
            if isinstance(action, steps.ReadOdooUpdate) and self.proxy.read().route_of(web_address).in_maintenance:
                return steps.GiveUp(str(error))
            if not self.proxy.read().route_of(web_address).in_maintenance:
                raise
            if self.makes_an_undecided_copy(web_address, action, witness):
                time.sleep(SECONDS_BETWEEN_REFUSALS)
                return steps.PartRefused(web_address, f"{updating.COPY_REFUSED} {error}")
            raise Waiting(f"{error} The site is in maintenance. Launchplane will try again.") from error

    def connect_live(self, lane: Lane | None, container: str, *, private: bool = False) -> str | None:
        if lane and lane[1] == "production" and lane[0] != CONTROL_PRODUCT and not private and not self.proxy.prelaunch:
            try:
                self.host.connect_live(container)
            except ContainerHostRefused as error:
                return str(error) or "Docker refused the website connection."
        return None

    def switch_route(self, action: steps.Switch) -> Event:
        if (action.empty_data or action.write_database) and (
            refusal := self.connect_live(lane_at_address(action.web_address), action.container, private=action.private)
        ):
            return steps.CheckRefused(action.container, refusal)
        try:
            answer = self.proxy.switch(
                action.web_address,
                action.generation,
                action.attempt,
                action.container,
                action.port,
                events=action.events,
                private=action.private,
                bridge=action.bridge,
                public_host=action.public_host,
                **({"expected_route": action.expected_route} if action.expected_route else {}),
            )
        except (GateAddressTaken, GateRouteChanged) as error:
            return steps.CheckRefused(action.container, str(error))
        return steps.Switched(action.container, answer == GateAnswer(Verdict.COMMITTED, action.container))

    def edit_route(self, action: steps.EditRoute, witness: Witness) -> Event:
        edit = self.proxy.edit(
            action.web_address,
            witness.generation,
            witness.attempt,
            action.read,
            action.to,
            action.port,
            events=action.events,
            private=action.private,
            bridge=action.bridge,
            public_host=action.public_host,
        )
        if edit == LOST:
            return steps.Refused(action.web_address, "The gate left the route: it was not the one read.")
        return replace(action, already=edit == ALREADY)

    # The one removal of an instance of a release. The gate is asked about the generation that made it, and obeyed: one
    # it says was renamed to stays. Otherwise, the gate has taken away every permission to switch to it, and it goes. One
    # no release made has no rename that could be on its way to it.
    def discard(self, action: steps.Discard, by: Witness) -> Event:
        made_by, container = action.generation, action.container
        if made_by is not None:
            answer = self.proxy.gate.discard(action.web_address, made_by, action.attempt, container)
            if answer == GateAnswer(Verdict.COMMITTED, container):
                return steps.Discarded(container, kept=True)
        self.refuse_to_take_from_visitors(steps.Retire(container))
        try:
            self.host.retire_instance(container, by)
        except ContainerHostRefused as error:
            return steps.RemovalRefused(container, str(error))
        return steps.Discarded(container, kept=False)

    def read_log(self, container: str) -> Event:
        try:
            return steps.LogRead(container, self.host.read_log_tail(container))
        except ContainerHostError as error:
            return steps.LogRead(container, "", unreadable=str(error))

    def refusal(self, error: CheckFailed | PartStopped, container: str, *, with_log: bool) -> str:
        return plan.failure_report(str(error), self.host.read_log_tail(container)) if with_log else str(error)

    @observing()
    def check_for_move(self, check: steps.Check, witness: Witness, *, with_log: bool) -> Event:
        if check.earlier is None:
            return self.check(check, with_log=with_log)
        key, phase = check.earlier
        if phase == "before maintenance":
            result = self.host.run_in(check.container, list(check.command))
            problem = kind_check_failure(check.container, result.output) if not result.succeeded and result.output.strip() else None
            witness.tell(f"{EARLIER_CHECK}{key}", problem)
            witness.earlier_checks[key] = problem
            if witness.earlier_problems.get(key):
                witness.tell(f"{EARLIER_PROBLEM}{key}", None)
                witness.earlier_problems[key] = None
            return check
        previous = witness.earlier_checks.get(key)
        result = self.check(check, with_log=with_log and not previous)
        if isinstance(result, steps.Check) and witness.earlier_problems.get(key):
            witness.tell(f"{EARLIER_PROBLEM}{key}", None)
            witness.earlier_problems[key] = None
        if not previous or not isinstance(result, steps.CheckRefused) or result.report != previous:
            return result
        visitors = self.check(replace(check, command=()), with_log=with_log)
        if not isinstance(visitors, steps.Check):
            return visitors
        witness.tell(f"{EARLIER_PROBLEM}{key}", previous)
        witness.earlier_problems[key] = previous
        return replace(check, earlier_problem=previous)

    @observing()
    def check(self, check: steps.Check, *, with_log: bool) -> Event:
        with_log = with_log and check.quotes_log
        if check.source_attachment:
            result = self.host.run_in(check.container, list(check.command))
            return check if result.succeeded else steps.CheckRefused(check.container, result.output)
        if check.lane is not None:
            expected = site_lane(check.lane)
            if self.host.site_lane_said_by(check.container) != expected:
                reason = f"Cannot open {check.container}. It needs {SITE_LANE_VARIABLE} set to {expected} for {check.lane}."
                return steps.CheckRefused(check.container, reason)
        try:
            if check.match_origin and not check.website_url:
                raise CheckFailed(steps.PUBLIC_ADDRESS_REQUIRED)
            if check.heartbeat:
                self.proxy.heartbeat(check.container, check.health_path, check.port, wait=True)
            else:
                self.proxy.check_instance(
                    check.container,
                    check.health_path,
                    check.command,
                    check.port,
                    updated_copy=check.first_process,
                    events=check.events,
                )
            if check.website_url:
                self.proxy.check_canonical(check.container, check.port, check.website_url, match_origin=check.match_origin)
            if check.first_process and (restarts := self.host.restarts(check.container)):
                raise CheckFailed(NOT_THE_FIRST.format(container=check.container, restarts=restarts))
        except CheckFailed as error:
            return steps.CheckRefused(
                check.container, self.refusal(error, check.container, with_log=with_log and not check.heartbeat)
            )
        return check

    @observing()
    def await_background_service(self, container: str, *, with_log: bool) -> Event:
        try:
            self.host.await_background_service(container, BACKGROUND_SERVICE_STEADY_SECONDS)
        except PartStopped as error:
            return steps.BackgroundServiceRefused(container, self.refusal(error, container, with_log=with_log))
        return steps.AwaitBackgroundService(container)
