from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from fcntl import LOCK_EX, flock
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from json import dumps, loads
from pathlib import Path
from sys import argv
from time import time
from urllib.parse import urljoin, urlsplit

TIMEOUT = 5
RELEASE_GRACE = 10 * 60
RELEASE_CLOSED = "Release in progress."
RELEASE_NEEDS_PERSON = "<h1>Release needs a person</h1>"
CONTROL_PRODUCT_PAGE = "/launchplane/control-product"
REQUEST_ERRORS = (OSError, HTTPException, ValueError)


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


def post_notice(webhook: str, subject: str, outcome: Outcome, *, link: str, detail: str = "") -> bool:
    try:
        url = urlsplit(webhook)
        if url.scheme != "https" or url.netloc not in {"discord.com", "discordapp.com"} or not url.path.startswith("/api/webhooks/"):
            return False
        label = {Outcome.DOWN: "Down", Outcome.HEALTHY: "Recovered", Outcome.STUCK: "Cannot tell"}[outcome]
        content = f"{subject} · {label}"
        if detail:
            content += f"\n{detail}"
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
                return Door.ANSWERING
        if response.status == 503 and release is Door.RELEASE:
            return release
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

    def observe(self, door: Door, now: float) -> tuple[Watch, Outcome]:
        release_since = None
        if door is Door.RELEASE:
            release_since = now if self.release_since is None else self.release_since
        quiet = release_since is not None and now - release_since < RELEASE_GRACE
        sample = Outcome.STUCK if quiet else Outcome.HEALTHY if door is Door.ANSWERING else Outcome.DOWN
        immediate = door in (Door.RELEASE, Door.NEEDS_PERSON)
        confirmed = confirm_outcome(self.confirmed, sample, self.failed, immediate=immediate)
        return replace(self, confirmed=confirmed, failed=sample is Outcome.DOWN, release_since=release_since), sample


def save_watch(path: Path, watch: Watch) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(dumps(asdict(watch)))
    pending.replace(path)


def watch_once(address: str, state_path: Path, webhook: str) -> bool:
    with state_path.with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)
        if state_path.exists():
            saved = Watch(**loads(state_path.read_text()))
            saved = replace(saved, confirmed=Outcome(saved.confirmed), notified=Outcome(saved.notified))
        else:
            saved = Watch()
        watch, sample = saved.observe(read_door(address), time())
        save_watch(state_path, watch)
        if watch.confirmed == sample and watch.confirmed != watch.notified:
            if not post_notice(webhook, "Launchplane public address", watch.confirmed, link=urljoin(address, CONTROL_PRODUCT_PAGE)):
                return False
            save_watch(state_path, replace(watch, notified=watch.confirmed))
        return True


if __name__ == "__main__":
    address, state, webhook_file = argv[1:]
    if not watch_once(address, Path(state), Path(webhook_file).read_text().strip()):
        raise SystemExit("Could not deliver the Launchplane public address notice. The next check will retry.")
