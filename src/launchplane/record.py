import hashlib
from collections.abc import Callable, Collection, Generator
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, NamedTuple, Protocol

import psycopg
from psycopg.rows import scalar_row
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from launchplane.data_set import login_of
from launchplane.instance import LaneRoute, Verdict
from launchplane.judge import Work
from launchplane.legacy_import import DIGEST
from launchplane.secret_boundary import JsonValue, KnownSecrets, cleaned_value
from launchplane.steps import Command, PutBack, Sent
from launchplane.telling import TO_PUT_BACK

MINUTES_AN_ENDED_REQUEST_IS_SHOWN: Final = 10

# Asked before each action on the host: whether the lane's turn is still held.
type Held = Callable[[], bool]


class RecordError(Exception):
    pass


# Writing a request may or may not have reached the record, so the request may be worked.
class Refused(Exception):
    pass


REQUEST_CONTAINS_PRIVATE_VALUE: Final = (
    "What was sent carries a secret Launchplane gave a lane, and the record keeps what was sent, so nothing was "
    "written. Nothing was changed."
)


class CarriesASecret(Exception):
    pass


# Another Launchplane has taken the request up since this attempt began, so this attempt writes nothing more.
class Interrupted(Exception):
    pass


# The one place every value passes on its way into the record, which outlives the container that holds a secret. What a
# caller sent is refused when it carries a secret a container holds; what Launchplane writes itself is cleaned of it.
class Gate:
    def __init__(self, secrets: KnownSecrets) -> None:
        self.secrets = secrets

    def refuse(self, *values: JsonValue) -> None:
        if self.clean(list(values)) != list(values):
            raise CarriesASecret(REQUEST_CONTAINS_PRIVATE_VALUE)

    def clean(self, value: JsonValue) -> JsonValue:
        return cleaned_value(value, self.secrets.secrets_seen())


RELEASE_HOLD_CHANGED: Final = "The release hold changed. Review the hotfix again."
RELEASES_ON_HOLD: Final = "Releases are on hold for this product."
RELEASE_HELD: Final = "Releases are paused. Waiting for the administrator."
SITE_ARCHIVED: Final = "This site is archived. Unarchive it first."


class Stands(StrEnum):
    WAITING = "waiting"
    WORKING = "working"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REPLACED = "replaced"


ENDED: Final = (Stands.DONE, Stands.FAILED, Stands.CANCELLED, Stands.REPLACED)
COMMAND_HISTORY_PREFIX: Final = " Of its commands for the lane's parts, "

ATTEMPTED: Final = {
    Work.MOVE: "The move of {lane} of {product} to {build}",
    Work.REFRESH: "Refreshing testing data for {product}",
    Work.CHECK: "Checking {build} of {product} on fresh data",
    Work.RETIRE: "Retiring {lane} of {product}",
    Work.BEGIN_MAINTENANCE: "Putting into maintenance {lane} of {product}",
    Work.END_MAINTENANCE: "Taking out of maintenance {lane} of {product}",
    Work.RESTART: "Restarting the website of {product}",
    Work.COPY: "Copying the data of {lane} of {product}",
}


class Asked(BaseModel, frozen=True):
    product: str
    lane: str
    work: Work
    build: str | None = None
    delete_data_set: str | None = None
    override_reason: str | None = Field(default=None, exclude_if=lambda reason: reason is None)
    # The publishing run a move named. Its `build` is then what that run was verified to have published.
    run: int | None = None
    release_changes: str | None = Field(default=None, exclude_if=lambda value: value is None)
    release_source: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # A release without one starts as soon as it can.
    release_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    # The planned release the person agreed to replace. It ends when this one is admitted, so no request keeps it.
    release_replaces: int | None = Field(default=None, exclude=True)
    release_asked_by_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    legacy_import: str | None = Field(default=None, pattern=f"^{DIGEST}$", exclude_if=lambda value: value is None)

    # What the caller named, which a key is held to: a run names its build.
    def named(self) -> Asked:
        return self.model_copy(update={"release_replaces": None} | ({} if self.run is None else {"build": None}))

    def attempted(self) -> str:
        return ATTEMPTED[self.work].format(lane=self.lane, product=self.product, build=self.build)


class Request(Asked, frozen=True):
    id: int
    # The number of the release this request is: stamped on what it makes, and never given to another request.
    generation: str
    asked_by: str
    asked_at: datetime
    product_id: int | None = None
    lane_id: int | None = None
    asked_by_id: int | None = None
    cancel_asked_by_id: int | None = None
    blocked_by_id: int | None = None
    rollback_of_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    rollback_to_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    wait_reason: str | None = None
    wait_since: datetime | None = None
    retry_at: datetime | None = None
    next_actor: str | None = None
    expected_by: datetime | None = None
    overdue: bool = False
    stands: Stands
    ended_at: datetime | None
    answer: dict[str, Any] | None
    error: str | None
    cancel_asked_at: datetime | None = None
    cancel_asked_by: str | None = None
    # Why a cancel that was asked was not carried out, once the worker has read the host and said so.
    cancel_refused: str | None = None
    # The newer request for the lane that took the waiting place from this one, which then ended with nothing done.
    replaced_by: int | None = None

    def asked(self) -> Asked:
        return Asked.model_validate(self.model_dump(include=set(Asked.model_fields)))


