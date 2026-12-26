"""Aggregate a site's completed requests and container use without keeping the log."""

import re
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from threading import Timer
from time import monotonic
from typing import Final

from docker.models.containers import Container
from pydantic import BaseModel

from launchplane.docker_sizing import CpuSample, configured_limit
from launchplane.sizing import MIB

INTERVAL: Final = 300
STEP: Final = 30
MAX_LINES: Final = 20_000
MAX_BYTES: Final = 8 * MIB
LOG_SECONDS: Final = 5
SLOW_MS: Final = 2000
# Parse only the numeric suffix. The other end can contain a session identifier and private request data.
RESPONSE: Final = re.compile(rb' HTTP/[0-9.?]+" ([1-5][0-9]{2}) (?:[0-9]+|stream|-) [0-9]+ ([0-9.]+) ([0-9.]+) (?:ro|rw|ro->rw|-)$')


class IncompleteReadingError(ValueError):
    """No reliable figure for this interval."""


class Traffic(BaseModel):
    requests: int = 0
    client_errors: int = 0
    server_errors: int = 0
    log_errors: int = 0
    elapsed: int = 0
    sql: int = 0
    slow: int = 0
    slow_elapsed: int = 0
    slow_sql: int = 0

    @property
    def average(self) -> int:
        return round(self.elapsed / self.requests) if self.requests else 0

    @property
    def severity(self) -> tuple[int, ...]:
        return self.slow_elapsed - self.slow * SLOW_MS, self.server_errors, self.log_errors, self.average


def traffic(log: bytes) -> Traffic:
    totals = Traffic()
    lines = log.splitlines()
    if len(lines) > MAX_LINES:
        raise IncompleteReadingError
    for line in lines:
        if re.search(rb"^\d{4}-\d\d-\d\d \S+ \d+ (ERROR|CRITICAL) ", line):
            totals.log_errors += 1
        if b" odoo.http.server: " not in line:
            continue
        match = RESPONSE.search(line)
        if not match:
            if b" HTTP/" in line:
                raise IncompleteReadingError
            continue
        status = int(match[1])
        sql = round(float(match[2]) * 1000)
        elapsed = sql + round(float(match[3]) * 1000)
        totals.requests += 1
        totals.client_errors += HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
        totals.server_errors += status >= HTTPStatus.INTERNAL_SERVER_ERROR
        totals.sql += sql
        totals.elapsed += elapsed
        if elapsed > SLOW_MS:
            totals.slow += 1
            totals.slow_elapsed += elapsed
            totals.slow_sql += sql
    return totals


@dataclass(frozen=True)
class Reading:
    identity: tuple[str, str]
    at: datetime
    cpu: int
    memory: int
    limit: int


class Memory(BaseModel):
    usage: int
    limit: int
    stats: dict[str, int]


class Stats(BaseModel):
    read: datetime
    cpu_stats: CpuSample
    memory_stats: Memory


def sample(container: Container) -> Reading:
    usage = Stats.model_validate(container.stats(stream=False, one_shot=True))
    memory = usage.memory_stats
    inactive = memory.stats.get("inactive_file", memory.stats.get("total_inactive_file", 0))
    cap = configured_limit(container).memory
    identity = container.id
    if not identity or not isinstance(usage.cpu_stats.cpu_usage.get("total_usage"), int):
        raise IncompleteReadingError
    return Reading(
        (identity, str(container.attrs["State"]["StartedAt"])),
        usage.read,
        usage.cpu_stats.used,
        max(0, memory.usage - inactive),
        cap if cap and memory.limit == cap else 0,
    )


class Load(BaseModel):
    cores: float
    peak: int
    limit: int

    @classmethod
    def during(cls, samples: list[Reading]) -> Load:
        first, last = samples[0], samples[-1]
        elapsed = (last.at - first.at).total_seconds()
        if abs(elapsed - INTERVAL) >= STEP or last.cpu < first.cpu or any(item.identity != first.identity for item in samples):
            raise IncompleteReadingError
        return cls(cores=round((last.cpu - first.cpu) / 1e9 / elapsed, 2), peak=max(s.memory for s in samples), limit=last.limit)

    def description(self) -> str:
        limit = f"/{round(self.limit / MIB)}" if self.limit else ""
        return f"{self.cores:g} CPU · {round(self.peak / MIB)}{limit} MiB"


class Performance(BaseModel):
    traffic: Traffic | None
    parts: dict[str, Load]

    @classmethod
    def measure(cls, samples: list[dict[str, Reading]], requests: Traffic | None) -> Performance:
        if len(samples) != INTERVAL // STEP + 1 or any(row.keys() != samples[0].keys() for row in samples):
            raise IncompleteReadingError
        return cls(traffic=requests, parts={name: Load.during([row[name] for row in samples]) for name in samples[0]})

    @property
    def severity(self) -> tuple[int, ...]:
        return self.traffic.severity if self.traffic else (0, 0, 0, 0)


def read_period(web: Container, start: int, samples: list[dict[str, Reading]], *, odoo: bool) -> Performance:
    requests = None
    if odoo:
        # Docker applies tail before until. Newer lines could silently displace the entire interval.
        with closing(web.logs(since=start, until=start + INTERVAL, stream=True, follow=False)) as stream:
            deadline = monotonic() + LOG_SECONDS
            timeout = Timer(LOG_SECONDS, stream.close)
            timeout.start()
            log = bytearray()
            try:
                for block in stream:
                    if len(log) + len(block) > MAX_BYTES:
                        raise IncompleteReadingError
                    log.extend(block)
                if monotonic() >= deadline:
                    raise IncompleteReadingError
            finally:
                timeout.cancel()
            requests = traffic(bytes(log))
    return Performance.measure(samples, requests)
