from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from launchplane import steps
from launchplane.instance import LaneRoute
from launchplane.steps import Action, Command, Event, Sent, Verb

type Tell = Callable[[str, str | None], None]
CAPACITY_CHECK: Final = "check deployment capacity for "
UPDATE_DATA_LINE: Final = "update the data of "
REFRESH_CHECK_FAILED: Final = "testing copy failed its update or check for "
REFRESH_CHECK_PASSED: Final = "testing copy passed its update and check for "
BOT_RESTART_REFUSED: Final = "check the restarted bot "
PREVIOUS_RESTART_FAILED: Final = "The previous version couldn't restart. You can try it again."
PREVIOUS_RESTART_EXHAUSTED: Final = "The previous version couldn't restart after a retry."


OUTSIDE_READY: Final = "wait for the outside writer to stop: the release backup is checked"
OUTSIDE_PLACED: Final = "Placed the outside writer's files and matched them with its snapshot"
MOVED_BACKUP: Final = "wait for the PBS backup of the moved bot state, task "


# What the gate answered a change of the route, or Docker a command. Only `changed` is a change the sender made.
class Said(StrEnum):
    CHANGED = "changed"
    ALREADY = "already as asked"
    REFUSED = "refused"


# Told once a change was sent: what the gate or Docker answered, None for no answer, and the real error.
type Answered = Callable[[Said | None, str | None], None]


# Who a call works for. `hold` is asked before each action on the host and raises to stop the call without acting.
# `cancel_asked` is asked between actions, and `refuse_cancel` is told why when the lane can no longer be put back.
# `write` writes the line of a change of the route or of a command for a part before it is sent, and what it gives is
# told the answer. `look` is shown the route of each reading and the containers read as made under `generation`, and
# nothing is decided from what it does. `credit` is given each command Docker answered as done. `purpose` ends the line
# of a command sent to put a lane back. `unmade` is whether a command of the step was not answered as done.
@dataclass
class Witness:
    tell: Tell = lambda _did, _error: None
    hold: Callable[[], None] = lambda: None
    cancel_asked: Callable[[], bool] = lambda: False
    refuse_cancel: Callable[[str], None] = lambda _why: None
    generation: str = ""
    attempt: int = 0
    look: Callable[[LaneRoute, Collection[str]], None] = lambda _route, _made: None
    write: Callable[[str, Sent | Command], Answered] = lambda _did, _sent: lambda _made, _error: None
    credit: Callable[[Command], None] = lambda _command: None
    purpose: str = ""
    unmade: bool = False
    wait_for_read: Callable[[], None] | None = None
    capacity_checks: frozenset[str] = frozenset()
    previous_commands: tuple[tuple[Command, bool], ...] = ()
    failed_bot_restarts: frozenset[str] = frozenset[str]()
    outside_ready: bool = False
    outside_placed: bool = False
    moved_backup_task: str | None = None
    observe_pause: Callable[[bool, datetime], None] = lambda _paused, _at: None
    earlier_checks: dict[str, str | None] = field(default_factory=dict[str, str | None])
    earlier_problems: dict[str, str | None] = field(default_factory=dict[str, str | None])

    def commanded(self, verb: Verb) -> tuple[str, ...]:
        return tuple(command.container for command, _ in self.previous_commands if command.verb == verb)

    def __repr__(self) -> str:
        return f"the witness of attempt {self.attempt} of {self.generation or 'no request'}"

    # One command for one named container, or one login of a database server. A line that cannot be written raises
    # here, so nothing is sent.
    def sending(self, verb: Verb, container: str, login: str | None = None) -> Answered:
        command = Command(verb=verb, container=container, login=login)
        answered = self.write(f"{command.line}{self.purpose}", command)

        def heard(said: Said | None, error: str | None) -> None:
            answered(said, error)
            if said is Said.CHANGED:
                self.credit(command)
            elif said is not Said.ALREADY:
                self.unmade = True

        return heard

    # A step for a part is told only where no command of it was refused or left unanswered: that line has said so.
    def tell_of_step(self, did: str, error: str | None) -> None:
        if not self.unmade:
            self.tell(did, error)


NOBODY: Final = Witness()

# Ends the line of a change that puts a lane back. What a cancel put back is told from these lines.
TO_PUT_BACK: Final = ", to put the lane back"
CHECK_SAVED_FIELDS: Final = "check that the update keeps the saved fields"
EARLIER_CHECK: Final = "read the earlier version before maintenance "
EARLIER_PROBLEM: Final = "check the earlier version for an already reported problem "


