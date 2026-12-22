import os
import shlex
import subprocess
from collections.abc import Generator

import pytest

from tests.bed import on_scratch
from tests.test_bed_data_set import LISTENER, SCRATCH_DOCKER_PORT, scratch_ip
from tests.test_bed_move import BUILD_A, NAME, lane_copies


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.when != "call" or not report.failed:
        return report
    try:
        if "test_a_quiet_instance_reaches_nothing_outside" in item.nodeid:
            assigned = os.environ["LAUNCHPLANE_BED_SCRATCH_IP"]
            current = scratch_ip()
            commands = ["hostname -I", "ip -4 -o address show", "ss -lnt"]
            for address in (current, assigned):
                source = (
                    f"import socket; lookup = {(address, SCRATCH_DOCKER_PORT)!r}; "
                    "print(lookup, flush=True); socket.create_connection(lookup, timeout=4).close()"
                )
                commands.append(shlex.join(["docker", "exec", LISTENER, "python", "-c", source]) + " 2>&1 || true")
            report.sections.append(("Hosted scratch reachability after failure", on_scratch("; ".join(commands))))
            return report
        name = lane_copies()[BUILD_A]["container"]
        probe = shlex.join(
            [
                "curl",
                "-ksS",
                "--max-time",
                "35",
                "-H",
                f"Host: {NAME}",
                "-o",
                "/dev/null",
                "-w",
                "status=%{http_code} elapsed=%{time_total} remote=%{remote_ip}\n",
                "https://127.0.0.1/",
            ]
        )
        backend = shlex.join(["docker", "exec", "launchplane-proxy", "wget", "-S", "-T", "8", "-O", "/dev/null", f"http://{name}/"])
        observed = on_scratch(
            f"{probe} 2>&1 || true; {backend} 2>&1 || true; docker logs --since 2m launchplane-proxy 2>&1 | tail -20"
        )
        report.sections.append(("Hosted stopped-route post-failure probe", observed))
    except (OSError, KeyError, subprocess.SubprocessError) as error:
        report.sections.append(("Hosted stopped-route post-failure probe", str(error)))
    return report
