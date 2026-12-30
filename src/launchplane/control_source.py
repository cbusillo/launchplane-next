from datetime import datetime
from pathlib import Path
from typing import Final

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from launchplane.act import Stopped
from launchplane.guest_backup import GuestBackup, GuestBinding
from launchplane.host_backup import STATUS_DIRECTORY
from launchplane.instance import RunningInstance

# No backup status file can have this name.
SERVING_FILE: Final = "launchplane.serving.json"


# Launchplane is not connected to its own server, so that server says what it runs. The word soon expires.
class ControlSource(BaseModel, extra="forbid", frozen=True):
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    docker: str = Field(min_length=1)
    hostname: str = Field(min_length=1)
    filesystem: str = Field(min_length=1)
    serving: RunningInstance


def read_control_source(at: datetime) -> ControlSource | None:
    try:
        source = ControlSource.model_validate_json((STATUS_DIRECTORY / SERVING_FILE).read_bytes())
    except OSError, ValidationError:
        return None
    return source if source.checked_at <= at < source.valid_until else None


def control_backup(executor: Path, hostname: str) -> GuestBackup:
    details = executor / "control"
    binding = GuestBinding.model_validate_json((details / "guest.json").read_bytes())
    if binding.hostname != hostname:
        reason = "The outside backup binding names a different control guest."
        raise Stopped(reason)
    guest = GuestBackup.connect(
        binding.origin, binding.node, binding.storage, binding.vmid, executor / "proxmox.token", details / "proxmox-ca.pem"
    )
    guest.check_guest(binding.hostname)
    return guest
