"""Sample one request's visitor outage from the scratch host."""

import http.client
import sys
import time
from pathlib import Path


def observe(address: str, route: Path, generation: str) -> float:
    deadline = time.monotonic() + 120
    previous = first = None
    while time.monotonic() < deadline:
        before = route.read_bytes().splitlines()[0]
        connection = http.client.HTTPConnection("127.0.0.1", timeout=10)
        try:
            connection.request("GET", "/web/login", headers={"Host": address})
            response = connection.getresponse()
            response.read()
            status = response.status
            now = time.monotonic()
        finally:
            connection.close()
        after = route.read_bytes().splitlines()[0]
        owns = after.startswith(f"# {generation} ".encode())
        if first is None and owns and status == 503:
            assert previous == 200 and before == after, "Missed the request's transition into maintenance."
            first = now
        elif first is not None:
            assert owns, "Another request took the route during the measured outage."
            if status == 200:
                return now - first
        previous = status
        time.sleep(0.05)
    raise TimeoutError(f"No complete visitor outage for generation {generation} at {address}.")


if __name__ == "__main__":
    print(observe(sys.argv[1], Path(sys.argv[2]), sys.argv[3]))  # noqa: T201
