from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, Field, ValidationError, model_validator

from launchplane import host_backup
from launchplane.down_alert import MOST_CHANGES

HISTORY: Final = "launchplane-watch.json"
LARGEST: Final = 64 * 1024
FRESH: Final = timedelta(minutes=3)
# Anything else is no time this check can have written, and not every number is a date.
type Seconds = Annotated[int, Field(gt=0, lt=2**32)]


# What the address check outside Launchplane saw of it. The check goes on while Launchplane is down.
class OutsideWatch(BaseModel, frozen=True):
    looked: Seconds
    seen: Annotated[
        tuple[tuple[Seconds, Literal["up", "down", "updating", "unknown"]], ...], Field(min_length=1, max_length=MOST_CHANGES)
    ]

    @model_validator(mode="after")
    def check_order(self) -> Self:
        times = [at for at, _ in self.seen]
        if times != sorted(times) or times[-1] > self.looked:
            reason = "The changes must be in order and end before the last look."
            raise ValueError(reason)
        return self

    @property
    def last_look(self) -> datetime:
        return utc(self.looked)

    @property
    def first_look(self) -> datetime:
        return utc(self.seen[0][0])

    def is_late(self, now: datetime) -> bool:
        return now - self.last_look > FRESH

    def says_up(self, now: datetime) -> bool:
        return not self.is_late(now) and self.seen[-1][1] == "up"

    def spans(self, since: datetime) -> list[tuple[bool, datetime, datetime]]:
        changes = [(utc(at), word) for at, word in self.seen]
        return [
            (word == "up", max(start, since), end)
            for (start, word), (end, _) in pairwise([*changes, (self.last_look, "")])
            if word in ("up", "down") and end > since
        ]


def utc(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


def read_watch(now: datetime) -> OutsideWatch | None:
    try:
        with (host_backup.STATUS_DIRECTORY / HISTORY).open("rb") as file:
            content = file.read(LARGEST + 1)
        watch = OutsideWatch.model_validate_json(content) if len(content) <= LARGEST else None
        return watch if watch and watch.last_look <= now + FRESH else None
    except OSError, ValidationError:
        return None
