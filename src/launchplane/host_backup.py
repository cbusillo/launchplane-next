import os
import re
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

STATUS_DIRECTORY: Final = Path("/run/launchplane/host-backups")
BINDING: Final = re.compile(r"[a-z][a-z0-9-]{0,62}")


class BackupRefusal(StrEnum):
    UNREAD = "unread"
    OVERDUE = "overdue"
    STORAGE = "storage"

    @property
    def reason(self) -> str:
        if self is BackupRefusal.UNREAD:
            return "Waiting for current host backup status for production."
        if self is BackupRefusal.STORAGE:
            return "Waiting for storage to finish before taking the release snapshot."
        return "The host backup is overdue."


class BackupStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: str = Field(min_length=1)
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    newest_at: AwareDatetime | None
    max_age_seconds: int = Field(gt=0, strict=True)

    def is_readable_at(self, at: datetime) -> bool:
        return self.checked_at <= at < self.valid_until and (self.newest_at is None or self.newest_at <= self.checked_at)

    def is_current(self, at: datetime) -> bool:
        return (
            self.is_readable_at(at) and self.newest_at is not None and (at - self.newest_at).total_seconds() <= self.max_age_seconds
        )


def read_status(binding: str, at: datetime) -> BackupStatus | None:
    if not BINDING.fullmatch(binding):
        return None
    try:
        status = BackupStatus.model_validate_json((STATUS_DIRECTORY / f"{binding}.json").read_bytes())
    except OSError, ValidationError:
        return None
    return status if status.is_readable_at(at) else None


def control_backup_subject() -> str | None:
    return os.getenv("LAUNCHPLANE_CONTROL_DATASET") or None
