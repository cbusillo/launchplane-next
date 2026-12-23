import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

RUNTIME = {".env", "offline-backups", "private", "tls", "executor-tls"}


def files(root: Path) -> set[Path]:
    return {
        item.relative_to(root)
        for path in root.iterdir()
        if path.name not in RUNTIME
        for item in ([path] if not path.is_dir() else path.rglob("*"))
        if item.is_file()
    }


def replace(source: Path, target: Path) -> None:
    expected = files(source)
    stale = files(target) - expected
    for path in sorted(expected):
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.release")
        shutil.copy2(source / path, temporary)
        temporary.replace(destination)
    for path in stale:
        (target / path).unlink(missing_ok=True)


def prune(backups: Path) -> None:
    completed = sorted(
        (result for result in backups.glob("upgrade-*/production-result") if result.with_name("control.zip").is_file()),
        key=lambda receipt: receipt.stat().st_mtime_ns,
        reverse=True,
    )
    for result in completed[3:]:
        for path in result.parent.iterdir():
            if path == result:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


def healthy_images(backups: Path) -> list[str]:
    receipts = sorted(backups.glob("upgrade-*/production-result"), key=lambda path: path.stat().st_mtime_ns, reverse=True)
    images: dict[str, None] = {}
    for receipt in receipts:
        if match := re.match(r"launchplane production released .* image=(sha256:[0-9a-f]{64}) ", receipt.read_text()):
            images[match[1]] = None
            if len(images) == 2:
                break
    return list(images)


def check_ports() -> None:
    ports = json.load(sys.stdin)["services"]["odoo"]["ports"]
    expected = {(8069, "8701", "127.0.0.1"), (8072, "8702", "127.0.0.1")}
    if {(port["target"], port["published"], port.get("host_ip")) for port in ports} != expected or len(ports) != len(expected):
        raise SystemExit("The production web and WebSocket ports must match the door's loopback routes.")


def installed_web() -> str:
    docker = shutil.which("docker")
    if docker is None:
        raise SystemExit("Docker is unavailable.")
    names = subprocess.check_output([docker, "compose", "ps", "-aq", "odoo"], text=True).split()  # noqa: S603
    service = '{{if eq (index .Config.Labels "com.docker.compose.oneoff") "False"}}{{.Id}}{{end}}'
    if names:
        command = [docker, "inspect", "--format", service, *names]
        names = subprocess.check_output(command, text=True).split()  # noqa: S603
    if len(names) != 1:
        raise SystemExit("Cannot identify one installed Odoo service container. Check the control installation.")
    return names[0]


def main() -> None:
    match sys.argv[1:]:
        case ["installed-web"]:
            sys.stdout.write(installed_web() + "\n")
        case ["replace", source, target]:
            replace(Path(source), Path(target))
        case ["prune", backups]:
            prune(Path(backups))
        case ["healthy-images", backups]:
            sys.stdout.write(" ".join(healthy_images(Path(backups))) + "\n")
        case ["check-ports"]:
            check_ports()
        case _:
            raise SystemExit("Supply installed-web, replace SOURCE TARGET, prune BACKUPS, healthy-images BACKUPS, or check-ports.")


if __name__ == "__main__":
    main()