class Attempt(BaseModel):
    # What the gate knows the attempt by. It is no part of an answer, which counts a request's attempts from one.
    id: int = Field(exclude=True)
    number: int
    began_at: datetime
    ended_at: datetime | None
    ended: str | None


# What came of a change that was sent. With no answer `made` is None. `read_back_at` is when a later attempt read what
# only this request can have made: a routes file that names it and the attempt, or a container under its generation.
class Reply(BaseModel):
    made: bool | None = None
    already: bool = False
    at: datetime | None = None
    read_back_at: datetime | None = None


# One line of what a request did. A change of the route has `action`, and a command for a part or a login made or
# removed has `command`, written before it was sent, and `outcome` once anything is known of it. Any other line is
# written once done or refused.
class Event(BaseModel):
    id: int = Field(exclude=True)
    at: datetime
    attempt: int
    did: str
    error: str | None
    action: Sent | None = None
    command: Command | None = None
    outcome: Reply | None = None

    # Both are kept as what was sent, and a command is told from a change of the route by its verb.
    @model_validator(mode="before")
    @classmethod
    def command_apart(cls, line: dict[str, Any]) -> dict[str, Any]:
        sent = line.get("action")
        return line | {"action": None, "command": sent} if isinstance(sent, dict) and "verb" in sent else line

    # Whether what was sent is the request's own: the gate or Docker said so, or a later reading can only be of it.
    @property
    def is_own(self) -> bool:
        reply = self.outcome
        return reply is not None and (reply.made is True or reply.read_back_at is not None)

    @property
    def has_no_answer(self) -> bool:
        sent = self.action or self.command
        return sent is not None and not self.is_own and (self.outcome is None or self.outcome.made is None)

    # Whether this is a change of the route the request made: the gate said so, or the routes file named it.
    @property
    def is_credited(self) -> bool:
        return self.action is not None and self.is_own

    # Whether a reading shows what only this line can have sent: a routes file stamped with the request and attempt that
    # sent it, or a container made under the request's generation, which also holds the login made for it. No container
    # shows who started, stopped or removed it, and nothing shows who removed a login.
    def is_seen_in(self, route: LaneRoute, stamp: str, made: Collection[str]) -> bool:
        if (sent := self.command) is not None:
            names = made if sent.login is None else {login_of(container) for container in made}
            return sent.verb == "make" and (sent.login or sent.container) in names
        return self.action is not None and (self.action.to, stamp) == (route.written, route.installed_by)


class Kept(Request, frozen=True):
    # What the gate answered for a move's release when the move ended. None is no move, or one ended before this was kept.
    release_verdict: Verdict | None = None
    attempts: list[Attempt]
    events: list[Event]

    def own_commands(self) -> list[Command]:
        return [sent for sent in (each.command for each in self.events if each.is_own) if sent is not None]

    def commands_not_answered(self) -> list[str]:
        lost = [(each.did, each.command) for each in self.events if each.has_no_answer]
        silent = [(did, "the database server" if sent.login else "Docker") for did, sent in lost if isinstance(sent, Command)]
        return [f"{did} may have been sent, and {asked} did not answer" for did, asked in silent]

    # What a request that failed with no answer says of its commands for parts, beside why it failed.
    def commands_said(self) -> str:
        told = [*(f"{each.line} was done" for each in self.own_commands()), *self.commands_not_answered()]
        return f"{COMMAND_HISTORY_PREFIX}{'; '.join(told)}." if told else ""

    # The lines with no answer that a later reading can show to be the request's own. Of the makes of one container or
    # of one login only the last can be, and none where a make of it was answered: what is read shows one make, and not
    # which line sent it.
    def lines_to_read_back(self) -> list[Event]:
        makes: dict[Command, Event] = {}
        for each in self.events:
            if each.command is not None and each.command.verb == "make":
                makes[each.command] = each
        unanswered = [each for each in self.events if each.has_no_answer]
        return [each for each in unanswered if each.command is None or makes.get(each.command) is each]


# An attempt begun. `again` says the request had one before it, which may have sent the host a change that has not run yet.
class Taken(NamedTuple):
    attempt: int
    again: bool


