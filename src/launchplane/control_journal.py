from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

from pydantic import BaseModel, Field, field_serializer

from launchplane.act import Lanes, NeedsOperator, Scope, Stopped, Waiting
from launchplane.control_move import ControlBackup, ControlBackupState, ControlRelease, ControlResult, move_control_release
from launchplane.control_release import write_control_record
from launchplane.instance import InstanceState, LaneBuild, RunningInstance, Verdict, is_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.product import Product
from launchplane.record import Event, Interrupted, Reply
from launchplane.steps import Command, MoveResult, Outcome, Sent
from launchplane.telling import Answered, Said, Witness
from launchplane.worker import SECONDS_BEFORE_TAKING_UP_AGAIN, with_move_history


class HostEvent(Event):
    id: int


class ControlRecord(BaseModel, extra="forbid", frozen=True):
    generation: str
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    publishing_run: int = Field(gt=0)
    publishing_attempt: int = Field(gt=0)
    target: LaneBuild
    original: RunningInstance
    original_product: Product
    registration: int
    attempt: int = 0
    backup: ControlBackupState = Field(default_factory=ControlBackupState)
    events: list[HostEvent] = Field(default_factory=list[HostEvent])
    result: ControlResult | None = None
    completed_at: datetime | None = None
    verdict: Verdict | None = None
    request_id: int | None = None

    @field_serializer("original")
    def include_original_settings(self, original: RunningInstance) -> Mapping[str, object]:
        return original.model_dump(mode="json") | {
            "settings_revision": original.settings_revision,
            "size_mark": original.size_mark,
            "events": original.events,
        }

    @field_serializer("target")
    def include_target_settings(self, target: LaneBuild) -> Mapping[str, object]:
        return target.model_dump(mode="json", exclude={"run"}) | {
            "settings_revision": target.settings_revision,
            "public_host": target.public_host,
        }


class ControlJournal:
    def __init__(self, path: Path, clean: Callable[[str], str] = lambda value: value) -> None:
        self.path = path
        self.clean = clean
        self.record: ControlRecord = ControlRecord.model_validate_json(path.read_bytes())
        if not is_generation(self.record.generation):
            reason = "The pending control release does not name a gate generation."
            raise NeedsOperator(reason)

    def update(self, **changes: object) -> None:
        self.hold()
        updated = self.record.model_copy(update=changes)
        write_control_record(self.path, updated.model_dump_json())
        self.record = updated

    def hold(self) -> None:
        current = ControlRecord.model_validate_json(self.path.read_bytes())
        if (current.generation, current.attempt) != (self.record.generation, self.record.attempt):
            reason = "Another host attempt took this control release."
            raise Interrupted(reason)

    def witness(self) -> Witness:
        group = self.record.generation
        witness = Witness(
            tell=self.note,
            hold=self.hold,
            generation=group,
            attempt=self.record.attempt,
            write=self.sending,
            wait_for_read=lambda: sleep(SECONDS_BEFORE_TAKING_UP_AGAIN),
        )
        return with_move_history(witness, self.record.events)

    def note(self, did: str, error: str | None) -> None:
        self.append(did, error)

    def append(self, did: str, error: str | None, sent: Sent | Command | None = None) -> int:
        number = len(self.record.events)
        event = HostEvent(
            id=number,
            at=datetime.now(UTC),
            attempt=self.record.attempt,
            did=self.clean(did),
            error=self.clean(error) if error is not None else None,
            action=sent if isinstance(sent, Sent) else None,
            command=sent if isinstance(sent, Command) else None,
        )
        self.update(events=[*self.record.events, event])
        return number

    def sending(self, did: str, sent: Sent | Command) -> Answered:
        number = self.append(did, None, sent)

        def answered(said: Said | None, error: str | None) -> None:
            reply = Reply() if said is None else Reply(made=said is Said.CHANGED, already=said is Said.ALREADY, at=datetime.now(UTC))
            events = list(self.record.events)
            events[number] = events[number].model_copy(
                update={"outcome": reply, "error": self.clean(error) if error is not None else None}
            )
            self.update(events=events)

        return answered

    def save_backup(self, backup: ControlBackupState) -> None:
        self.update(backup=backup)


