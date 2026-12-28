import hashlib
import hmac
from dataclasses import dataclass
from typing import Final

from pydantic import BaseModel, Field, ValidationError

BODY_LIMIT: Final = 256 * 1024
EVENT_PATH: Final = "/git-host/events"


class EventRepository(BaseModel):
    id: int = Field(gt=0)
    full_name: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")


class EventRun(BaseModel):
    path: str
    event: str


class EventBody(BaseModel):
    action: str
    repository: EventRepository
    workflow_run: EventRun | None = None


@dataclass(frozen=True)
class WakeHint:
    repository: str
    repository_id: int
    workflow: str | None


def signed_body(raw: bytes, signature: str, secret: bytes) -> bool:
    if not secret or len(raw) > BODY_LIMIT:
        return False
    digest = hmac.new(secret, raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.encode(), f"sha256={digest}".encode())


def wake_hint(raw: bytes, event: str) -> WakeHint | None:
    if event not in ("workflow_run", "pull_request"):
        return None
    try:
        body = EventBody.model_validate_json(raw)
    except ValidationError:
        raise ValueError("The event does not identify a repository and action.") from None
    repository = body.repository
    if event == "workflow_run":
        run = body.workflow_run
        if body.action != "completed" or run is None or run.event not in ("push", "pull_request"):
            return None
        return WakeHint(repository.full_name, repository.id, run.path)
    if body.action not in ("opened", "reopened", "synchronize", "ready_for_review", "closed"):
        return None
    return WakeHint(repository.full_name, repository.id, None)
