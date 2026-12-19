import os
from collections.abc import Generator, Iterator
from contextlib import ExitStack

import pytest

from tests.backup_fixture import MANAGED_BED
from tests.bed import odoo_exec, reset_worker_restart_budget, resolve_bed_clients
from tests.website_builds import prepare_websites

collect_ignore: list[str] = []
managed_bed = os.getenv(MANAGED_BED) == "1"
if not managed_bed:
    if not os.getenv("LAUNCHPLANE_PEOPLE_PROOF"):
        collect_ignore.append("test_bed_people.py")
    if not os.getenv("LAUNCHPLANE_ODOO_URL"):
        collect_ignore.append("test_odoo_running.py")


def pytest_configure(config: pytest.Config) -> None:
    if (os.getenv("LAUNCHPLANE_URL") or "").startswith("http://lp-tb"):
        clients = ExitStack()
        config.add_cleanup(clients.close)
        clients.enter_context(resolve_bed_clients())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report() -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    report = yield
    if managed_bed and report.skipped:
        report.outcome = "failed"
        report.longrepr = f"Required tests could not be collected on the managed bed: {report.longreprtext}"
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if managed_bed and report.skipped:
        reason = str(call.excinfo.value) if call.excinfo else None
        optional = any(
            mark.args == (True,) and mark.kwargs.get("optional_bed_fixture") and mark.kwargs.get("reason") == reason
            for mark in item.iter_markers("skipif")
        )
        if not optional:
            report.outcome = "failed"
            report.longrepr = f"Required test did not run on the managed bed: {report.longreprtext}"
    return report


@pytest.fixture(autouse=True)
def taken_up_again_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("launchplane.worker.SECONDS_BEFORE_TAKING_UP_AGAIN", 0)


@pytest.fixture(autouse=True)
def fresh_executor_restart_budget() -> Iterator[None]:
    yield
    reset_worker_restart_budget()


@pytest.fixture(scope="module")
def storage_worker() -> None:
    dataset = odoo_exec("worker", "printenv", "LAUNCHPLANE_STORAGE_DATASET").strip()
    assert dataset, "Use an assigned Odoo bed with delegated scratch storage."


@pytest.fixture(scope="session")
def website_builds() -> None:
    prepare_websites()
