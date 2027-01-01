from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, Field

from launchplane.backup import BackupFacts, Snapshot
from launchplane.host_backup import BackupRefusal
from launchplane.instance import DEFAULT_HTTP_PORT, DataSet, DataSetUse, LaneBuild
from launchplane.sizing import Limit
from launchplane.test_settings import TestEndpoint

PUBLIC_ADDRESS_REQUIRED: Final = "Set the product's Website before releasing its declared website page."


class Outcome(StrEnum):
    SWITCHED = "switched"
    CHECKED = "checked"
    PUBLIC_CHECK_FAILED = "public check failed"
    UNCHANGED = "unchanged"
    REPAIRED = "repaired"
    SERVING = "serving"
    CHECK_FAILED = "check failed"
    NOT_UPDATED = "not updated"
    BACKGROUND_SERVICE_FAILED = "background service failed"


# Every answer says which servers did not tell their logins, so that none was looked for there.
class Result(BaseModel):
    logins_not_read: list[str] = []


class MoveResult(Result):
    product: str
    lane: str
    build: str
    web_address: str
    outcome: Outcome
    container_receiving_visitors: str | None
    data_set: str | None = None
    did: list[str] = []
    # Each command for a part that may have been sent and had no answer, so `did` cannot say whether it was done.
    not_answered: list[str] = []
    error: str | None = None
    reopened_with_previous_problem: bool = Field(default=False, exclude_if=lambda present: not present)


class RetireOutcome(StrEnum):
    RETIRED = "retired"
    DELETED = "deleted"
    UNCHANGED = "unchanged"


class RetireResult(Result):
    not_answered: list[str] = Field(default_factory=list, exclude_if=lambda lines: not lines)
    product: str
    lane: str
    web_address: str
    outcome: RetireOutcome
    route_removed_to_container: str | None
    retired_containers: list[str] = []
    deleted_data_set: str | None = None
    kept_data_sets: list[str] = []


class MaintenanceOutcome(StrEnum):
    IN_MAINTENANCE = "in maintenance"
    DATABASE_KILLED = "database killed"
    ENDED = "ended"
    NOT_IN_MAINTENANCE = "not in maintenance"
    WEB_PART_FAILED = "web part failed"
    BACKGROUND_SERVICE_FAILED = "background service failed"


class MaintenanceResult(Result):
    product: str
    lane: str
    web_address: str
    outcome: MaintenanceOutcome
    in_maintenance: bool
    since: datetime | None = None
    error: str | None = None


class CopyOutcome(StrEnum):
    COPIED = "copied"
    NOT_COPIED = "not copied"


class CopyResult(Result):
    outcome: CopyOutcome
    container_receiving_visitors: str | None
    data_set: str | None
    copied_to: str | None
    error: str | None = None


# The answer of a request that a cancel ended: what was done to put its lane back as it was.
PREVIOUS_CHECK_PROBLEM: Final = "The earlier version reopened with its previous check problem: "


class PutBack(Result):
    not_answered: list[str] = Field(default_factory=list, exclude_if=lambda lines: not lines)
    put_back: list[str] = []
    # Data sets the request made. Putting a lane back never deletes data, so they stay.
    data_sets_kept: list[str] = []
    # What was found on the lane when the cancel ended, whoever left it.
    findings: list[str] = []
    earlier_problem: str | None = Field(default=None, exclude_if=lambda problem: problem is None)


@dataclass(frozen=True)
class FreshNames:
    container: str
    data_set: str


# The `generation` of a step is the stamp put on what it makes.
@dataclass(frozen=True)
class StartProxy:
    pass


@dataclass(frozen=True)
class AwaitRoute:
    web_address: str
    container: str | None
    # Whether the proxy must also have the route enabled, so that visitors are sent there.
    enabled: bool = False
    port: int = DEFAULT_HTTP_PORT
    events: bool = False
    private: bool = False
    public_host: str | None = None


