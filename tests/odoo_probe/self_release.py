import os
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Any

from .holds import pause, replace


class BackupStream:
    def __init__(self, stream: Any) -> None:  # noqa: ANN401
        self.stream = stream

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.stream, name)

    def write(self, data: bytes) -> int:
        written = self.stream.write(data)
        if written:
            self.stream.flush()
            pause("self-backup-writing", "control")
        return written


def install() -> None:
    control = import_module("odoo.addons.launchplane.self_move")
    gate_host = import_module("launchplane.control_gate").ControlGateHost
    dump = control.db.dump
    snapshot = control.snapshot
    publish = control.publish_backup
    switch = control.switch
    move = control.move_control
    run_in = gate_host.run_in

    @wraps(dump)
    def write(database: str, stream: Any, **options: Any) -> Any:  # noqa: ANN401
        return dump(database, BackupStream(stream), **options)

    @wraps(snapshot)
    def before_backup(*args: Any) -> Any:  # noqa: ANN401
        pause("self-before-backup", "control")
        return snapshot(*args)

    @wraps(publish)
    def publish_backup(*args: Any) -> Any:  # noqa: ANN401
        result = publish(*args)
        pause("self-backup-published", "control")
        return result

    @wraps(switch)
    def switch_checked(*args: Any) -> Any:  # noqa: ANN401
        pause("self-before-switch", "control")
        return switch(*args)

    @wraps(move)
    def finish(*args: Any) -> Any:  # noqa: ANN401
        result = move(*args)
        pause("self-before-result", "control")
        return result

    def gate_command(container: str, command: list[str]) -> Any:  # noqa: ANN401
        if command[9:10] == ["switch"]:
            path = Path(__file__).parent / "bin"
            command = ["env", f"PATH={path}:{os.environ['PATH']}", *command]
        return run_in(container, command)

    control.db.dump = write
    replace(control, "snapshot", before_backup)
    replace(control, "publish_backup", publish_backup)
    replace(control, "switch", switch_checked)
    replace(control, "move_control", finish)
    gate_host.run_in = staticmethod(gate_command)
