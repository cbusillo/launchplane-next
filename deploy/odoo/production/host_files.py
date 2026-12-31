import json
import shutil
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


def check_ports() -> None:
    ports = json.load(sys.stdin)["services"]["odoo"]["ports"]
    expected = {(8069, "8701", "127.0.0.1"), (8072, "8702", "127.0.0.1")}
    if {(port["target"], port["published"], port.get("host_ip")) for port in ports} != expected or len(ports) != len(expected):
        raise SystemExit("The production web and WebSocket ports must match the door's loopback routes.")


def main() -> None:
    match sys.argv[1:]:
        case ["replace", source, target]:
            replace(Path(source), Path(target))
        case ["check-ports"]:
            check_ports()
        case _:
            raise SystemExit("Supply replace SOURCE TARGET, or check-ports.")


if __name__ == "__main__":
    main()
