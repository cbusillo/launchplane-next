import json
import re
import sys
from hashlib import sha256
from ipaddress import IPv4Address
from pathlib import Path
from typing import Final, TypedDict
from urllib.parse import urlsplit

SETTINGS_ERRORS = (KeyError, TypeError, ValueError, AttributeError)
TCP_PORTS: Final = range(1, 2**16)
# The host operator sets these in the installed .env. A release never chooses the control data mounts itself.
INSTALLED = ("LAUNCHPLANE_CONTROL_DATASET", "LAUNCHPLANE_CONTROL_DATA_COMPOSE")


class Settings(TypedDict):
    web_base_url: str
    proxy_address: str
    admin_login: str
    admin_name: str
    authentik: dict[str, str]


def https_host(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host or f"https://{host}" != url or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
        raise ValueError("Supply a canonical HTTPS origin with a DNS name and no path or port.")
    return host


def read_settings(raw: str) -> Settings:
    values: Settings = json.loads(raw)
    authentik = values["authentik"]
    https_host(values["web_base_url"])
    https_host(authentik["base_url"])
    IPv4Address(values["proxy_address"])
    if not values["admin_name"].strip() or not re.fullmatch(r"[^\s@]+@[^\s@]+", values["admin_login"]):
        raise ValueError("Supply the name and verified email of the production administrator.")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", authentik["client_id"]):
        raise ValueError("Supply the production Authentik application's client ID.")
    if not re.fullmatch(r"[a-z0-9_-]+", authentik["application_slug"]):
        raise ValueError("Supply the production Authentik application's slug.")
    return {
        "web_base_url": values["web_base_url"],
        "proxy_address": values["proxy_address"],
        "admin_login": values["admin_login"].lower(),
        "admin_name": values["admin_name"],
        "authentik": {
            "base_url": authentik["base_url"],
            "client_id": authentik["client_id"],
            "application_slug": authentik["application_slug"],
        },
    }


def require_unchanged(settings: Settings) -> None:
    try:
        installed = read_settings(Path("private/production-sign-in.json").read_text())
    except (OSError, *SETTINGS_ERRORS):
        raise SystemExit("Production recovery needs its recorded sign-in settings.") from None
    if settings != installed:
        raise SystemExit("Production recovery cannot change settings. Use the verified release path.")


def write_file(path: Path, content: str) -> None:
    if path.is_file() and path.read_text() == content:
        return
    temporary = path.with_suffix(".new")
    temporary.write_text(content)
    temporary.replace(path)


def legacy_revision_response(nginx: str, revision: str) -> str:
    reply = 'if ($arg_revision = 1) { return 200 "@REVISION@"; }\n        return 200 "No release needs attention.";'
    return nginx.replace("@REVISION_RESPONSE@", reply).replace("@REVISION@", revision)


def refresh_release_status(installed: Path, template: Path, revision: str) -> str:
    location = re.compile(r"^ {4}location = /launchplane/release-status \{\n.*?^ {4}}$", re.MULTILINE | re.DOTALL)
    current = installed.read_text()
    old = location.findall(current)
    new = location.findall(template.read_text())
    if len(old) != 1 or len(new) != 1:
        raise SystemExit("Could not find one release status location in each production door configuration.")
    return location.sub(lambda _: legacy_revision_response(new[0], revision), current)


def door_template(settings: Settings) -> str:
    nginx = Path("production/door.conf").read_text()
    return nginx.replace("@SITE@", https_host(settings["web_base_url"])).replace("@PROXY@", settings["proxy_address"])


def prepare(settings: Settings, revision: str, image: str, watch_slot: str = "") -> None:
    current = Path(".env")
    if current.is_file() and "production/adopted.yaml" in current.read_text():
        reason = "This control site was adopted. Release it with production/control-move."
        raise SystemExit(reason)
    origin = settings["web_base_url"]
    nginx = legacy_revision_response(door_template(settings), revision)
    write_file(Path("private/production-sign-in.json"), json.dumps(settings))
    variables = {
        "COMPOSE_FILE": "compose.yaml:production/compose.yaml",
        "LAUNCHPLANE_BUILD_TARGET": "production",
        "LAUNCHPLANE_PRODUCTION_REVISION": revision,
        "LAUNCHPLANE_PUBLIC_ORIGIN": origin,
        "LAUNCHPLANE_DEFAULT_HOST": "",
        "LAUNCHPLANE_ODOO_IMAGE": image,
        "ODOO_LISTEN_ADDRESS": "127.0.0.1",
    }
    nginx = configure_watch(watch_slot, variables, nginx) if watch_slot else render_ports(nginx, 0)
    variables["LAUNCHPLANE_DOOR_CONFIG"] = sha256(nginx.encode()).hexdigest()
    write_file(Path("private/production-door.conf"), nginx)
    if current.is_file():
        for line in current.read_text().splitlines():
            key, _, value = line.partition("=")
            if key in INSTALLED:
                variables[key] = value
    write_file(current, "".join(f"{key}={value}\n" for key, value in variables.items()))


def configure_watch(slot: str, variables: dict[str, str], nginx: str) -> str:
    if slot not in {"1", "2"}:
        raise ValueError("Supply watch slot 1 or 2.")
    base = int(slot) * 10000
    variables.update(
        COMPOSE_PROJECT_NAME=f"launchplane-watch-{slot}",
        LAUNCHPLANE_WATCH_BRIDGE=f"lp-watch-{slot}",
        LAUNCHPLANE_WATCH_WEB_PORT=str(base + 8701),
        LAUNCHPLANE_WATCH_SOCKET_PORT=str(base + 8702),
    )
    variables["COMPOSE_FILE"] += ":production/watch.yaml"
    return render_ports(nginx, base)


def render_ports(nginx: str, base: int) -> str:
    address = "127.0.0.1:" if base else ""
    ports = {
        "@LISTEN@": f"{address}{base + 8780}",
        "@SEATS@": f"{address}{base + 8781}",
        "@WEB@": str(base + 8701),
        "@SOCKET@": str(base + 8702),
    }
    for name, listener in ports.items():
        nginx = nginx.replace(name, listener)
    return nginx


def render_control_door(installed_settings: Path, proxy_port: int) -> str:
    if proxy_port not in TCP_PORTS:
        reason = "Supply the installed loopback HTTPS port."
        raise ValueError(reason)
    settings = read_settings(installed_settings.read_text())
    upstream = f"https://127.0.0.1:{proxy_port}"
    revision = 'if ($arg_revision != 1) { return 200 "No release needs attention."; }' + f"\n        proxy_pass {upstream};"
    return (
        render_ports(door_template(settings), 0)
        .replace("@REVISION_RESPONSE@", revision)
        .replace("http://127.0.0.1:8701", upstream)
        .replace("http://127.0.0.1:8702", upstream)
    )


if __name__ == "__main__":
    if sys.argv[1] == "--refresh-release-status":
        sys.stdout.write(refresh_release_status(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]))
        sys.exit()
    if sys.argv[1] == "--render-control-door":
        match sys.argv[2:]:
            case [settings_file, port]:
                try:
                    sys.stdout.write(render_control_door(Path(settings_file), int(port)))
                except (OSError, *SETTINGS_ERRORS) as error:
                    sys.exit(f"Could not render the control sign-in door: {error}")
            case _:
                sys.exit("Supply the installed sign-in file and loopback HTTPS port.")
        sys.exit()
    try:
        requested_settings = read_settings(sys.argv[1])
        if sys.argv[2:] == ["--check-installed"]:
            require_unchanged(requested_settings)
        else:
            prepare(requested_settings, *sys.argv[2:])
    except SETTINGS_ERRORS:
        sys.exit("Supply HTTPS origins, Authentik client ID and app slug, proxy IPv4 and administrator.")