@dataclass(frozen=True)
class CreateDataSetNetwork:
    product: str
    lane: str
    data_set: str
    generation: str | None = None


@dataclass(frozen=True)
class CreateDataSetVolume:
    product: str
    lane: str
    data_set: str
    files: bool = False
    copy_of: str | None = None
    generation: str | None = None
    release_copy: bool = False

    @property
    def volume(self) -> str:
        return "files volume" if self.files else "database volume"


@dataclass(frozen=True)
class CloneDataSet:
    product: str
    lane: str
    source: str
    destination: str
    generation: str
    volumes: tuple[str, ...]
    backup: BackupFacts | None = None
    release_copy: bool = False


@dataclass(frozen=True)
class OverlayStep:
    operation: Literal["seal", "merge", "discard"]
    source: str
    destination: str
    facts: BackupFacts | None = None


@dataclass(frozen=True)
class VerifyReleaseBackup:
    facts: BackupFacts
    copy: str
    switching: bool = False


@dataclass(frozen=True)
class VerifyRollback:
    database: str


@dataclass(frozen=True)
class OpenControlDatabase:
    database: str


@dataclass(frozen=True)
class OpenControlDoor:
    container: str


@dataclass(frozen=True)
class DisarmControlBarrier:
    database: str
    fenced_attempt: int | None = None
    candidate: str | None = None


@dataclass(frozen=True)
class ConnectTestingWebsite:
    container: str
    endpoints: tuple[TestEndpoint, ...]


@dataclass(frozen=True)
class SavePreviewSource:
    facts: BackupFacts
    volumes: tuple[str, ...]


@dataclass(frozen=True)
class RestoreDataSet:
    snapshot: Snapshot
    product: str
    lane: str
    data_set: str
    generation: str
    scrub_odoo_files: bool = False


@dataclass(frozen=True)
class GiveUp:
    why: str


@dataclass(frozen=True)
class BackupDeferred(GiveUp):
    refusal: BackupRefusal


@dataclass(frozen=True)
class CreateDatabase:
    product: str
    lane: str
    data_set: str
    network: str
    volume: str
    image: str
    address: str | None = None
    limit: Limit | None = None


@dataclass(frozen=True)
class StartDatabase:
    container: str


@dataclass(frozen=True)
class AwaitDatabase:
    container: str


@dataclass(frozen=True)
class PrepareBuild:
    target: LaneBuild


@dataclass(frozen=True)
class ReadOdooUpdate:
    target: LaneBuild
    database: str
    modules: tuple[str, ...] | None = field(default=None, compare=False)
    rollback: Literal["live", "copy"] | None = None


@dataclass(frozen=True)
class StartInstance:
    target: LaneBuild
    container: str
    use: DataSetUse | None = None
    generation: str | None = None


# The instance answers at `health_path`, and then the `command` of its kind, run in it, succeeds.
@dataclass(frozen=True)
class Check:
    container: str
    health_path: str = "/"
    command: tuple[str, ...] = ()
    # Asked of the candidate of a release that updates alone: it also fails if Docker has started it again since.
    first_process: bool = field(default=False, compare=False)
    # Asked of a candidate alone, so an instance made before sites were told their lane can still reopen.
    lane: str | None = field(default=None, compare=False)
    heartbeat: bool = False
    port: int = DEFAULT_HTTP_PORT
    events: bool = False
    website_url: str | None = None
    match_origin: bool = False
    source_attachment: bool = False
    earlier: tuple[str, Literal["before maintenance", "reopening"]] | None = None
    earlier_problem: str | None = field(default=None, compare=False)
    # The log of a container Launchplane did not start may show keys it cannot hide, so a failure never quotes it.
    quotes_log: bool = field(default=True, compare=False)


