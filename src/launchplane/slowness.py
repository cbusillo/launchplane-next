import re
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from threading import Timer
from time import monotonic
from typing import Final

from docker.models.containers import Container
from pydantic import BaseModel

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.power import serving_workers
from launchplane.sizing import MIB

PERIOD: Final = 300
HOUR: Final = timedelta(hours=1)
DAY: Final = timedelta(days=1)
MAX_LINES: Final = 20_000
MAX_BYTES: Final = 8 * MIB
LOG_SECONDS: Final = 8
SLOW_MS: Final = 2000
FULL_SHARE: Final = 0.7
SHORTEST_PERIOD: Final = 60
# Only the numeric tail is parsed. The rest of the line can hold a session identifier and private request data.
RESPONSE: Final = re.compile(
    rb' HTTP/[0-9.?]+" ([1-5][0-9]{2}) (?:[0-9]+|stream|-) [0-9]+ ([0-9]+(?:\.[0-9]+)?) ([0-9]+(?:\.[0-9]+)?) (?:ro|rw|ro->rw|-)$'
)
LOGGED_ERROR: Final = re.compile(rb"^\d{4}-\d\d-\d\d \S+ \d+ (?:ERROR|CRITICAL) ")


class Traffic(BaseModel):
    requests: int = 0
    client_errors: int = 0
    server_errors: int = 0
    log_errors: int = 0
    unreadable: int = 0
    elapsed: int = 0
    sql: int = 0
    slow: int = 0
    slow_elapsed: int = 0
    slow_sql: int = 0

    @property
    def severity(self) -> tuple[int, int]:
        return self.slow_elapsed - self.slow * SLOW_MS, self.server_errors

    def count(self, line: bytes) -> None:
        self.log_errors += bool(LOGGED_ERROR.match(line))
        if b" odoo.http.server: " not in line:
            return
        match = RESPONSE.search(line)
        if not match:
            self.unreadable += b" HTTP/" in line
            return
        status = int(match[1])
        sql = round(float(match[2]) * 1000)
        elapsed = sql + round(float(match[3]) * 1000)
        self.requests += 1
        self.client_errors += HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
        self.server_errors += status >= HTTPStatus.INTERNAL_SERVER_ERROR
        self.sql += sql
        self.elapsed += elapsed
        if elapsed > SLOW_MS:
            self.slow += 1
            self.slow_elapsed += elapsed
            self.slow_sql += sql


class LastHour(BaseModel, frozen=True):
    since: datetime
    traffic: Traffic


class Slowness(BaseModel, frozen=True):
    read_at: datetime
    since: datetime | None
    hour: Traffic
    day: Traffic
    worst_at: datetime | None = None
    worst: Traffic | None = None
    worst_seconds: int = PERIOD
    workers: int = 1
    memory_mib: int | None = None
    peak_mib: int | None = None

    def covers(self, span: timedelta) -> bool:
        return self.since is not None and self.since <= self.read_at - span

    @property
    def was_full(self) -> bool:
        seconds = max(self.worst_seconds, SHORTEST_PERIOD)
        return self.worst is not None and self.worst.elapsed >= FULL_SHARE * self.workers * seconds * 1000

    @property
    def last_hour(self) -> LastHour | None:
        return LastHour(since=max(self.since, self.read_at - HOUR), traffic=self.hour) if self.since else None


def stamped(log: bytes) -> Iterator[tuple[datetime, bytes]]:
    for line in log.splitlines():
        stamp, _, text = line.partition(b" ")
        try:
            at = datetime.fromisoformat(stamp.decode())
        except ValueError:
            continue
        if at.tzinfo:
            yield at, text


def summarize(log: bytes, now: datetime) -> Slowness:
    hour, day = Traffic(), Traffic()
    periods: dict[int, Traffic] = {}
    since: datetime | None = None
    for at, line in stamped(log):
        since = since or at
        if at <= now - DAY:
            continue
        period = periods.setdefault(int(at.timestamp()) // PERIOD * PERIOD, Traffic())
        for window in (day, period, *([hour] if at > now - HOUR else [])):
            window.count(line)
    found = Slowness(read_at=now, since=since, hour=hour, day=day)
    start = max(periods, key=lambda each: periods[each].severity, default=0)
    worst = periods.get(start)
    if not since or not worst or not any(worst.severity):
        return found
    opened = max(datetime.fromtimestamp(start, UTC), since, now - DAY)
    closed = min(datetime.fromtimestamp(start + PERIOD, UTC), now)
    return found.model_copy(update={"worst_at": opened, "worst": worst, "worst_seconds": round((closed - opened).total_seconds())})


def read_log(web: Container, seconds: float = LOG_SECONDS) -> bytes:
    log = bytearray()
    with closing(web.logs(tail=MAX_LINES, timestamps=True, stream=True, follow=False)) as stream:
        deadline = monotonic() + seconds
        timeout = Timer(seconds, stream.close)
        timeout.start()
        try:
            for block in stream:
                log.extend(block)
                if len(log) > MAX_BYTES:
                    del log[:-MAX_BYTES]
        finally:
            timeout.cancel()
    if monotonic() >= deadline:
        reason = "The website's log took too long to read."
        raise ContainerHostError(reason)
    return bytes(log)


def read_slowness(host: ContainerHost, name: str) -> Slowness:
    web = host.client.containers.get(name)
    found = summarize(read_log(web), datetime.now(UTC))
    current, peak = host.observe_memory(name) or (None, None)
    return found.model_copy(update={"workers": serving_workers(web), "memory_mib": current, "peak_mib": peak})
