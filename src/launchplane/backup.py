from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel, Field

from launchplane.instance import RunningInstance

FRESHNESS: Final = timedelta(hours=24)


class BackupFacts(BaseModel, extra="forbid", frozen=True):
    product: str
    lane: str
    data_set: str
    generation: str
    build: str
    settings_revision: str
    files: bool
    registration: int | None = None
    release_build: str | None = None
    release_settings: str | None = None
    database_build: str | None = Field(default=None, exclude_if=lambda value: value is None)
    capture: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # A person chose this backup to look around in Testing. It never proves a release.
    opened: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def snapshot_name(self) -> str:
        return f"lp-{self.capture or self.generation}"


@dataclass(frozen=True)
class Snapshot:
    name: str
    guid: str
    created: datetime
    facts: BackupFacts
    received: bool = False

    def matches(self, received: Snapshot) -> bool:
        return (self.guid, self.created, self.facts) == (received.guid, received.created, received.facts)

    def needs_refresh_at(self, invitation: datetime) -> bool:
        return self.created + FRESHNESS < invitation

    def is_from_production(self, source: RunningInstance | BackupFacts) -> bool:
        facts = self.facts
        if facts.opened:
            return False
        return source.lane == facts.lane == "production" and (
            facts.product,
            facts.data_set,
            facts.build,
            facts.settings_revision,
        ) == (source.product, source.data_set, source.build, source.settings_revision)