def finish_control_request(
    lanes: Lanes,
    journal: ControlJournal,
    release_permission: Callable[[], str | None],
    publish: Callable[[ControlRecord], int],
    *,
    superseded: Stopped | None = None,
) -> int:
    record = journal.record
    if record.request_id is not None:
        return record.request_id
    if record.result is None:
        journal.update(attempt=record.attempt + 1)
        witness = journal.witness()
        release = ControlRelease(record.target, record.original, record.original_product, record.registration, release_permission)
        if superseded is not None:
            result = failed_before_closing(lanes, journal, superseded)
        else:
            try:
                result = move_control_release(lanes, release, witness, ControlBackup(record.backup, journal.save_backup))
            except Waiting:
                raise
            except Stopped as error:
                result = failed_before_closing(lanes, journal, error)
        move = result.move
        safe = move.model_copy(
            update={
                "did": [journal.clean(line) for line in move.did],
                "not_answered": [journal.clean(line) for line in move.not_answered],
                "error": journal.clean(move.error) if move.error is not None else None,
            }
        )
        journal.update(result=replace(result, move=safe), completed_at=datetime.now(UTC))
    if journal.record.verdict is None:
        journal.update(verdict=confirm_control_result(lanes, journal))
    request_id = publish(journal.record)
    journal.update(request_id=request_id)
    return request_id


def failed_before_closing(lanes: Lanes, journal: ControlJournal, error: Stopped) -> ControlResult:
    record = journal.record
    address = web_address_of(record.target.product, record.target.lane)
    verdict = lanes.gate(journal.witness()).verdict(address, record.generation)
    lane = lanes.read(Scope(lane=(record.target.product, record.target.lane))).lane(record.target.product, record.target.lane)
    route, serving = lane.route, lane.active
    if (
        verdict.verdict is not Verdict.NONE
        or not is_loaded_as_written(route)
        or route.in_maintenance
        or serving is None
        or serving.state is not InstanceState.RUNNING
        or serving.other_image
    ):
        raise error
    move = MoveResult(
        product=record.target.product,
        lane=record.target.lane,
        build=record.target.build,
        web_address=address,
        outcome=Outcome.CHECK_FAILED,
        container_receiving_visitors=serving.container,
        data_set=serving.data_set,
        error=str(error),
    )
    return ControlResult(move, None)


def confirm_control_result(lanes: Lanes, journal: ControlJournal) -> Verdict:
    result = journal.record.result
    if result is None:
        reason = "The control release has no outcome to record."
        raise NeedsOperator(reason)
    move = result.move
    found = lanes.read(Scope(lane=(move.product, move.lane))).lane(move.product, move.lane)
    route, serving = found.route, found.active
    if (
        not is_loaded_as_written(route)
        or route.in_maintenance
        or serving is None
        or serving.state is not InstanceState.RUNNING
        or serving.other_image
        or (serving.container, serving.data_set) != (move.container_receiving_visitors, move.data_set)
    ):
        reason = "Read the control route and its current data before finishing the release record."
        raise NeedsOperator(reason)
    verdict = lanes.gate(journal.witness()).verdict(move.web_address, journal.record.generation)
    if move.outcome is Outcome.SWITCHED and (
        verdict.verdict is not Verdict.COMMITTED or verdict.candidate != serving.container or serving.build != move.build
    ):
        reason = "The control gate did not confirm the recorded release."
        raise NeedsOperator(reason)
    if move.outcome is Outcome.PUBLIC_CHECK_FAILED and (
        verdict.verdict is not Verdict.COMMITTED
        or serving.container != journal.record.original.container
        or serving.build != journal.record.original.build
    ):
        reason = "The control gate and route did not confirm the return to the earlier build."
        raise NeedsOperator(reason)
    return verdict.verdict
