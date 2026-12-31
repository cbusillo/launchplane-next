"""Ends a release's driver the first time the server is seen at the named point. Unless told "goes-on", it stays ended.

Told "door-gone", it stops the sign-in door instead."""

import json
import subprocess
import sys
import time
from pathlib import Path

PRIVATE = Path("/opt/launchplane-odoo/deploy/odoo/private")
SAVED = PRIVATE / "control-release.json"
ROUTE = "/etc/traefik/launchplane/routes/production.launchplane.test.yml"
DRIVER = "launchplane-control-move"


def names(*filters: str) -> list[str]:
    options = [word for each in filters for word in ("--filter", each)]
    command = ["/usr/bin/docker", "ps", "-a", "--format", "{{.Names}}", *options]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.split()  # noqa: S603


def is_open_for(web: list[str]) -> bool:
    read = ["/usr/bin/docker", "exec", "launchplane-proxy", "cat", ROUTE]
    route = subprocess.run(read, capture_output=True, text=True, check=False)  # noqa: S603
    return any(f"http://{name}:" in route.stdout for name in web) and not (PRIVATE / "release-status/closed").exists()


def is_at(point: str) -> bool:
    if not SAVED.exists():
        return False
    saved = json.loads(SAVED.read_text())
    if point == "proxy":
        return "launchplane-proxy-before" in names("name=launchplane-proxy")
    made = names(f"label=launchplane.generation={saved['generation']}", "label=launchplane.part=web", "status=running")
    if point == "opened":
        return is_open_for(made)
    if point != "later":
        return bool(made)
    # The earlier build's background parts go first, so none of either build's may be left here.
    return bool(made) and f"{saved['original']['container']}-background-service" not in names("label=launchplane.instance")


def main() -> None:
    deadline = time.monotonic() + 900
    while not is_at(sys.argv[1]):
        if time.monotonic() > deadline:
            sys.exit("The release never got there.")
        time.sleep(0.05)
    if sys.argv[2:] == ["door-gone"]:
        subprocess.run(["/usr/bin/docker", "stop", "launchplane-odoo-door-1"], check=True)
        return
    goes_on = sys.argv[2:] == ["goes-on"]
    subprocess.run(["/usr/bin/docker", "kill", DRIVER], check=goes_on)  # noqa: S603
    if not goes_on:
        subprocess.run(["/usr/bin/systemctl", "stop", f"{DRIVER}.service"], check=True)  # noqa: S603


if __name__ == "__main__":
    main()