# The update of the product's kind, run once to its end by the build in `container`, on a copy of the lane's data and
# before any instance is started there.
@dataclass(frozen=True)
class Update:
    target: LaneBuild
    container: str
    # A website with no database has none, and runs only the check of a private destination.
    use: DataSetUse | None
    command: tuple[str, ...]
    generation: str | None = None
    setting_secrets: dict[str, str] = field(default_factory=dict[str, str])
    testing_endpoints: tuple[TestEndpoint, ...] = ()
    secret_scan: bool = False
    private_destination: str | None = None
    keep_fields: bool = False
    # A website's own command on a copy of live data. Nothing it prints is shown but the names of columns.
    website_copy: Literal["clean", "check"] | None = None

    @property
    def data_set(self) -> str | None:
        return self.use.data_set if self.use else None

    @property
    def on_data(self) -> DataSetUse:
        if self.use is None:
            reason = f"{self.container} needs a data set to run on."
            raise ValueError(reason)
        return self.use


@dataclass(frozen=True)
class Initialize:
    target: LaneBuild
    found: DataSet
    command: tuple[str, ...]
    unopened: bool = False


# The gate makes it only from the routes file as it was `read`. With nothing `to` send visitors to, the route is removed.
@dataclass(frozen=True)
class EditRoute:
    web_address: str
    to: str | None
    read: str
    was: str | None = None
    # Once taken: the gate found the routes file already as asked, so this sending changed nothing.
    already: bool = field(default=False, compare=False)
    port: int = DEFAULT_HTTP_PORT
    events: bool = False
    private: bool = False
    bridge: tuple[str, ...] = ()
    public_host: str | Literal[False] | None = False


# The rename of a release, asked of the gate for the candidate of one attempt. `Switched` is what it is once taken:
# whether the gate then said the generation is committed to that candidate.
@dataclass(frozen=True)
class Switch:
    web_address: str
    container: str
    generation: str
    attempt: int
    port: int = DEFAULT_HTTP_PORT
    write_database: str | None = None
    events: bool = False
    after_merge: bool = False
    empty_data: bool = False
    private: bool = False
    bridge: tuple[str, ...] = ()
    public_host: str | None = None
    expected_route: str = ""


@dataclass(frozen=True)
class Switched:
    container: str
    won: bool


# An instance taken through the gate and then removed: either the gate says its rename won, and it is kept, or it can
# never be switched to from there on. `generation` is the release that made it, where one did.
@dataclass(frozen=True)
class Discard:
    web_address: str
    container: str
    generation: str | None
    attempt: int


@dataclass(frozen=True)
class Discarded:
    container: str
    kept: bool


@dataclass(frozen=True)
class Abandon:
    web_address: str
    generation: str


@dataclass(frozen=True)
class StartBackgroundService:
    target: LaneBuild
    instance: str
    use: DataSetUse | None
    command: tuple[str, ...]
    generation: str | None = None
    # Whether the site stays open with its jobs off when this fails.
    production_jobs: bool = False


@dataclass(frozen=True)
class AwaitBackgroundService:
    container: str


@dataclass(frozen=True)
class Retire:
    container: str
    # It could also start as it is, so a refusal to remove it stops nothing.
    may_stay: bool = False


@dataclass(frozen=True)
class DeleteDataSet:
    found: DataSet
    automatic: bool = False


@dataclass(frozen=True)
class RemoveLogins:
    database: str
    release_copy_of: str | None = None


@dataclass(frozen=True)
class StopPart:
    container: str


@dataclass(frozen=True)
class SetAside:
    data_set: str
    generation: str | None


@dataclass(frozen=True)
class StopDatabase:
    container: str


@dataclass(frozen=True)
class StartStopped:
    container: str


@dataclass(frozen=True)
class ReadLog:
    container: str


@dataclass(frozen=True)
class LogRead:
    container: str
    tail: str
    unreadable: str | None = None


type Verb = Literal["make", "start", "stop", "remove"]


