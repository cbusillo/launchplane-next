import json
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from http.client import IncompleteRead
from io import StringIO
from pathlib import Path
from subprocess import PIPE, Popen, TimeoutExpired
from threading import Barrier
from unittest.mock import Mock

import pytest

from tests import backup_fixture, bed_host, nightly_beds, test_bed_copy
from tests.backup_fixture import Bed
from tests.bed_booking import run_while_booked
from tests.bed_host import Guest
from tests.nightly_beds import (
    Allocation,
    Booking,
    Group,
    historical_durations,
    longest_first,
    qualification_groups,
    read_group_plan,
    run_queue,
)
from tests.nightly_results import FullCollection, group_plan_file


def test_marked_scenario_has_its_own_group_and_other_cases_keep_their_order() -> None:
    module = "tests/test_example.py"
    before, isolated, after = (f"{module}::test_{name}" for name in ("before", "isolated", "after"))
    items = [
        Mock(spec=pytest.Item, nodeid=case, iter_markers=Mock(return_value=[]), get_closest_marker=Mock(return_value=marker))
        for case, marker in ((before, None), (isolated, True), (after, None))
    ]
    collection = FullCollection()
    collection.pytest_collection_finish(Mock(spec=pytest.Session, items=items))
    assert collection.groups == {module: [before, after], isolated: [isolated]}


def test_group_plan_rejects_replacing_a_collected_case_with_a_duplicate(tmp_path: Path) -> None:
    collection = tmp_path / "collection.json"
    group_plan_file(collection).write_text('{"g1":["first"],"g2":["first"]}')
    with pytest.raises(ValueError, match="every independently collected case"):
        read_group_plan({"first": [], "second": []}, collection)


@pytest.mark.parametrize(
    ("request_read", "worker_read", "expected"),
    [
        ((200, {"events": [{"did": "sent the route change"}]}), "worker line", '"did": "sent the route change"'),
        (TimeoutError(), "worker line", "TimeoutError"),
        (IncompleteRead(b""), TimeoutExpired("read worker logs", 10, output=b"worker line"), "IncompleteRead"),
    ],
)
def test_copy_resume_timeout_preserves_worker_and_request_evidence(
    monkeypatch: pytest.MonkeyPatch, request_read: object, worker_read: str | TimeoutExpired, expected: str
) -> None:
    ask = Mock(side_effect=[(202, {"id": 41}), request_read])
    timeout = AssertionError("the bed did not reach the hold")
    worker = Mock(side_effect=[worker_read])
    monkeypatch.setattr(test_bed_copy, "ask", ask)
    monkeypatch.setattr(test_bed_copy, "armed_for_address", Mock(return_value=nullcontext()))
    monkeypatch.setattr(test_bed_copy, "reached", Mock(side_effect=timeout))
    monkeypatch.setattr(test_bed_copy, "executor_container", Mock(return_value="test-worker"))
    monkeypatch.setattr(test_bed_copy, "on_control", worker)

    with pytest.raises(AssertionError) as failed:
        test_bed_copy.test_losing_the_final_inventory_reply_rechecks_the_existing_clone()

    assert failed.value is timeout
    assert ask.call_args.args == ("/requests/41",)
    assert worker.call_args.kwargs["timeout"] > 0
    notes = "\n".join(failed.value.__notes__)
    assert "worker line" in notes
    assert expected in notes


def test_host_retires_a_failed_allocation_and_preserves_the_booking_for_another_pair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failed = Mock(spec=bed_host.Pair(300))
    failed.allocate.side_effect = RuntimeError("allocating interrupted")
    pair = bed_host.Pair(300)
    succeeding = Mock(spec=pair, control=pair.control, label=pair.label)
    succeeding.allocate.return_value = {"control": 300}
    monkeypatch.setattr(bed_host, "free_pair", Mock(return_value=300))
    monkeypatch.setattr(bed_host, "Pair", Mock(side_effect=[failed, succeeding]))
    monkeypatch.setattr(bed_host.sys, "stdin", StringIO(f"allocate\nping\nallocate\nretire {pair.control} {pair.label}\n"))
    monkeypatch.setattr(bed_host.signal, "signal", Mock())
    monkeypatch.setattr(bed_host.signal, "alarm", Mock())
    bed_host.serve()
    failed.retire.assert_called_once_with()
    succeeding.retire.assert_called_once_with()
    first, *replies = capsys.readouterr().out.splitlines()
    assert first == "booked"
    assert [json.loads(reply) for reply in replies] == [
        {"failed": "allocating interrupted"},
        {"control": 300},
        "retired",
    ]


