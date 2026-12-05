from collections.abc import Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from pydantic import BaseModel, Field

from launchplane.instance import RunningInstance
from launchplane.zfs_clone import BACKUP, COPY_OWNER, RESUME_GUID

RETENTION: Final = timedelta(days=30)
FRESHNESS: Final = timedelta(hours=24)
MINIMUM_BACKUPS: Final = 2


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


@dataclass(frozen=True)
class Snapshot:
    name: str
    guid: str
    created: datetime
    facts: BackupFacts
    received: bool = False
    copy_owner: str | None = None

    def matches(self, received: Snapshot) -> bool:
        return (self.guid, self.created, self.facts) == (received.guid, received.created, received.facts)

    def needs_refresh_at(self, invitation: datetime) -> bool:
        return self.created + FRESHNESS < invitation

    def is_from_production(self, source: RunningInstance | BackupFacts) -> bool:
        facts = self.facts
        return source.lane == facts.lane == "production" and (
            facts.product,
            facts.data_set,
            facts.build,
            facts.settings_revision,
        ) == (source.product, source.data_set, source.build, source.settings_revision)


def snapshots_from_zfs(listing: str) -> list[Snapshot]:
    snapshots: dict[str, dict[str, str]] = {}
    for line in listing.splitlines():
        name, property_name, value, origin = line.split("\t")
        if property_name == BACKUP:
            if origin not in ("local", "received"):
                continue
            snapshots.setdefault(name, {})["receipt"] = origin
        snapshots.setdefault(name, {})[property_name] = value
    found = [
        Snapshot(
            name,
            row["guid"],
            datetime.fromtimestamp(int(row["creation"]), UTC),
            BackupFacts.model_validate_json(row[BACKUP]),
            row["receipt"] == "received" or row.get(RESUME_GUID) == row["guid"] or row.get(COPY_OWNER, "-") != "-",
            row[COPY_OWNER] if row.get(COPY_OWNER, "-") != "-" else None,
        )
        for name, row in snapshots.items()
        if BACKUP in row
    ]
    return sorted(found, key=lambda each: (each.created, each.name), reverse=True)


def expired(snapshots: list[Snapshot], now: datetime, restored: Set[str] = frozenset()) -> list[Snapshot]:
    newest = sorted(snapshots, key=lambda each: (each.created, each.name), reverse=True)
    keep = set(list(dict.fromkeys(each.guid for each in newest))[:MINIMUM_BACKUPS])
    keep.update(list(dict.fromkeys(each.guid for each in newest if each.guid in restored))[:MINIMUM_BACKUPS])
    return [each for each in newest if each.guid not in keep and each.created < now - RETENTION]