class WorkerRecord(Protocol):
    def read(self, request: int) -> Kept | None: ...
    def next_up(self) -> list[Request]: ...
    def turn(self, product: str, lane: str) -> AbstractContextManager[Held | None]: ...
    def take_up(self, request: int) -> Taken | None: ...
    def leave_open(
        self, attempt: int, why: str, *, needs_operator: bool = False, waiting_for: str | None = None, park_committed: bool = False
    ) -> None: ...
    def note(self, attempt: int, did: str, error: str | None) -> None: ...
    def observe_pause(self, attempt: int, paused: bool, at: datetime) -> None: ...
    def about_to(self, attempt: int, did: str, action: Sent | Command) -> int: ...
    def complete(self, attempt: int, line: int, outcome: Reply, error: str | None = None) -> None: ...
    def end(
        self, attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> bool: ...
    def cancel_asked(self, request: int) -> bool: ...
    def refuse_cancel(self, request: int, why: str) -> None: ...


# A caller never needs its key shown back, so only this is kept: a key that is a secret cannot be read from the record.
def key_digest(idempotency_key: str | None) -> str | None:
    return None if idempotency_key is None else hashlib.sha256(idempotency_key.encode()).hexdigest()


def how_cancelled(request: Request) -> str:
    answer = PutBack.model_validate(request.answer or {})
    did = (
        f"Done to put the lane back: {'; '.join(answer.put_back)}." if answer.put_back else "Nothing on the host had to be put back."
    )
    kept = f" It made the data set {', '.join(answer.data_sets_kept)}, which is kept." if answer.data_sets_kept else ""
    return f"{request.attempted()} was cancelled by {request.cancel_asked_by}. {did}{kept}"


def how_replaced(request: Request) -> str:
    return (
        f"{request.attempted()} was replaced by request {request.replaced_by} while it waited. It was never taken up, "
        "so nothing was done."
    )


# What every attempt did to put the lane back, a command only where it is the request's own. Nothing is decided from it.
def put_back_told(kept: Kept) -> list[str]:
    back = [event for event in kept.events if event.did.endswith(TO_PUT_BACK) and (event.command is None or event.is_own)]
    told = [event.did.removesuffix(TO_PUT_BACK) for event in back]
    return list(dict.fromkeys(told))


# What is said of a move that failed with a cancel asked of it, from the gate's verdict kept when it ended.
def how_cancel_won(request: Kept) -> str | None:
    asked = request.cancel_asked_at is not None and request.cancel_refused is None
    if not asked or request.stands != Stands.FAILED or not request.work.switches_route:
        return None
    if request.release_verdict is None:
        return f"{request.error} What the gate answered for its cancel was not kept."
    return request.error if request.release_verdict is Verdict.ABANDONED else None


# One sentence for a request no cancel will end, or None while one has ended it or still may.
def why_not_cancelled(kept: Kept) -> str | None:
    ended = f"Request {kept.id} ended as {kept.stands}"
    if kept.cancel_refused is not None:
        return f"{kept.cancel_refused} {ended}." if kept.stands in ENDED else kept.cancel_refused
    if (won := how_cancel_won(kept)) is not None:
        return f"{won} {ended}."
    if kept.stands in (Stands.DONE, Stands.FAILED, Stands.REPLACED):
        return f"{ended}, so it was not cancelled. Nothing was changed by this call."
    return None


GIVEN_UP: Final = "A person gave it up, with its lane read as it was before the request or as the request would leave it."


def key_reused(written: Request) -> Refused:
    return Refused(
        f"The Idempotency-Key was given with request {written.id}, which asked something else: "
        f"{written.attempted()}. Nothing was written. Ask with a new key, or with none."
    )


def said(asked: Asked) -> list[JsonValue]:
    values: list[JsonValue] = [asked.product, asked.lane, asked.work.value, asked.build, asked.delete_data_set, asked.run]
    private = (asked.override_reason, asked.release_changes, asked.release_source, asked.legacy_import)
    return [*values, *[value for value in private if value is not None]]


@contextmanager
def lane_turn(database_name: str, product: str, lane: str) -> Generator[Held | None]:
    try:
        connection = psycopg.connect(database_name, autocommit=True, connect_timeout=3)
    except psycopg.Error as error:
        raise RecordError("Could not connect to the request database to take a lane's turn.") from error
    with closing(connection), connection.cursor(row_factory=scalar_row) as cursor:
        try:
            cursor.execute("select pg_try_advisory_lock(hashtextextended(%s, 0))", [f"{product}/{lane}"])
            taken = cursor.fetchone()
        except psycopg.Error as error:
            raise RecordError("Could not take the lane's turn in the request database.") from error

        def held() -> bool:
            try:
                cursor.execute(
                    "select exists (select from pg_locks where locktype = 'advisory' and pid = pg_backend_pid() and granted)"
                )
                status = cursor.fetchone()
            except psycopg.Error:
                return False
            return status is True

        yield held if taken is True else None