def test_retirement_refuses_to_touch_any_guest_when_the_other_guest_lost_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    pair = bed_host.Pair(300)
    control = {"description": pair.description, "hostname": pair.hostname(300), "tags": bed_host.BED_TAG}
    scratch = control | {"description": "Another allocation", "hostname": pair.hostname(301)}
    monkeypatch.setattr(bed_host, "hosts_in_use", Mock(return_value={300, 301}))
    monkeypatch.setattr(bed_host, "datasets_in_use", Mock(return_value={pair.dataset}))
    monkeypatch.setattr(bed_host, "guest_config", Mock(side_effect=[control, scratch]))
    commands = Mock()
    monkeypatch.setattr(bed_host, "host_call", commands)
    with pytest.raises(RuntimeError, match="ownership"):
        pair.retire()
    commands.assert_not_called()


def test_an_independent_group_runs_after_a_failed_group_and_the_run_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = Mock(spec=Popen)
    lock.poll.return_value = None

    @contextmanager
    def booking(_host: str) -> Generator[Popen[str]]:
        yield lock

    monkeypatch.setattr(nightly_beds, "booking", booking)
    operations = Mock(side_effect=[{"label": "first"}, "retired", {"label": "second"}, "retired"])
    monkeypatch.setattr(nightly_beds, "exchange", operations)
    control = Guest(300, "lp-tb300", "192.0.2.1", "key")
    scratch = Guest(301, "lp-tb300-host", "192.0.2.2", "key")
    from_reply = Mock(side_effect=[Allocation("first", control, scratch), Allocation("second", control, scratch)])
    monkeypatch.setattr(nightly_beds.Allocation, "from_reply", from_reply)
    build = Mock(side_effect=["first-bed", "second-bed"])
    monkeypatch.setattr(nightly_beds, "make_bed", build)
    test = Mock(side_effect=[1, 0])
    monkeypatch.setattr(nightly_beds, "exercise_group", test)
    groups = [Group("first", ["case-1"]), Group("second", ["case-2"])]
    assert not nightly_beds.run_groups("bed-host", tmp_path / "identity", tmp_path / "run", groups)
    assert [call.args[1] for call in operations.call_args_list] == [
        "allocate",
        "retire 300 first",
        "allocate",
        "retire 300 second",
    ]
    assert [call.args[1] for call in test.call_args_list] == ["first-bed", "second-bed"]
    assert not list((tmp_path / "run").glob("group-*/connection-*"))


def test_bed_uses_the_allocator_addresses_when_dns_has_no_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control, scratch = (str(tmp_path / f"lp-{role}-tb300") for role in ("control", "scratch"))
    bed = Bed(
        "http://lp-tb300.shiny:8701",
        control,
        scratch,
        "lp-tb300-host.shiny",
        "65f587fd-40f0-4c17-a93b-5b6b4180d2c0",
        control_ip="192.0.2.10",
        scratch_ip="192.0.2.11",
    )
    shell = Mock(
        side_effect=[bed.label, "lp-tb300\n2: eth0 inet 192.0.2.10/24", bed.label, "lp-tb300-host\n2: eth0 inet 192.0.2.11/24"]
    )
    dns = Mock(return_value=[])
    monkeypatch.setattr(backup_fixture, "on_bed", shell)
    monkeypatch.setattr(backup_fixture, "bed_dns_answers", dns)
    assert Bed.from_env(bed.environment()).verify() == {"lp-tb300.shiny": "192.0.2.10", "lp-tb300-host.shiny": "192.0.2.11"}
    dns.assert_not_called()
    shell.side_effect = [bed.label, "lp-tb300\n2: eth0 inet 192.0.2.99/24"]
    with pytest.raises(ValueError, match="different IPv4 address"):
        bed.verify()


def test_the_suite_process_sends_its_own_booking_heartbeat() -> None:
    booking = [sys.executable, "-u", "-c", "import sys; print(sys.stdin.readline().strip()); sys.stdin.read()"]
    with Popen(booking, stdin=PIPE, stdout=PIPE, text=True) as lock:  # noqa: S603
        assert lock.stdin is not None and lock.stdout is not None
        command = [sys.executable, "-c", "import time; time.sleep(0.2)"]
        exit_status = run_while_booked(lock, command, heartbeat=True)
        assert exit_status == 0
        assert lock.stdout.readline().strip() == "ping"
        lock.stdin.close()


