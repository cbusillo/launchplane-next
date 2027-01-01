from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from fcntl import LOCK_EX, flock
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from itertools import pairwise
from json import dumps, loads
from pathlib import Path
from sys import argv, stderr
from time import time
from typing import Any, Final
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

EASTERN: Final = "America/New_York"
NOTICE_TITLE_LIMIT: Final = 160
TIMEOUT = 5
RELEASE_GRACE = 10 * 60
HISTORY_KEPT: Final = 8 * 24 * 60 * 60
MISSED_LOOKS: Final = 90
MOST_CHANGES: Final = 2000
# After an update or restart the worker needs a moment for its first checks.
CHECKS_GRACE: Final = 4 * 60
CHECKS_HEADER: Final = "X-Launchplane-Checks"
CHECKS_STOPPED: Final = "stopped"
STOPPED_NOTICE: Final = "Launchplane has stopped checking sites."
RELEASE_CLOSED = "Release in progress."
BACK_SOON_TITLE: Final = "<title>Back soon</title>"
RELEASE_NEEDS_PERSON = "<h1>Release needs a person</h1>"
CONTROL_PRODUCT_PAGE = "/launchplane/control-product"
REQUEST_ERRORS = (OSError, HTTPException, ValueError)
BROKEN_HISTORY: Final = (FileNotFoundError, ArithmeticError, AttributeError, LookupError, RecursionError, TypeError, ValueError)


class Outcome(StrEnum):
    HEALTHY = "Healthy"
    DOWN = "Down"
    STUCK = "Stuck"


def confirm_outcome(confirmed: Outcome, sample: Outcome, failed_before: bool, *, immediate: bool = False) -> Outcome:
    if sample is Outcome.STUCK:
        return confirmed
    if sample is Outcome.DOWN and not (failed_before or immediate):
        return confirmed
    return sample


def eastern_time(at: datetime, now: datetime, *, show_date: bool = False, show_seconds: bool = False) -> str:
    zone = ZoneInfo(EASTERN)
    local, today = at.astimezone(zone), now.astimezone(zone)
    seconds = f":{local.second:02d}" if show_seconds else ""
    clock = f"{local.hour % 12 or 12}:{local.minute:02d}{seconds} {'PM' if local.hour >= 12 else 'AM'} ET"
    if local.date() == today.date() and not show_date:
        return clock
    day = f"{local:%b} {local.day}"
    if local.year != today.year:
        day = f"{day}, {local.year}"
    return f"{day} at {clock}"


