import shlex
import subprocess
from collections.abc import Generator

import pytest

from tests.bed import on_scratch
from tests.test_bed_move import BUILD_A, NAME, lane_copies


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.when != "call" or not report.failed:
        return report
    try:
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
