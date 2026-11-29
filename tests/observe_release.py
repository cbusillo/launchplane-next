"""Read the visitor interval for one release from the serving proxy's access log."""

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from launchplane.instance import BACK_SOON
from launchplane.proxy import FROM_ROUTES_FILE, instance_url


def access_records(log: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("{"):
            entry = json.loads(line)
            if "DownstreamStatus" in entry:
                records.append(entry)
    return records


def finished_at(record: dict[str, Any]) -> float:
    return datetime.fromisoformat(record["StartUTC"]).timestamp() + record["Duration"] / 1_000_000_000


def outage(records: Iterable[dict[str, Any]], address: str, generation: str, target: str) -> float:
    routed = [
        row
        for row in records
        if row.get("RouterName") == address + FROM_ROUTES_FILE and row.get("ServiceName") == generation + FROM_ROUTES_FILE
    ]
    down = [finished_at(row) for row in routed if row["DownstreamStatus"] == 503 and row["ServiceURL"] == instance_url(BACK_SOON)]
    up = [finished_at(row) for row in routed if row["DownstreamStatus"] == 200 and row["ServiceURL"] == target]
    if not down or not up or min(up) <= min(down):
        raise ValueError("The proxy did not record both ends of this release's visitor outage.")
    return min(up) - min(down)