# A change of the route as it is sent: the web address and where it sends visitors, or nowhere for a removal.
class Sent(BaseModel):
    web_address: str
    to: str | None
    was: str | None = Field(default=None, exclude_if=lambda target: target is None)


# One command sent to Docker for one named container, or one `login` made or removed on the database server that
# container is. Among what a call has done, it is one that was answered as done.
class Command(BaseModel, frozen=True):
    verb: Verb
    container: str
    login: str | None = Field(default=None, exclude_if=lambda login: login is None)

    # The words of its line. They hold the names alone: no statement, password or environment.
    @property
    def line(self) -> str:
        if self.login is None:
            return f"{self.verb} {self.container}"
        return f"{self.verb} the login {self.login} {'on' if self.verb == 'make' else 'from'} {self.container}"


# What a part answered when it would not do as asked, with the real error.
@dataclass(frozen=True)
class Refused:
    container: str
    report: str


class StartRefused(Refused):
    pass


class CheckRefused(Refused):
    pass


class BackgroundServiceRefused(Refused):
    pass


class CopyRefused(Refused):
    pass


class UpdateRefused(Refused):
    pass


# A network or a database server for the copy of an update, refused while its site is closed.
class PartRefused(Refused):
    pass


class StorageRefused(UpdateRefused):
    pass


class RemovalRefused(Refused):
    pass


# Docker would not delete an old copy of a lane whose release has switched, or gave no answer.
class DeletionRefused(Refused):
    pass


# A read a removal of logins stands on failed, so none was sent. A removal the server refuses is an error, never this.
class LoginsUnread(Refused):
    pass


@dataclass(frozen=True)
class Done[Answer]:
    answer: Answer


@dataclass(frozen=True)
class Stop:
    reason: str


# Neither a failure nor an answer: what was read contradicts the gate, or cannot say what must be known before a part is
# touched. Nothing is done, and the move is planned again from a later reading.
class Wait(Stop):
    pass


@dataclass(frozen=True)
class ReadPageAgain(Wait):
    once: bool = False

    def remembered(self) -> tuple[ReadPageAgain, ...]:
        return (self,) if self.once else ()


class ReadLoginsAgain(Wait):
    pass


class OperatorWait(Wait):
    pass


# A cancel won at the gate and a part of its release could not be removed: the lane cannot be put back.
# A live attempt can retry the observation without losing an acknowledged update.
class Reread(Wait):
    pass


@dataclass(frozen=True)
class CannotPutBack:
    reason: str


# A cancel that came after the point where the lane can be put back. The call goes on as asked.
@dataclass(frozen=True)
class TooLate:
    reason: str


# A cancel was asked of the call. `refused` is whether the host has shown it was too late.
@dataclass(frozen=True)
class Cancel:
    refused: bool = False


type Action = (
    StartProxy
    | AwaitRoute
    | EditRoute
    | Switch
    | Discard
    | Abandon
    | CreateDataSetNetwork
    | CreateDataSetVolume
    | CloneDataSet
    | OverlayStep
    | VerifyReleaseBackup
    | VerifyRollback
    | OpenControlDatabase
    | OpenControlDoor
    | DisarmControlBarrier
    | ConnectTestingWebsite
    | SavePreviewSource
    | RestoreDataSet
    | GiveUp
    | CreateDatabase
    | StartDatabase
    | AwaitDatabase
    | DeleteDataSet
    | PrepareBuild
    | ReadOdooUpdate
    | StartInstance
    | StartBackgroundService
    | Retire
    | RemoveLogins
    | Check
    | Update
    | Initialize
    | AwaitBackgroundService
    | StopPart
    | StopDatabase
    | SetAside
    | StartStopped
    | ReadLog
)
type Event = Action | Refused | LogRead | Switched | Discarded | Command | ReadPageAgain | ReadLoginsAgain


def completed_updates(events: tuple[Event, ...]) -> tuple[Update, ...]:
    return tuple(event for event in events if isinstance(event, Update))
