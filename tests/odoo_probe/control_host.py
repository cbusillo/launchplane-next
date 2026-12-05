import importlib.util
import os
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .holds import pause, replace
else:
    from holds import pause, replace


def held(call: Callable[..., Any], before: str = "", after: str = "") -> Callable[..., Any]:
    @wraps(call)
    def invoke(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if before:
            pause(before, "control")
        result = call(*args, **kwargs)
        if after:
            pause(after, "control")
        return result

    return invoke


def main() -> None:
    deploy = Path(__file__).resolve().parents[2] / "deploy" / "odoo"
    spec = importlib.util.spec_from_file_location("control_host", deploy / "self" / "host.py")
    if spec is None:
        raise ImportError("The installed control-host driver is missing.")
    loader = spec.loader
    if loader is None:
        raise ImportError("The installed control-host driver has no loader.")
    host = importlib.util.module_from_spec(spec)
    loader.exec_module(host)
    ensure = host.ensure_slot
    docker = host.docker

    def ensure_slot(role: str, slot: str, build: str) -> str:
        starting = "lp-" + role + "-" + slot.replace("-", "") not in host.containers(role, running=True)
        name = ensure(role, slot, build)
        if starting:
            pause("self-new-worker" if role == "worker" else "self-private-web-created", "control")
        return name

    def invoke_docker(*args: str, **kwargs: str) -> str:
        if args[:3] == ("stop", "-t", "3") and args[-1].startswith("lp-web-"):
            return held(docker, "self-before-web-retire", "self-after-web-retire")(*args, **kwargs)
        return docker(*args, **kwargs)

    replace(host, "verify", held(host.verify, "self-before-restore", "self-restored"))
    replace(host, "write_result", held(host.write_result, "self-before-verification-receipt", "self-verification-published"))
    replace(host, "stop_old_worker", held(host.stop_old_worker, "self-before-worker-stop", "self-no-worker"))
    replace(host, "ensure_slot", ensure_slot)
    replace(host, "docker", invoke_docker)
    host.main()


if __name__ == "__main__":
    if not os.environ.get("LAUNCHPLANE_PROOF_HOLDS"):
        raise SystemExit("Set the watch directory for the disposable control-host probe.")
    main()
