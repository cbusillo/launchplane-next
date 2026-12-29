from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal, Self, cast

from odoo import api, models

from launchplane.instance import BACK_SOON, background_service_container_of
from launchplane.judge import Work
from launchplane.record import Reply
from launchplane.telling import MERGE_DATA_LINE, TO_PUT_BACK
from launchplane.updating import MODULE_UPDATE_SUFFIX

from .requests import EventRecord, MoveRequest


def confirmed_at(event: EventRecord) -> datetime | None:
    reply = Reply.model_validate(event["saved_outcome"] or {})
    return (reply.read_back_at or reply.at) if reply.made or reply.already or reply.read_back_at else None


# What a release calls the version it brings and the one it replaces.
def version_names(job: MoveRequest) -> tuple[str, str]:
    if job["settings_source_id"]:
        return "new copy", "old copy"
    return ("earlier version", "newer version") if job["rollback_to_id"] else ("new version", "old version")


class ReleaseReading:
    def __init__(self, job: MoveRequest) -> None:
        self.original = str(job.release_original)
        self.coming, self.leaving = version_names(job)
        self.started: set[str] = set()
        self.merged = self.opened = False
        self.now = ""

    def read(self, event: EventRecord) -> None:
        did, sent = str(event["saved_did"]), cast(dict[str, Any], event["saved_action"] or {})
        if "web_address" in sent:
            self.read_route(sent["to"], confirmed=confirmed_at(event) is not None)
        elif did.endswith(TO_PUT_BACK):
            self.now = f"Putting the {self.leaving} back."
        elif "verb" in sent:
            self.read_command(sent["verb"], str(sent["container"]))
        elif not event["saved_error"]:
            self.read_line(did)

    def read_route(self, to: str | None, *, confirmed: bool) -> None:
        if to == BACK_SOON:
            if confirmed:
                self.now = "" if self.opened else "Copying the data."
        elif to == self.original:
            self.now = "" if confirmed else f"Putting the {self.leaving} back."
            self.merged = self.opened = False
        elif to:
            self.opened = self.opened or confirmed
            self.now = "" if confirmed else "Opening the site."

    def read_command(self, verb: str, container: str) -> None:
        if verb == "start":
            self.now = self.starting(container)
        elif self.opened and verb in ("stop", "remove") and container == self.original:
            self.now = f"Removing the {self.leaving}."

    def starting(self, container: str) -> str:
        if container in (self.original, background_service_container_of(self.original)):
            return f"Putting the {self.leaving} back."
        if container.endswith(MODULE_UPDATE_SUFFIX):
            return "Updating the copy."
        if container.endswith(background_service_container_of("")):
            return "Turning scheduled jobs back on."
        self.started.add(container)
        return "Testing it once more." if self.merged else f"Testing the {self.coming}."

    def read_line(self, did: str) -> None:
        if did.startswith(MERGE_DATA_LINE):
            self.merged = True
        elif any(did.startswith(f"check {container} at ") for container in self.started):
            self.now = "Opening the site." if self.merged else "Putting the updated data in place."


# Told only from what the release recorded. Empty when no action says more than the request itself does.
def under_way(job: MoveRequest) -> str:
    reading = ReleaseReading(job)
    for event in job["attempt_ids"]["event_ids"]:
        reading.read(event)
    return reading.now


# A page that shows the release reads its line again only when this says something else.
@contextmanager
def telling_each_step(attempts: models.BaseModel) -> Generator[None]:
    jobs = attempts.sudo()["request_id"].filtered_domain([("lane", "=", "production"), ("work", "=", Work.MOVE)])
    before = {job: under_way(job) for job in jobs}
    yield
    if changed := [job.id for job, told in before.items() if under_way(job) != told]:
        cast(Any, attempts.env.ref("base.group_system"))._bus_send("launchplane.step", changed)


class RecordedAction(models.Model):
    _inherit = "launchplane.event"

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        with telling_each_step(self.env["launchplane.attempt"].browse([vals["attempt_id"] for vals in vals_list])):
            # noinspection PyTypeChecker,PyUnresolvedReferences
            return super().create(vals_list)

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        with telling_each_step(self["attempt_id"]):
            # noinspection PyUnresolvedReferences
            return super().write(vals)
