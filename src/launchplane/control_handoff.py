from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

from pydantic import BaseModel, Field, field_serializer

from launchplane.act import Lanes, NeedsOperator, Scope
from launchplane.control_move import ControlBackup, ControlBackupState, ControlRelease, ControlResult, move_control_release
from launchplane.control_release import DIGEST, PRODUCT, save_control_file
from launchplane.instance import InstanceState, LaneBuild, RunningInstance, Verdict, is_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.product import Product
from launchplane.record import Event, Reply
from launchplane.steps import Command, Sent
from launchplane.telling import CAPACITY_CHECK, EARLIER_CHECK, EARLIER_PROBLEM, Answered, Said, Witness
from launchplane.worker import SECONDS_BEFORE_TAKING_UP_AGAIN, with_move_history


class RecoveryEvent(Event):
    id: int


class ControlHandoff(BaseModel, extra="forbid", frozen=True):
    generation: str
    working_image: str
    build: str
    original: RunningInstance
    original_product: Product
    description: Product
    registration: int
    hostname: str
    attempt: int = 0
    backup: ControlBackupState = Field(default_factory=ControlBackupState)
    evidence: list[RecoveryEvent] = Field(default_factory=list[RecoveryEvent])
    result: ControlResult | None = None
    verdict: Verdict | None = None

    @field_serializer("original")
    def preserve_instance_settings(self, original: RunningInstance) -> Mapping[str, object]:
        return original.model_dump(mode="json") | {
            "settings_revision": original.settings_revision,
            "size_mark": original.size_mark,
            "events": original.events,
        }

    def release(self) -> ControlRelease:
        target = LaneBuild(
            product=PRODUCT,
            lane="production",
            build=self.build,
            public_host=self.hostname,
            settings_revision=self.description.settings_revision,
            published=True,
        )
        return ControlRelease(target, self.original, self.original_product, self.registration)


class PendingControlMove:
    def __init__(self, file: Path, clean: Callable[[str], str]) -> None:
        self.file = file
        self.clean = clean
        self.handoff = ControlHandoff.model_validate_json(file.read_bytes())
        if not is_generation(self.handoff.generation) or not DIGEST.fullmatch(self.handoff.working_image):
            reason = "The unfinished control release does not identify its original request and working image."
            raise NeedsOperator(reason)

    def save(self, handoff: ControlHandoff) -> None:
        save_control_file(self.file, handoff.model_dump_json())
        self.handoff = handoff

    def note(self, did: str, error: str | None) -> None:
        if did.startswith((EARLIER_CHECK, EARLIER_PROBLEM, CAPACITY_CHECK)):
            self.remember(did, error)

    def remember(self, did: str, error: str | None, command: Command | None = None) -> int:
        handoff = self.handoff
        index = len(handoff.evidence)
        event = RecoveryEvent(
            id=index,
            at=datetime.now(UTC),
            attempt=handoff.attempt,
            did=self.clean(did),
            error=self.clean(error) if error else None,
            command=command,
        )
        self.save(handoff.model_copy(update={"evidence": [*handoff.evidence, event]}))
        return index

    def writing(self, did: str, sent: Sent | Command) -> Answered:
        if not isinstance(sent, Command) or sent.verb not in ("start", "stop"):
            return lambda _said, _error: None
        index = self.remember(did, None, sent)

        def answer(said: Said | None, error: str | None) -> None:
            events = list(self.handoff.evidence)
            reply = Reply(made=said is Said.CHANGED, already=said is Said.ALREADY, at=datetime.now(UTC)) if said else None
            events[index] = events[index].model_copy(update={"outcome": reply, "error": self.clean(error) if error else None})
            self.save(self.handoff.model_copy(update={"evidence": events}))

        return answer

    def start_attempt(self) -> Witness:
        self.save(self.handoff.model_copy(update={"attempt": self.handoff.attempt + 1}))
        handoff = self.handoff
        witness = Witness(
            tell=self.note,
            write=self.writing,
            generation=handoff.generation,
            attempt=handoff.attempt,
            wait_for_read=lambda: sleep(SECONDS_BEFORE_TAKING_UP_AGAIN),
        )
        return with_move_history(witness, handoff.evidence)

    def save_backup(self, backup: ControlBackupState) -> None:
        self.save(self.handoff.model_copy(update={"backup": backup}))

    def move(self, lanes: Lanes, permission: Callable[[str], str | None]) -> tuple[ControlResult, Verdict]:
        if self.handoff.result is not None and self.handoff.verdict is not None:
            self.confirm_result(lanes, self.handoff.result, self.handoff.verdict)
            return self.handoff.result, self.handoff.verdict
        witness = self.start_attempt()
        backup = ControlBackup(self.handoff.backup, self.save_backup)
        result = move_control_release(lanes, self.handoff.release(), witness, backup, permission=permission)
        move = result.move
        safe = move.model_copy(
            update={
                "did": [self.clean(line) for line in move.did],
                "not_answered": [self.clean(line) for line in move.not_answered],
                "error": self.clean(move.error) if move.error else None,
            },
        )
        result = ControlResult(safe, result.archive)
        address = web_address_of(PRODUCT, "production")
        verdict = lanes.gate(witness).verdict(address, witness.generation).verdict
        self.save(self.handoff.model_copy(update={"result": result, "verdict": verdict}))
        return result, verdict

    def confirm_result(self, lanes: Lanes, result: ControlResult, verdict: Verdict) -> None:
        handoff = self.handoff
        witness = Witness(generation=handoff.generation, attempt=handoff.attempt)
        lane = lanes.read(Scope(lane=(PRODUCT, "production"), storage=False)).lane(PRODUCT, "production")
        active = lane.active
        if (
            not is_loaded_as_written(lane.route)
            or lane.route.in_maintenance
            or active is None
            or active.state is not InstanceState.RUNNING
            or active.other_image
            or (active.container, active.data_set) != (result.move.container_receiving_visitors, result.move.data_set)
            or lanes.gate(witness).verdict(lane.web_address, handoff.generation).verdict is not verdict
        ):
            reason = "The control route and gate did not confirm the release result. Check the serving instance before recording it."
            raise NeedsOperator(reason)
