import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

from pydantic import BaseModel, Field, field_serializer

from launchplane.act import Lanes, NeedsOperator, Scope, Waiting
from launchplane.control_move import ControlBackup, ControlBackupState, ControlRelease, ControlResult, move_control_release
from launchplane.control_release import DIGEST, PRODUCT, save_control_file
from launchplane.docker_answers import LoginRemovalRefused
from launchplane.instance import InstanceState, LaneBuild, RunningInstance, Verdict, is_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.product import Product
from launchplane.record import Event, Reply
from launchplane.steps import Command, MoveResult, Sent
from launchplane.telling import CAPACITY_CHECK, EARLIER_CHECK, EARLIER_PROBLEM, Answered, Said, Witness
from launchplane.worker import NOT_A_SUCCESS, SECONDS_BEFORE_TAKING_UP_AGAIN, with_move_history


class RecoveryEvent(Event):
    id: int


@dataclass(frozen=True)
class FinishedControlMove:
    move: MoveResult
    verdict: Verdict | None = None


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
    finished: FinishedControlMove | None = None

    @field_serializer("original_product", "description")
    def preserve_release_description(self, product: Product) -> Mapping[str, object]:
        description = product.model_dump(mode="json", exclude_unset=True)
        if product.testing_settings:
            description["testing_settings"] = product.testing_settings
        if product.odoo is not None and "earlier_update" in product.odoo.model_fields_set:
            description["odoo"]["update"] = product.odoo.earlier_update
        return description

    @field_serializer("original")
    def preserve_instance_settings(self, original: RunningInstance) -> Mapping[str, object]:
        return original.model_dump(mode="json") | {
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

    # The service's log gives each step its time. A log that can't be written never stops a release.
    def log(self, did: str, error: str | None = None) -> None:
        said = f"{did}: {error}" if error else did
        with suppress(OSError, ValueError):
            sys.stdout.write(f"{self.clean(said).partition('\n')[0]}\n")
            sys.stdout.flush()

    def note(self, did: str, error: str | None) -> None:
        self.log(did, error)
        if did.startswith((EARLIER_CHECK, EARLIER_PROBLEM, CAPACITY_CHECK)):
            self.remember(did, error)

    def remember(self, did: str, error: str | None, command: Command | None = None) -> int:
        handoff = self.handoff
        sentence = self.clean(did)
        history = handoff.evidence
        if command is None:
            history = [event for event in history if event.command is not None or event.did != sentence]
        index = len(history)
        event = RecoveryEvent(
            id=index,
            at=datetime.now(UTC),
            attempt=handoff.attempt,
            did=sentence,
            error=self.clean(error) if error else None,
            command=command,
        )
        self.save(handoff.model_copy(update={"evidence": [*history, event]}))
        return index

    def writing(self, did: str, sent: Sent | Command) -> Answered:
        self.log(did)
        if not isinstance(sent, Command) or sent.verb not in ("start", "stop"):
            return lambda _said, _error: None
        index = self.remember(did, None, sent)

        def answer(said: Said | None, error: str | None) -> None:
            events = list(self.handoff.evidence)
            reply = Reply(made=said is Said.CHANGED, already=said is Said.ALREADY, at=datetime.now(UTC)) if said else None
            events[index] = events[index].model_copy(update={"outcome": reply, "error": self.clean(error) if error else None})
            self.save(self.handoff.model_copy(update={"evidence": events}))

        return answer

    def start_attempt(self, by: Witness) -> Witness:
        self.save(self.handoff.model_copy(update={"attempt": self.handoff.attempt + 1}))
        return self.witness(by)

    def witness(self, by: Witness) -> Witness:
        handoff = self.handoff
        witness = replace(
            by,
            tell=self.note,
            write=self.writing,
            generation=handoff.generation,
            attempt=handoff.attempt,
            wait_for_read=lambda: sleep(SECONDS_BEFORE_TAKING_UP_AGAIN),
        )
        return with_move_history(witness, handoff.evidence)

    def save_backup(self, backup: ControlBackupState) -> None:
        self.save(self.handoff.model_copy(update={"backup": backup}))

    def move(self, lanes: Lanes, by: Witness, *, permission: Callable[[str], str | None]) -> tuple[ControlResult, Verdict]:
        finished = self.handoff.finished
        if finished is None:
            witness = self.start_attempt(by)
            backup = ControlBackup(self.handoff.backup, self.save_backup)
            result = move_control_release(lanes, self.handoff.release(), witness, backup, permission=permission)
            finished = FinishedControlMove(self.clean_result(result.move))
            self.save(self.handoff.model_copy(update={"finished": finished}))
        verdict = finished.verdict
        if verdict is None:
            finished, verdict = self.finish_move(lanes, self.witness(by), finished.move)
            self.save(self.handoff.model_copy(update={"finished": finished}))
        self.confirm_result(lanes, finished)
        return ControlResult(finished.move, self.handoff.backup.archive), verdict

    def clean_result(self, move: MoveResult) -> MoveResult:
        return move.model_copy(
            update={
                "did": [self.clean(line) for line in move.did],
                "not_answered": [self.clean(line) for line in move.not_answered],
                "logins_not_read": [self.clean(line) for line in move.logins_not_read],
                "error": self.clean(move.error) if move.error else None,
            },
        )

    def finish_move(self, lanes: Lanes, witness: Witness, move: MoveResult) -> tuple[FinishedControlMove, Verdict]:
        address = web_address_of(PRODUCT, "production")
        verdict = lanes.gate(witness).verdict(address, witness.generation).verdict
        if verdict is not Verdict.NONE:
            return FinishedControlMove(move, verdict), verdict
        lane = (PRODUCT, "production", witness.generation, witness.attempt)
        if lanes.fence(*lane, witness).verdict is not Verdict.NONE:
            reason = "The gate changed after the control move. Read the committed route before finishing the request."
            raise Waiting(reason)
        if move.outcome in NOT_A_SUCCESS:
            try:
                missing = "; ".join(lanes.clean_up(*lane, witness, logins=True))
            except LoginRemovalRefused as error:
                missing = str(error)
            if missing:
                move = move.model_copy(
                    update={"error": self.clean(f"{move.error or ''} Clean-up did not finish: {missing}".strip())}
                )
        return FinishedControlMove(move, Verdict.NONE), Verdict.NONE

    def confirm_result(self, lanes: Lanes, finished: FinishedControlMove) -> None:
        handoff = self.handoff
        witness = Witness(generation=handoff.generation, attempt=handoff.attempt)
        lane = lanes.read(Scope(lane=(PRODUCT, "production"), storage=False)).lane(PRODUCT, "production")
        active = lane.active
        if not lane.route.proxy_runs:
            lanes.gate(witness)
        if not is_loaded_as_written(lane.route):
            reason = "Waiting for the control proxy to load its serving route before recording the release."
            raise Waiting(reason)
        if lane.route.sends_visitors_to != finished.move.container_receiving_visitors:
            reason = "The control route no longer names the instance that completed the release."
            raise NeedsOperator(reason)
        if active is None or active.state is not InstanceState.RUNNING:
            reason = "Waiting for the control instance to return before recording the release."
            raise Waiting(reason)
        build = handoff.original.build if active.container == handoff.original.container else handoff.build
        if (
            active.other_image
            or active.build != build
            or (active.container, active.data_set) != (finished.move.container_receiving_visitors, finished.move.data_set)
            or lanes.gate(witness).verdict(lane.web_address, handoff.generation).verdict is not finished.verdict
        ):
            reason = "The control route and gate did not confirm the release result. Check the serving instance before recording it."
            raise NeedsOperator(reason)