def production_notice(
    subject: str,
    outcome: Outcome,
    since: datetime,
    now: datetime,
    *,
    reason: str = "",
    title: str = "",
    down_for: timedelta | None = None,
    back_soon_since: datetime | None = None,
) -> str:
    if back_soon_since and outcome is Outcome.STUCK:
        return f"{subject} has been on Back soon since {eastern_time(back_soon_since, now)}. {reason}"
    at = eastern_time(since, now)
    parts = [
        {
            Outcome.DOWN: f"{subject} is down since {at}.",
            Outcome.HEALTHY: f"{subject} is back.",
            Outcome.STUCK: f"Can't check {subject} since {at}.",
        }[outcome]
    ]
    if reason:
        parts.append(reason)
    if outcome is Outcome.DOWN and title:
        if len(title) > NOTICE_TITLE_LIMIT:
            title = title[: NOTICE_TITLE_LIMIT - 1].rstrip() + "…"
        ending = "" if title.endswith((".", "!", "?", "…")) else "."
        parts.append(f"Live: {title}{ending}")
    if outcome is Outcome.HEALTHY and down_for is not None:
        minutes = int(down_for.total_seconds() // 60)
        duration = "less than a minute" if minutes < 1 else f"{minutes} {'minute' if minutes == 1 else 'minutes'}"
        parts.append(f"Down {duration}.")
    return " ".join(parts)


def post_notice(webhook: str, subject: str, outcome: Outcome, *, link: str, message: str = "") -> bool:
    try:
        url = urlsplit(webhook)
        if url.scheme != "https" or url.netloc not in {"discord.com", "discordapp.com"} or not url.path.startswith("/api/webhooks/"):
            return False
        content = (
            message
            or {
                Outcome.DOWN: f"{subject} is down.",
                Outcome.HEALTHY: f"{subject} is back.",
                Outcome.STUCK: f"Can't check {subject}.",
            }[outcome]
        )
        if link:
            content += f"\n{link}"
        payload = dumps({"content": content, "allowed_mentions": {"parse": []}})
        connection = HTTPSConnection(url.netloc, timeout=TIMEOUT)
        try:
            connection.request("POST", url.path, payload, {"Content-Type": "application/json", "User-Agent": "Launchplane alerts"})
            return 200 <= connection.getresponse().status < 300
        finally:
            connection.close()
    except REQUEST_ERRORS:
        return False


class Door(StrEnum):
    ANSWERING = "answering"
    FAILED = "failed"
    RELEASE = "release"
    NEEDS_PERSON = "needs-person"
    CHECKS_STOPPED = "checks-stopped"


def read_release_status(connection: HTTPConnection, host: str | None = None) -> Door:
    try:
        connection.request("GET", "/launchplane/release-status", headers={"Host": host} if host else {})
        status = connection.getresponse()
        page = status.read(1024).decode(errors="replace")
        if status.status == 200 and page == "No release needs attention.":
            return Door.ANSWERING
        if status.status == 503:
            if page == RELEASE_CLOSED:
                return Door.RELEASE
            if RELEASE_NEEDS_PERSON in page:
                return Door.NEEDS_PERSON
        return Door.FAILED
    except REQUEST_ERRORS:
        return Door.FAILED
    finally:
        connection.close()


def read_door(address: str) -> Door:
    url = urlsplit(address)
    connection = HTTPSConnection(url.netloc, timeout=TIMEOUT)
    release = read_release_status(connection)
    if release in (Door.NEEDS_PERSON, Door.FAILED):
        return release
    try:
        connection.request("GET", "/", headers={"Accept": "text/html"})
        response = connection.getresponse()
        if response.status == 303:
            redirect = urlsplit(urljoin(address, response.getheader("Location", "")))
            if (redirect.scheme, redirect.netloc, redirect.path) == ("https", url.netloc, "/authentik/login"):
                return Door.CHECKS_STOPPED if response.getheader(CHECKS_HEADER) == CHECKS_STOPPED else Door.ANSWERING
        # While its data is copied, a release shows Back soon and its status doesn't say so yet.
        if response.status == 503 and (release is Door.RELEASE or BACK_SOON_TITLE in response.read(1024).decode(errors="replace")):
            return Door.RELEASE
        return Door.FAILED
    except REQUEST_ERRORS:
        return Door.FAILED
    finally:
        connection.close()


@dataclass(frozen=True)
class Watch:
    confirmed: Outcome = Outcome.HEALTHY
    notified: Outcome = Outcome.HEALTHY
    failed: bool = False
    release_since: float | None = None
    checks_stopped_since: float | None = None

    def observe(self, door: Door, now: float) -> tuple[Watch, Outcome]:
        # One missed look says nothing about the release or the checks.
        missed_one = door is Door.FAILED and not self.failed
        release_since = self.release_since if missed_one else None
        checks_stopped_since = self.checks_stopped_since if missed_one else None
        if door is Door.RELEASE:
            release_since = now if self.release_since is None else self.release_since
        if door is Door.CHECKS_STOPPED:
            checks_stopped_since = now if self.checks_stopped_since is None else self.checks_stopped_since
        quiet = (door is Door.RELEASE and now - (release_since or now) < RELEASE_GRACE) or (
            door is Door.CHECKS_STOPPED and now - (checks_stopped_since or now) < CHECKS_GRACE
        )
        sample = Outcome.STUCK if quiet else Outcome.HEALTHY if door is Door.ANSWERING else Outcome.DOWN
        immediate = door in (Door.RELEASE, Door.NEEDS_PERSON, Door.CHECKS_STOPPED)
        confirmed = confirm_outcome(self.confirmed, sample, self.failed, immediate=immediate)
        failed = sample is Outcome.DOWN
        return Watch(confirmed, self.notified, failed, release_since, checks_stopped_since), sample


def save_watch(path: Path, watch: Watch) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(dumps(asdict(watch)))
    pending.replace(path)


# What a visitor got, for the line Launchplane draws of itself. An update that takes too long alerts, and is still an update.
SEEN_BY_VISITORS: Final = {
    Door.ANSWERING: "up",
    Door.CHECKS_STOPPED: "up",
    Door.RELEASE: "updating",
    Door.NEEDS_PERSON: "unknown",
    Door.FAILED: "down",
}


def add_look(history: dict[str, Any], word: str, now: int) -> dict[str, Any]:
    seen = [(int(at), str(said)) for at, said in history["seen"]] if history["looked"] <= now else []
    if seen and now - history["looked"] > MISSED_LOOKS:
        seen.append((history["looked"], "unknown"))
    if not seen or seen[-1][1] != word:
        seen.append((now, word))
    kept = [entry for entry, following in pairwise(seen) if following[0] > now - HISTORY_KEPT] + seen[-1:]
    return {"looked": now, "seen": kept[-MOST_CHANGES:]}


# The history only draws a line, so a broken one starts afresh.
def keep_history(path: Path, word: str, now: int) -> None:
    try:
        try:
            history = add_look(loads(path.read_text()), word, now)
        except BROKEN_HISTORY:
            history = add_look({"looked": now, "seen": []}, word, now)
        pending = path.with_suffix(".tmp")
        pending.write_text(dumps(history))
        pending.replace(path)
    except OSError as error:
        stderr.write(f"Could not keep the history of the Launchplane address. {error}\n")


def watch_once(address: str, state_path: Path, webhook: str) -> bool:
    with state_path.with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)
        if state_path.exists():
            saved = Watch(**loads(state_path.read_text()))
            saved = replace(saved, confirmed=Outcome(saved.confirmed), notified=Outcome(saved.notified))
        else:
            saved = Watch()
        door, now = read_door(address), time()
        watch, sample = saved.observe(door, now)
        save_watch(state_path, watch)
        try:
            if watch.confirmed == sample and watch.confirmed != watch.notified:
                message = STOPPED_NOTICE if door is Door.CHECKS_STOPPED else ""
                link = urljoin(address, CONTROL_PRODUCT_PAGE)
                if not post_notice(webhook, "Launchplane", watch.confirmed, link=link, message=message):
                    return False
                save_watch(state_path, replace(watch, notified=watch.confirmed))
            return True
        finally:
            # Last, so nothing about the history can hold up a notice.
            keep_history(state_path.with_name("history.json"), SEEN_BY_VISITORS[door], int(now))


if __name__ == "__main__":
    address, state, webhook_file = argv[1:]
    if not watch_once(address, Path(state), Path(webhook_file).read_text().strip()):
        raise SystemExit("Could not deliver the Launchplane public address notice. The next check will retry.")
