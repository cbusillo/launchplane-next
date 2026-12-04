from collections.abc import Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from launchplane.zfs_clone import BACKUP, RESUME_GUID

RETENTION = timedelta(days=30)
FRESHNESS = timedelta(hours=24)
CONTROL_FRESHNESS = FRESHNESS + timedelta(hours=2)
MINIMUM_BACKUPS = 2


class ControlBackupStatus(BaseModel, frozen=True):
    guid: str | None = None
    captured_at: AwareDatetime | None = None
    checked_at: AwareDatetime | None = None
    verified_at: AwareDatetime | None = None
    intact: bool
    deferred: bool = False

    @property
    def last_verified_at(self) -> datetime | None:
        return self.verified_at or (self.checked_at if self.intact else None)


def read_control_backup_status(path: Path) -> ControlBackupStatus | None:
    try:
        return ControlBackupStatus.model_validate_json(path.read_bytes())
    except OSError, ValidationError:
        return None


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

    def matches(self, received: Snapshot) -> bool:
        return (self.guid, self.created, self.facts) == (received.guid, received.created, received.facts)

    def needs_refresh_at(self, invitation: datetime) -> bool:
        return self.created + FRESHNESS < invitation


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
            row["receipt"] == "received" or row.get(RESUME_GUID) == row["guid"],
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
