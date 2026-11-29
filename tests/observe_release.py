"""Sample one request's visitor outage from the scratch host."""

import http.client
import json
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

type Route = tuple[str, str]
type Sample = tuple[float, int, Route, Route]


def installed(route: Path, address: str) -> Route:
    stamp, body = route.read_bytes().split(b"\n", 1)
    target = json.loads(body)["http"]["services"][address]["loadBalancer"]["servers"][0]["url"]
    return stamp.decode().split()[1], target


def visits(address: str, route: Path) -> Iterator[Sample]:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        before = installed(route, address)
        connection = http.client.HTTPConnection("127.0.0.1", timeout=10)
        try:
            connection.request("GET", "/web/login", headers={"Host": address})
            response = connection.getresponse()
            response.read()
            yield time.monotonic(), response.status, before, installed(route, address)
        finally:
            connection.close()
        time.sleep(0.05)


def outage(samples: Iterable[Sample], generation: str, maintenance: str) -> tuple[float, str]:
    first = previous = None
    for now, status, before, after in samples:
        if first is None and status == 503 and after == (generation, maintenance):
            assert previous == 200 and (before == after or before[1] != maintenance), (
                "Missed the release's first maintenance response."
            )
            first = now
        elif first is not None:
            assert after[0] == generation, "Another request took the route during the measured outage."
            if status == 200:
                assert after[1] != maintenance and before[0] == generation
                return now - first, after[1]
        previous = status
    raise TimeoutError(f"No complete visitor outage for generation {generation}.")


if __name__ == "__main__":
    address, filename, owner, back_soon = sys.argv[1:]
    print(json.dumps(outage(visits(address, Path(filename)), owner, back_soon)))  # noqa: T201
