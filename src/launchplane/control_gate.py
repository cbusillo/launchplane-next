import subprocess
import sys
from pathlib import Path

from launchplane.control_release import ADDRESS, ROOT, route_file, route_text, web_name
from launchplane.docker_answers import CommandResult, ContainerHostError
from launchplane.gate import Answer, Gate
from launchplane.instance import Verdict


class ControlGateHost:
    @staticmethod
    def run_in(container: str, command: list[str]) -> CommandResult:
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
        except (OSError, subprocess.SubprocessError) as error:
            raise ContainerHostError(f"The {container} route gate could not confirm its command.") from error
        return CommandResult(result.returncode, result.stdout + result.stderr)


def gate() -> Gate:
    return Gate(ControlGateHost(), ADDRESS, ROOT / "gate")


def bootstrap(generation: str) -> None:
    if Path(route_file()).exists() or any((ROOT / "gate" / "gate").iterdir()):
        raise RuntimeError("A control gate already exists; bootstrap cannot switch it.")
    name = web_name(generation)
    answer = gate().switch(ADDRESS, generation, 1, name, route_text(name, generation, 1), route_file())
    if answer != Answer(Verdict.COMMITTED, name):
        raise RuntimeError("The initial control route could not be installed.")


if __name__ == "__main__":
    bootstrap(sys.argv[1])
