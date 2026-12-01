import os
from collections.abc import Iterator

import pytest

from launchplane.record import Gate, Record
from tests.bed import odoo_exec, reset_worker_restart_budget
from tests.given_secrets import GivenSecrets
from tests.pretend_record import PretendRecord
from tests.website_builds import prepare_websites

collect_ignore: list[str] = []
if not os.getenv("LAUNCHPLANE_PEOPLE_PROOF"):
    collect_ignore.append("test_bed_people.py")
if not os.getenv("LAUNCHPLANE_ODOO_URL"):
    collect_ignore.append("test_odoo_running.py")


# The secrets the record's gate knows. A test changes what is seen to say what containers hold at that moment.
@pytest.fixture
def secrets() -> GivenSecrets:
    return GivenSecrets()


@pytest.fixture
def record(secrets: GivenSecrets) -> Record:
    return PretendRecord(gate=Gate(secrets))


# A request left open is taken up again after a while. No test waits for that while.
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