def test_queue_ranks_groups_by_the_sum_of_the_previous_case_phases(tmp_path: Path) -> None:
    timings = tmp_path / "durations.txt"
    timings.write_text("19.50s call     slow-a\n6.00s setup    slow-b\n3.00s teardown slow-a\n10.00s call quick\n")
    short = Group("short", ["quick"])
    heavy = Group("heavy", ["slow-a", "slow-b"])
    measurements = historical_durations(timings)
    assert measurements == {"slow-a": 22.5, "slow-b": 6.0, "quick": 10.0}
    assert longest_first([short, heavy], measurements) == [heavy, short]


def test_booking_failure_cancels_the_other_live_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    both_running = Barrier(2, timeout=5)
    lease = Booking(Mock(spec=Popen))
    stopped: list[str] = []

    def run(_lease: Booking, _identity: Path, _output: Path, number: int, group: Group) -> bool:
        both_running.wait()
        if number == 1:
            raise nightly_beds.BookingLost("lost the host")
        assert _lease.cancelled.wait(5)
        stopped.append(group.name)
        return False

    monkeypatch.setattr(nightly_beds, "run_one", run)
    groups = [Group("first", ["first-case"]), Group("second", ["second-case"])]
    with pytest.raises(nightly_beds.BookingLost):
        run_queue(lease, tmp_path / "identity", tmp_path, groups, workers=2)
    assert stopped == ["second"]


def test_capacity_counts_only_pairs_that_have_yet_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    between_one_and_two = bed_host.RESERVE_KIB + bed_host.PAIR_BUDGET_KIB * 3 // 2
    monkeypatch.setattr(bed_host, "available_memory", Mock(return_value=between_one_and_two))
    monkeypatch.setattr(bed_host, "guest_config", Mock(return_value={"template": 1, "tags": bed_host.TEMPLATE_TAG}))
    bed_host.ensure_capacity(1)
    with pytest.raises(bed_host.CapacityUnavailable):
        bed_host.ensure_capacity(2)


def test_waiting_for_headroom_does_not_consume_a_group_or_an_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    lease = Booking(Mock(spec=Popen))
    reply = {"label": "allocated"}
    requests = Mock(side_effect=[{"busy": "needs more available memory"}, reply])
    monkeypatch.setattr(Booking, "request", requests)
    pause = Mock()
    monkeypatch.setattr(lease.cancelled, "wait", pause)
    assert lease.allocate() == reply
    assert [call.args for call in requests.call_args_list] == [("allocate",), ("allocate",)]
    pause.assert_called_once()


def test_qualifying_batches_balance_whole_modules_and_preserve_collection_order() -> None:
    light = Group("tests/test_light.py", ["light-first", "light-second"])
    heavy = Group("tests/test_heavy.py", ["heavy"])
    medium = Group("tests/test_medium.py", ["medium"])
    disruptive = Group("tests/test_light.py::test_disruptive", ["disruptive"])
    groups = qualification_groups(
        [light, heavy, disruptive, medium],
        {"light-first": 1, "light-second": 1, "heavy": 8, "medium": 6, "disruptive": 4},
    )
    assert [group.cases for group in groups] == [
        ["heavy"],
        ["light-first", "light-second", "medium"],
        disruptive.cases,
    ]


@pytest.mark.parametrize("recorded", [None, "9.0s call ordinary\n"])
def test_qualification_keeps_new_cases_with_missing_timings(tmp_path: Path, recorded: str | None) -> None:
    ordinary = Group("tests/test_ordinary.py", ["ordinary", "new-ordinary"])
    other = Group("tests/test_other.py", ["other"])
    isolated = Group("tests/test_ordinary.py::test_new_disruptive", ["new-disruptive"])
    timings = tmp_path / "timings.txt"
    if recorded is not None:
        timings.write_text(recorded)

    collected = [ordinary, other, isolated]
    groups = qualification_groups(collected, historical_durations(timings))
    assert Counter(case for group in groups for case in group.cases) == Counter(case for group in collected for case in group.cases)
    assert isolated in groups