NAMED: Final[dict[type, Callable[[Any], str]]] = {
    steps.StartProxy: lambda _step: "start the proxy",
    steps.AwaitRoute: lambda step: f"wait for the proxy to load the route of {step.web_address}",
    steps.EditRoute: lambda step: f"send {step.web_address} to {step.to}" if step.to else f"remove the route of {step.web_address}",
    steps.Switch: lambda step: f"switch {step.web_address} to {step.container}",
    steps.Discard: lambda step: f"retire {step.container}",
    steps.Abandon: lambda step: f"mark the release of {step.web_address} as cancelled",
    steps.CreateDataSetNetwork: lambda step: f"make the network of the data set {step.data_set}",
    steps.CreateDataSetVolume: lambda step: f"make the {step.volume} of the data set {step.data_set}",
    steps.CreateDatabase: lambda step: f"make the database server of the data set {step.data_set}",
    steps.CloneDataSet: lambda step: f"copy the data set {step.source} to {step.destination}",
    steps.OverlayStep: lambda step: f"{step.operation} the overlay for {step.destination}",
    steps.VerifyReleaseBackup: lambda step: f"check the release PBS backup of {step.facts.data_set}",
    steps.VerifyRollback: lambda step: f"check for writes on {step.database} since the switch",
    steps.OpenControlDatabase: lambda step: f"reopen {step.database} after checking the switched route",
    steps.DisarmControlBarrier: lambda step: f"lift the unfinished write barrier from {step.database} before switching",
    steps.ConnectTestingWebsite: lambda step: f"connect the approved testing services to {step.container}",
    steps.SavePreviewSource: lambda step: f"save the checked testing data set for previews {step.facts.data_set}",
    steps.RestoreDataSet: lambda step: f"restore the backup onto the data set {step.data_set}",
    steps.GiveUp: lambda step: f"give the copy up: {step.why}",
    steps.StartDatabase: lambda step: f"start the database {step.container}",
    steps.AwaitDatabase: lambda step: f"wait for the database {step.container} to accept connections",
    steps.DeleteDataSet: lambda step: f"delete the data set {step.found.data_set}",
    steps.PrepareBuild: lambda step: f"check for build {step.target.build} and fetch it if missing",
    steps.ReadOdooUpdate: lambda _step: "check installed addons in the requested build",
    steps.StartInstance: lambda step: f"start the instance {step.container} of {step.target.build}",
    steps.StartBackgroundService: lambda step: f"start the background service of {step.instance}",
    steps.Retire: lambda step: f"retire {step.container}",
    steps.RemoveLogins: lambda step: f"remove the logins no container holds from {step.database}",
    steps.Check: lambda step: (
        f"read the serving attachment in {step.container}"
        if step.source_attachment
        else f"check {step.container} at {step.health_path}"
    ),
    steps.Initialize: lambda step: (
        f"resolve the first start of {step.found.data_set}"
        if step.found.databases
        else f"set aside the data set {step.found.data_set}"
    ),
    steps.Update: lambda step: f"{UPDATE_DATA_LINE}{step.use.data_set} in {step.container}",
    steps.AwaitBackgroundService: lambda step: f"watch the background service {step.container} stay up",
    steps.StopPart: lambda step: f"stop {step.container}",
    steps.SetAside: lambda step: f"set aside the retired production data set {step.data_set}",
    steps.StopDatabase: lambda step: f"stop the database {step.container}",
    steps.StartStopped: lambda step: f"start {step.container}",
    steps.ReadLog: lambda step: f"read the log of {step.container}",
}


# The steps for a part or for logins. Each command and each login has its own line, so the step is told only where no
# line says why.
OF_A_PART: Final = (
    steps.StartInstance,
    steps.StartBackgroundService,
    steps.Retire,
    steps.Discard,
    steps.StopPart,
    steps.StartStopped,
    steps.RemoveLogins,
)

# How the line of a step that only looks or waits begins. Every other line told with no refusal is a change.
LOOKS: Final = ("wait for ", "check ", "watch ", "read the log ", "read the serving attachment ", "mark the release ", EARLIER_CHECK)


def observed_for_deletion(data_set: str) -> str:
    return f"found the data set {data_set} for retirement"


def named(action: Action) -> str:
    return NAMED[type(action)](action)


def told(action: Action, event: Event) -> tuple[str, str | None]:
    match event:
        case steps.GiveUp(why=why) if isinstance(action, steps.VerifyReleaseBackup | steps.Switch):
            return named(action), why
        case steps.StorageRefused(report=report):
            return CHECK_SAVED_FIELDS, report
        case steps.Refused(report=report):
            return named(action), report
        case steps.LogRead(unreadable=unreadable):
            return named(action), unreadable
        case steps.Discarded(kept=True):
            return named(action), "The gate answered that the routes file was renamed to it, so it was kept."
        case steps.Switched(won=False):
            return named(action), "The gate did not rename the routes file to it."
        case _:
            return named(action), None
