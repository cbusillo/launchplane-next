from datetime import UTC, datetime
from string import digits
from typing import Any, Literal, Self, cast

from odoo import api, models

from launchplane.control_roles import BACKGROUND_ROLES, control_background_name
from launchplane.instance import BACK_SOON
from launchplane.judge import Work
from launchplane.plan import DESTINATION_CHECK
from launchplane.record import Reply
from launchplane.steps import Check, GiveUp, OverlayStep
from launchplane.telling import COPY_DATA_LINE, TO_PUT_BACK, UPDATE_DATA_LINE, WATCH_JOBS_LINE, named
from launchplane.updating import MODULE_UPDATE_SUFFIX

from .requests import AttemptRecord, EventRecord, MoveRequest

MERGE_LINE = named(OverlayStep("merge", "", ""))
GIVE_UP_LINE = named(GiveUp(""))
BACKGROUND_NAMES = tuple(control_background_name("", role) for role in BACKGROUND_ROLES)


def confirmed_at(event: EventRecord) -> datetime | None:
    reply = Reply.model_validate(event["saved_outcome"] or {})
    at = (reply.read_back_at or reply.at) if reply.made or reply.already or reply.read_back_at else None
    return at.replace(tzinfo=at.tzinfo or UTC) if at else None


# What a release calls the version it brings and the one it replaces.
def version_names(job: MoveRequest) -> tuple[str, str]:
    if job["settings_source_id"]:
        return "new copy", "old copy"
    return ("earlier version", "newer version") if job["rollback_to_id"] else ("new version", "old version")


# What a release has done and is doing, told only from what it recorded.
class RecordedRelease:
    def __init__(self, job: MoveRequest) -> None:
        self.original = str(job.release_original)
        self.coming, self.leaving = version_names(job)
        self.started: set[str] = set()
        self.offline = bool(job.release_pause_observed_at)
        self.merged = self.returned = False
        self.closed: datetime | None = None
        self.opened: datetime | None = None
        self.now = ""
        self.step = "backup"
        self.lines: dict[str, list[tuple[datetime, str]]] = {"backup": [], "update": [], "checks": []}
        self.switches = 0
        attempts: AttemptRecord = job["attempt_ids"]
        for attempt in attempts:
            # Whatever the last attempt was doing, it does no longer.
            self.now = ""
            # The old version came back, so this attempt starts over with a new backup.
            if self.returned:
                self.step = "backup"
            for event in attempt["event_ids"]:
                self.read(event)

    def read(self, event: EventRecord) -> None:
        did, sent = str(event["saved_did"]), cast(dict[str, Any], event["saved_action"] or {})
        at = confirmed_at(event)
        if (event["saved_error"] and not at) or did.startswith(GIVE_UP_LINE):
            self.now = ""
        elif "web_address" in sent:
            self.read_route(sent.get("to"), at)
        elif did.endswith(TO_PUT_BACK):
            self.now = f"Putting the {self.leaving} back."
        elif "verb" in sent:
            self.read_command(str(sent["verb"]), str(sent.get("container")))
        else:
            self.read_line(did)
        self.tell(event, did, sent, at)

    # Only what is over has a line of its own.
    def tell(self, event: EventRecord, did: str, sent: dict[str, Any], at: datetime | None) -> None:
        if "web_address" in sent and at:
            self.tell_route(sent.get("to"), at)
        elif "verb" in sent and at:
            if self.opened and (sent["verb"], sent.get("container")) == ("remove", self.original):
                self.add(at, f"{self.leaving.capitalize()} removed")
        elif not sent and (line := self.line_of(did, failed=bool(event["saved_error"]))):
            self.add(event["create_date"].replace(tzinfo=UTC), line)

    def add(self, at: datetime, line: str) -> None:
        self.lines[self.step].append((at, line))

    def tell_route(self, to: str | None, at: datetime) -> None:
        if to == BACK_SOON:
            if self.step == "backup":
                self.add(at, "Backup finished")
                self.step = "update"
            self.add(at, "Site closed")
        # Written, but not yet seen online.
        elif self.offline or not to:
            pass
        elif to == self.original:
            self.add(at, f"{self.leaving.capitalize()} back")
        else:
            self.add(at, "Site opened")
            self.step = "checks"
        self.switches += 1

    def line_of(self, did: str, *, failed: bool) -> str:
        if did.startswith(COPY_DATA_LINE):
            return "" if failed else "Data copied"
        if did.startswith(MERGE_LINE):
            return "" if failed else "Updated data put in place"
        if did.startswith(UPDATE_DATA_LINE) and did.endswith(MODULE_UPDATE_SUFFIX):
            return "Update failed" if failed else "Copy updated"
        if did.startswith(WATCH_JOBS_LINE):
            return "Scheduled jobs didn't start" if failed else "Scheduled jobs back on"
        if self.is_check(did):
            passed = "passed again" if self.merged else "passed its checks"
            return f"{self.coming.capitalize()} {'failed its checks' if failed else passed}"
        return ""

    def is_check(self, did: str) -> bool:
        return any(did.startswith(named(Check(container, ""))) for container in self.started)

    def read_route(self, to: str | None, at: datetime | None) -> None:
        if to == BACK_SOON:
            if at:
                self.now = "" if self.opened else "Copying the data."
                self.closed, self.opened = self.closed or at, None
                self.returned = self.merged = False
        # The old version is back, so nothing has finished.
        elif to == self.original:
            self.now = f"The {self.leaving} is back." if at and not self.offline else f"Putting the {self.leaving} back."
            if at:
                self.closed = self.opened = None
                self.returned = True
        elif to:
            self.now = "" if at and not self.offline else "Opening the site."
            self.opened = at or self.opened

    def read_command(self, verb: str, container: str) -> None:
        if verb == "start":
            self.now = self.starting(container)
        elif self.opened and verb in ("stop", "remove") and container == self.original:
            self.now = f"Removing the {self.leaving}."

    def starting(self, container: str) -> str:
        if container.startswith(self.original) and not self.returned:
            return f"Putting the {self.leaving} back."
        if container.endswith(BACKGROUND_NAMES):
            return "Turning scheduled jobs back on."
        if container.endswith(MODULE_UPDATE_SUFFIX):
            return "Updating the copy."
        if container.rstrip(digits).endswith(DESTINATION_CHECK):
            return "Checking where the keys lead."
        self.started.add(container)
        return "Testing it once more." if self.merged else f"Testing the {self.coming}."

    def read_line(self, did: str) -> None:
        if did.startswith(COPY_DATA_LINE):
            self.now = "Preparing the copy."
        elif did.startswith(MERGE_LINE):
            self.merged = True
        elif self.is_check(did):
            self.now = "Opening the site." if self.merged else "Putting the updated data in place."


# The page reads the records itself, so recording an action never waits for or fails on what they say.
def tell_open_pages(events: models.BaseModel) -> None:
    jobs = events.sudo()["attempt_id"]["request_id"].filtered_domain([("lane", "=", "production"), ("work", "=", Work.MOVE)])
    if jobs:
        cast(Any, events.env.ref("base.group_system"))._bus_send("launchplane.step", jobs.ids)


class RecordedAction(models.Model):
    _inherit = "launchplane.event"

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        # noinspection PyUnresolvedReferences
        events = super().create(vals_list)
        tell_open_pages(events)
        # noinspection PyTypeChecker
        return events

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        # noinspection PyUnresolvedReferences
        written = super().write(vals)
        tell_open_pages(self)
        return written
