import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.client import IncompleteRead
from ipaddress import IPv4Interface, ip_address, ip_network
from pathlib import Path
from subprocess import PIPE, Popen, TimeoutExpired
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from launchplane.guest_backup import GuestTask
from tests import backup_fixture, bed, bed_host, nightly_beds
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
    run_queue,
)
from tests.nightly_results import FullCollection, case_start_file, group_plan_file, has_case_started, read_group_plan
from tests.release_evidence import GitHubHalf


def test_marked_scenario_has_its_own_group_and_other_cases_keep_their_order() -> None:
    module = "tests/test_example.py"
    before, isolated, first, second, free, after = (
        f"{module}::test_{name}" for name in ("before", "isolated", "first", "second", "free", "after")
    )
    alone, shared = pytest.mark.isolated_bed.mark, pytest.mark.isolated_bed(shared_as="a_story").mark
    independent = pytest.mark.independent.mark
    marked = ((before, None), (isolated, alone), (first, shared), (second, shared), (free, independent), (after, None))

    def collected(case: str, mark: pytest.Mark | None) -> Mock:
        item = Mock(spec=pytest.Item, nodeid=case, iter_markers=Mock(return_value=[]))

        def closest(name: str) -> pytest.Mark | None:
            return mark if mark and mark.name == name else None

        item.get_closest_marker.side_effect = closest
        return item

    items = [collected(case, mark) for case, mark in marked]
    collection = FullCollection()
    collection.pytest_collection_finish(Mock(spec=pytest.Session, items=items))
    assert list(collection.groups.values()) == [[before, after], [isolated], [first, second], [free]]
    assert [name for name in collection.groups if "::" in name] == [isolated, f"{module}::a_story"]


def test_group_plan_rejects_replacing_a_collected_case_with_a_duplicate(tmp_path: Path) -> None:
    collection = tmp_path / "collection.json"
    group_plan_file(collection).write_text('{"g1":["first"],"g2":["first"]}')
    with pytest.raises(ValueError, match="every independently collected case"):
        read_group_plan({"first": [], "second": []}, collection)


@pytest.mark.parametrize(
    ("request_read", "worker_read", "expected"),
    [
        (
            (
                200,
                {
                    "id": 41,
                    "stands": "working",
                    "asked_at": "2026-01-01T00:00:00Z",
                    "events": [{"at": "2026-01-01T00:00:02Z", "attempt": 1, "did": "sent the route change"}],
                },
            ),
            "worker line",
            "+2.00s attempt 1: sent the route change",
        ),
        (TimeoutError(), "worker line", "TimeoutError"),
        (
            IncompleteRead(b""),
            TimeoutExpired("read worker logs", 10, output=b"worker line disposable-test-bearer"),
            "IncompleteRead",
        ),
    ],
)
def test_checkpoint_timeout_preserves_worker_and_request_evidence(
    monkeypatch: pytest.MonkeyPatch, request_read: object, worker_read: str | TimeoutExpired, expected: str
) -> None:
    ask = Mock(side_effect=[request_read])
    worker = Mock(side_effect=[worker_read])
    monkeypatch.setenv("LAUNCHPLANE_TEST_BEARER", "disposable-test-bearer")
    monkeypatch.setattr(bed, "ask", ask)
    monkeypatch.setattr(bed, "executor_container", Mock(return_value="test-worker"))
    monkeypatch.setattr(bed, "on_control", worker)

    with pytest.raises(bed.CheckpointTimeout, match="after-resume not reached") as failed:
        bed.wait_for_checkpoint("after-resume", lambda: False, 0.001, request=41)

    assert ask.call_args.args == ("/requests/41",)
    assert worker.call_args.kwargs["timeout"] > 0
    notes = "\n".join(failed.value.__notes__)
    assert "worker line" in notes
    assert "disposable-test-bearer" not in notes
    assert expected in notes


class PretendPool(bed_host.Pool):
    def __init__(self) -> None:
        self.node = "/nodes/test"
        gateway = IPv4Interface("192.0.2.1/24")
        self.settings = Mock(spec=bed_host.PoolSettings, pool="tests", storage="disks", network="name=eth0", gateway=gateway)
        self.guests: dict[int, dict[str, object]] = {}
        self.deleted: list[int] = []
        self.stopped: set[int] = set()
        self.started_cards: set[str] = set()
        self.runner = ""
        self.rules: dict[int, list[dict[str, str | int]]] = {guest: [] for guest in bed_host.TEST_GUESTS}
        self.walled: set[int] = set()
        self.memory, self.load = 1024**4, 1.0
        self.host = Mock(active_tasks=Mock(return_value=[]))

    def hold(self, pair: bed_host.Pair, **changes: object) -> None:
        for guest in pair.guests:
            self.guests[guest] = pair.identity(guest) | changes

    def finish(self, *jobs: str) -> None:
        assert not any(jobs)

    def ask_firewall(self, method: str, guest: int, path: list[str], fields: dict[str, str | int]) -> object:
        rules = self.rules[guest]
        match method, path:
            case "GET", ["rules"]:
                return [rule | {"pos": place} for place, rule in enumerate(rules)]
            case "POST", ["rules"]:
                rules.insert(0, fields)
            case "DELETE", ["rules", place]:
                del rules[int(place)]
            case _:
                assert (method, path) == ("PUT", ["options"]) and fields["enable"] and fields["policy_in"] == "DROP"
                self.walled.add(guest)
        return None

    def ask(self, method: str, path: str, **fields: str | int) -> object:
        match method, path.removeprefix(f"{self.node}/").split("/"):
            case "GET", ["status"]:
                return {"memory": {"available": self.memory}, "loadavg": [str(self.load)], "cpuinfo": {"cpus": 100}}
            case "GET", ["", "pools", _]:
                return {"members": [{"vmid": guest} for guest in self.guests]}
            case "GET", ["lxc", guest, "config"]:
                return self.guests[int(guest)]
            case "GET", ["lxc", _, "status", "current"]:
                return {"status": "running"}
            case "PUT", ["lxc", guest, "config"]:
                self.guests[int(guest)] |= fields
            case _, ["lxc", guest, "firewall", *rest]:
                return self.ask_firewall(method, int(guest), rest, fields)
            case "POST", ["lxc", guest, "status", "start"]:
                assert int(guest) in self.walled
                self.started_cards.add(str(self.guests[int(guest)]["net0"]))
            case "POST", ["lxc", guest, "status", "stop"]:
                self.stopped.add(int(guest))
            case "DELETE", ["lxc", guest]:
                assert int(guest) in self.stopped
                self.stopped.remove(int(guest))
                del self.guests[int(guest)]
                self.deleted.append(int(guest))
            case _:
                pass
        return []


def test_host_retires_a_failed_allocation_and_preserves_the_booking_for_another_pair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = PretendPool()
    label = "65f587fd-40f0-4c17-a93b-5b6b4180d2c0"
    seed = bed_host.Pair(410)
    pool.hold(seed, template=1)
    run = bed_host.Run(pool, seed=seed, sealed=True)
    attempts = iter([RuntimeError("allocating interrupted"), None])

    def clone(pair: bed_host.Pair, _pool: bed_host.Pool, _sources: list[Guest]) -> dict[str, object]:
        pool.hold(pair)
        if problem := next(attempts):
            raise problem
        return {"control": pair.control}

    monkeypatch.setattr(bed_host.Pair, "clone", clone)
    monkeypatch.setattr(bed_host, "uuid4", Mock(return_value=label))
    for command in ("allocate", "ping", "allocate"):
        run.answer(command)
    assert set(pool.guests) == {410, 411, 412, 413}
    run.answer(f"retire 412 {label}")
    replies = [json.loads(reply) for reply in capsys.readouterr().out.splitlines()]
    assert replies == [{"failed": "allocating interrupted"}, {"control": 412}, "retired"]
    assert pool.deleted == [412, 413, 412, 413]


def test_every_test_server_number_always_starts_with_its_own_address_and_card_clear_of_the_ones_the_network_uses() -> None:
    pool = PretendPool()
    for control in (*bed_host.PAIR_NUMBERS, *bed_host.PAIR_NUMBERS):
        pair = bed_host.Pair(control)
        pool.hold(pair)
        pair.start(pool)
    cards = [dict(part.split("=") for part in card.split(",")) for card in pool.started_cards]
    hosts = {int(IPv4Interface(card["ip"]).ip) - int(pool.settings.gateway.network.network_address) for card in cards}
    assert len(cards) == len(hosts) == len({card["hwaddr"] for card in cards}) == len(bed_host.TEST_GUESTS)
    assert hosts.isdisjoint({0, 1, 4, 255, *range(50, 200)})


# The first rule that fits decides, as in Proxmox.
def lets_through(pool: PretendPool, guest: int, way: str, other: str, port: int, proto: str = "tcp") -> bool:
    end = "dest" if way == "out" else "source"
    for rule in pool.rules[guest]:
        network = ip_network(str(rule[end]), strict=False) if end in rule else None
        fits = (rule["type"], rule.get("proto", proto), rule.get("dport", port)) == (way, proto, port)
        if fits and network and ip_address(other) in network:
            return rule["action"] == "ACCEPT"
    return way == "out"


def test_a_test_server_starts_behind_walls_of_its_own_even_as_a_copy_of_another() -> None:
    pool = PretendPool()
    pool.settings.gateway, pool.runner = IPv4Interface("10.1.2.1/24"), "10.1.2.4"
    pair, other = bed_host.Pair(412), bed_host.Pair(414)
    for each in (pair, other):
        pool.hold(each)
    other.start(pool)
    for guest, source in zip(pair.guests, other.guests, strict=True):
        pool.rules[guest] = list(pool.rules[source])
    pair.start(pool)
    for guest, partner in (pair.guests, pair.guests[::-1]):
        beside = pool.address(partner)
        assert lets_through(pool, guest, "out", beside, 2376) and lets_through(pool, guest, "in", beside, 2376)
        assert all(lets_through(pool, guest, "out", "10.1.2.1", 53, proto) for proto in ("udp", "tcp"))
        assert lets_through(pool, guest, "out", "140.82.112.3", 443)
        assert lets_through(pool, guest, "in", pool.runner, 22)
        private = ("10.1.2.1", "10.9.9.9", "172.20.0.1", "192.168.1.1", "100.64.0.1", "fe80::1")
        strangers = (pool.address(other.control), pool.runner, *private)
        assert not [stranger for stranger in strangers if lets_through(pool, guest, "out", stranger, 22)]
        assert not lets_through(pool, guest, "in", pool.address(other.control), 22)


OPENS, REFUSED, AWAY = "exit 0", "echo Connection refused; exit 1", "echo No route to host; exit 1"


@pytest.mark.parametrize(
    ("outside", "first", "second", "unfit"),
    [
        pytest.param(REFUSED, OPENS, OPENS, None, id="each reaches only the other"),
        pytest.param(OPENS, OPENS, OPENS, 412, id="something outside answers"),
        pytest.param(AWAY, OPENS, OPENS, 412, id="something outside is away, which proves nothing"),
        pytest.param(REFUSED, REFUSED, OPENS, 413, id="the second cannot reach the first"),
    ],
)
def test_a_pair_is_used_only_when_each_server_reaches_the_other_and_nothing_else_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, outside: str, first: str, second: str, unfit: int | None
) -> None:
    pool, pair = PretendPool(), bed_host.Pair(412)
    answers = {"192.0.2.77": outside, pool.address(412): first, pool.address(413): second}
    cases = "\n".join(f"*/{address}/*) {answer};;" for address, answer in answers.items())
    (tmp_path / "timeout").write_text(f'#!/bin/sh\ncase "$*" in\n{cases}\nesac\n')
    (tmp_path / "sleep").write_text("#!/bin/sh\n")
    for command in tmp_path.iterdir():
        command.chmod(0o755)
    signed_in = ["env", f"PATH={tmp_path}:{os.defpath}", "SSH_CONNECTION=192.0.2.77 50000 192.0.2.10 22", "bash", "-c"]
    told = Mock()
    monkeypatch.setattr(pool, "shell", Mock(return_value=signed_in))
    monkeypatch.setattr(pool, "tell", told)

    def ready_guest(number: int, hostname: str, key: str) -> Guest:
        return Guest(number, hostname, pool.address(number), key)

    monkeypatch.setattr(pool, "ready_guest", ready_guest)
    pool.hold(pair)
    sources = [Guest(number, "source", pool.address(number), "key") for number in (410, 411)]
    if unfit is None:
        pair.clone(pool, sources)
        assert told.called and pool.runner == "192.0.2.77"
    else:
        with pytest.raises(RuntimeError, match=f"firewall of CT {unfit}"):
            pair.clone(pool, sources)
        assert not told.called


def test_retirement_waits_for_a_clone_that_proxmox_is_still_making(monkeypatch: pytest.MonkeyPatch) -> None:
    pool, pair = PretendPool(), bed_host.Pair(412)
    cloning = iter([[GuestTask(id="410", type="vzclone")]] * 2)

    def active_tasks() -> list[GuestTask]:
        if not (running := next(cloning, list[GuestTask]())):
            pool.hold(pair)
        return running

    pool.host = Mock(active_tasks=active_tasks)
    monkeypatch.setattr(bed_host.time, "sleep", Mock())
    pair.retire(pool)
    assert pool.deleted == [412, 413]


@pytest.mark.parametrize(
    ("kind", "error", "state", "goes_on"),
    [
        ("vzstart", "unable to get PID for CT 412 (not running?)", "running", True),
        ("vzstart", "unable to get PID for CT 412 (not running?)", "stopped", False),
        ("vzstart", "startup for container '412' failed", "running", False),
        ("vzstop", "unable to get PID for CT 412 (not running?)", "running", False),
    ],
)
def test_a_start_proxmox_lost_track_of_counts_only_if_the_server_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, error: str, state: str, *, goes_on: bool
) -> None:
    pool = PretendPool()
    ended = GuestTask.model_validate({"type": kind, "id": "412", "status": "stopped", "exitstatus": error})
    monkeypatch.setattr(pool, "host", Mock(task=Mock(return_value=ended)))
    monkeypatch.setattr(pool, "ask", Mock(return_value={"status": state}))
    monkeypatch.setattr(bed_host.time, "sleep", Mock())
    if goes_on:
        bed_host.Pool.finish(pool, "job")
        assert "CT 412" in capsys.readouterr().err
    else:
        with pytest.raises(RuntimeError, match="CT 412"):
            bed_host.Pool.finish(pool, "job")


def test_retirement_refuses_to_touch_any_guest_when_the_other_guest_lost_ownership() -> None:
    pool, pair = PretendPool(), bed_host.Pair(410)
    pool.hold(pair)
    pool.guests[411]["description"] = "Another allocation"
    with pytest.raises(RuntimeError, match="ownership"):
        pair.retire(pool)
    assert not pool.deleted and not pool.stopped


def test_retirement_refuses_the_standing_guests_beside_the_test_servers() -> None:
    pool, pair = PretendPool(), bed_host.Pair(400)
    pool.hold(pair)
    with pytest.raises(ValueError, match="400"):
        pair.retire(pool)
    assert not pool.deleted and not pool.stopped


def test_a_new_run_removes_a_dead_runs_pairs_before_their_template_and_leaves_every_other_guest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, late = PretendPool(), bed_host.Pair(412)
    pool.hold(bed_host.Pair(410), template=1)

    cloning = iter([[GuestTask(id="410", type="vzclone")]])

    def active_tasks() -> list[GuestTask]:
        if running := next(cloning, list[GuestTask]()):
            pool.hold(late)
        return running

    pool.host = Mock(active_tasks=active_tasks)
    monkeypatch.setattr(bed_host.time, "sleep", Mock())
    others: dict[int, dict[str, object]] = {
        400: {"hostname": "access", "description": "Launchplane bed lookalike"},
        498: {"hostname": "someone-else", "description": "Another test"},
    }
    pool.guests |= others
    bed_host.retire_abandoned(pool)
    assert pool.guests == others
    assert pool.deleted == [412, 413, 410, 411]


@pytest.mark.parametrize(
    ("started", "retry_status", "allocations", "unreachable"),
    [(True, 0, 1, False), (False, 0, 2, False), (False, 1, 2, False), (False, 0, 2, True)],
)
def test_only_pretest_failures_get_one_fresh_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    started: bool,
    retry_status: int,
    allocations: int,
    unreachable: bool,
) -> None:
    lock = Mock(spec=Popen)
    lock.poll.return_value = None
    control = Guest(300, "lp-tb300", "192.0.2.1", "key")
    scratch = Guest(301, "lp-tb300-host", "192.0.2.2", "key")
    replies = [Allocation(label, control, scratch) for label in ("first", "second")]
    operations = Mock(side_effect=[{"label": "first"}, "retired", {"label": "second"}, "retired"])
    monkeypatch.setattr(nightly_beds, "exchange", operations)
    monkeypatch.setattr(Allocation, "from_reply", Mock(side_effect=replies))
    monkeypatch.setattr(nightly_beds, "make_bed", Mock(side_effect=["first-bed", "second-bed"]))

    def wait(_lease: Booking, bed: str, _log: Path) -> None:
        if unreachable and bed == "first-bed":
            raise TimeoutError("The first pair did not answer.")

    captured: list[tuple[str, bool]] = []

    def capture(owner: Booking, bed: str, _folder: Path) -> None:
        captured.append((bed, owner.failed.is_set()))

    monkeypatch.setattr(nightly_beds, "wait_for_pair", wait)
    monkeypatch.setattr(nightly_beds, "capture_guest_status", capture)
    attempted: list[str] = []
    case = "tests/test_bed_example.py::test_rejects_a_missing_attachment"

    def exercise(_lease: Booking, bed: str, _folder: Path, assignment: Path) -> int:
        attempted.append(bed)
        if bed == "first-bed":
            report = assignment.with_suffix(".jsonl")
            if started:
                phases = [
                    {"$report_type": "TestReport", "nodeid": case, "when": phase, "outcome": outcome}
                    for phase, outcome in (("setup", "passed"), ("call", "failed"), ("teardown", "passed"))
                ]
                report.write_text("\n".join(map(json.dumps, [*phases, {"$report_type": "SessionFinish", "exitstatus": 1}])))
                case_start_file(assignment).touch()
            else:
                report.write_text("first attempt report")
            return 1
        assert not assignment.with_suffix(".jsonl").exists()
        return retry_status

    monkeypatch.setattr(nightly_beds, "exercise_group", exercise)
    lease = Booking(lock)
    passed = run_queue(lease, tmp_path / "identity", tmp_path, [Group("first", [case])], workers=1)
    assert passed == (not started and retry_status == 0)
    assert lease.failed.is_set() == (not passed)
    expected_beds = ["first-bed", "second-bed"][:allocations]
    if unreachable:
        expected_beds.remove("first-bed")
    assert attempted == expected_beds
    assert [bed for bed, _ in captured] == expected_beds
    assert captured[-1][1] == (not passed)
    expected = ["allocate", "retire 300 first", "allocate", "retire 300 second"]
    assert [call.args[1] for call in operations.call_args_list] == expected[: 2 * allocations]
    assert not list(tmp_path.glob("group-*/connection-*"))
    assert (case in capsys.readouterr().err) == started
    if unreachable:
        assert "did not answer" in (tmp_path / "group-1-first-attempt/setup-error.txt").read_text()
    elif not started:
        assert (tmp_path / "group-1-first-attempt/bed-1.jsonl").read_text() == "first attempt report"


@pytest.mark.parametrize("booking_lost", [False, True])
def test_only_booking_loss_cancels_an_active_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    booking_lost: bool,
) -> None:
    both_running = Barrier(2, timeout=5)
    lease = Booking(Mock(spec=Popen))
    observed: list[bool] = []

    def run(_group: Group, owner: Booking, _identity: Path, output: Path, number: int) -> int:
        both_running.wait()
        if number == 1:
            if booking_lost:
                raise nightly_beds.BookingLost("lost the host")
            owner.fail_group(number, 1, output, started=True)
            return 1
        stopped = owner.cancelled if booking_lost else owner.failed
        assert stopped.wait(5)
        observed.append(owner.cancelled.is_set())
        return 0

    monkeypatch.setattr(Group, "run", run)
    groups = [Group(name, [name]) for name in ("failed", "active", "queued")]
    if booking_lost:
        with pytest.raises(nightly_beds.BookingLost):
            run_queue(lease, tmp_path / "identity", tmp_path, groups, workers=2)
    else:
        assert not run_queue(lease, tmp_path / "identity", tmp_path, groups, workers=2)
    assert observed == [booking_lost]


def failing_github(ready: Callable[[], object]) -> Mock:
    def watch(_stopped: Event) -> None:
        ready()
        raise ValueError("'test_planted' did not pass")

    return Mock(spec=GitHubHalf, watch=Mock(side_effect=watch))


def test_a_failed_github_case_stops_running_groups_and_gives_their_pairs_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    all_running = Barrier(3, timeout=5)
    commands: list[str] = []

    def exchange(_lock: Popen[str], command: str) -> object:
        commands.append(command)
        return {"label": f"pair-{len(commands)}"} if command == "allocate" else "retired"

    def pair(reply: dict[str, str]) -> Allocation:
        return Allocation(reply["label"], Guest(300, "lp-tb300", "192.0.2.1", "key"), Guest(301, "lp-host", "192.0.2.2", "key"))

    def exercise(lease: Booking, *_args: object, **_options: object) -> int:
        all_running.wait()
        assert lease.cancelled.wait(5)
        raise nightly_beds.BookingLost("studio stopped")

    def run_studio(cancelled: Event) -> bool:
        lease = Booking(Mock(spec=Popen), cancelled=cancelled)
        return run_queue(lease, tmp_path, tmp_path, [Group(name, [name]) for name in ("one", "two", "queued")], workers=2)

    monkeypatch.setattr(nightly_beds, "exchange", exchange)
    monkeypatch.setattr(Allocation, "from_reply", pair)
    monkeypatch.setattr(nightly_beds, "exercise_allocation", exercise)
    with pytest.raises(RuntimeError, match=r"studio stopped.*test_planted"):
        nightly_beds.run_beside_github(failing_github(all_running.wait), run_studio)
    assert sorted(commands) == ["allocate", "allocate", "retire 300 pair-1", "retire 300 pair-2"]


def test_a_failed_github_case_stops_the_template_and_ends_the_booking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeding, ended = Event(), Event()
    commands: list[str] = []

    @contextmanager
    def booking(_pool: Path, _identity: Path) -> Generator[Mock]:
        try:
            yield Mock(spec=Popen)
        finally:
            ended.set()

    def exchange(_lock: Popen[str], command: str) -> object:
        commands.append(command)
        return {}

    def seed(*_args: object, cancelled: Event, **_options: object) -> int:
        seeding.set()
        assert cancelled.wait(5)
        raise nightly_beds.BookingLost("studio stopped")

    guest = Guest(300, "lp-tb300", "192.0.2.1", "key")
    monkeypatch.setattr(nightly_beds, "booking", booking)
    monkeypatch.setattr(nightly_beds, "exchange", exchange)
    monkeypatch.setattr(Allocation, "from_reply", Mock(return_value=Allocation("seed", guest, guest)))
    monkeypatch.setattr(nightly_beds, "make_bed", Mock(return_value=Mock(environment=Mock(return_value={}))))
    monkeypatch.setattr(nightly_beds, "wait_for_pair", Mock())
    monkeypatch.setattr(nightly_beds, "run_while_booked", seed)
    with pytest.raises(RuntimeError, match=r"studio stopped.*test_planted"):
        nightly_beds.run_beside_github(
            failing_github(lambda: seeding.wait(5)),
            lambda cancelled: nightly_beds.run_groups(
                tmp_path, tmp_path, tmp_path / "out", [Group("one", ["one"])], cancelled=cancelled
            ),
        )
    assert ended.is_set() and commands == ["seed"]


def test_an_unreadable_start_marker_does_not_look_like_an_unstarted_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = Mock(spec=Path)
    marker.stat.side_effect = PermissionError("failed to read the marker")
    monkeypatch.setattr("tests.nightly_results.case_start_file", Mock(return_value=marker))
    with pytest.raises(PermissionError):
        has_case_started(tmp_path / "bed-1.args")


def test_a_pair_allocated_after_a_peer_failure_is_retired_without_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lease = Booking(Mock(spec=Popen))
    control = Guest(300, "lp-tb300", "192.0.2.1", "key")
    scratch = Guest(301, "lp-tb300-host", "192.0.2.2", "key")
    commands: list[str] = []

    def exchange(_lock: Popen[str], command: str) -> object:
        commands.append(command)
        if command == "allocate":
            lease.failed.set()
            return {"label": "unused"}
        return "retired"

    monkeypatch.setattr(nightly_beds, "exchange", exchange)
    monkeypatch.setattr(Allocation, "from_reply", Mock(return_value=Allocation("unused", control, scratch)))
    setup = Mock()
    monkeypatch.setattr(nightly_beds, "exercise_allocation", setup)
    assert not run_queue(lease, tmp_path / "identity", tmp_path, [Group("first", ["case"])], workers=1)
    assert commands == ["allocate", "retire 300 unused"]
    setup.assert_not_called()


def test_pair_verification_retries_a_missed_studio_connection(tmp_path: Path) -> None:
    label = "65f587fd-40f0-4c17-a93b-5b6b4180d2c0"
    control, scratch = (tmp_path / f"lp-{role}-tb300" for role in ("control", "scratch"))
    missed = tmp_path / "missed"
    for role, helper, hostname, address in (
        ("control", control, "lp-tb300", "192.0.2.10"),
        ("scratch", scratch, "lp-tb300-host", "192.0.2.11"),
    ):
        failure = f'test -e "{missed}" || {{ touch "{missed}"; echo "Host is down" >&2; exit 255; }}\n'
        proof = f"printf '%s\\n' '{hostname}' '2: eth0 inet {address}/24'"
        code = f'#!/bin/sh\n{failure if role == "control" else ""}case "$1" in\n'
        helper.write_text(code + f"*bed-allocation*) echo '{label}' ;;\n*) {proof} ;;\nesac\n")
        helper.chmod(0o755)

    bed = Bed(
        "http://lp-tb300.shiny:8701",
        str(control),
        str(scratch),
        "lp-tb300-host.shiny",
        label,
        control_ip="192.0.2.10",
        scratch_ip="192.0.2.11",
    )
    command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    with Popen(command, stdin=PIPE, text=True) as lock:  # noqa: S603
        assert lock.stdin is not None
        nightly_beds.wait_for_pair(Booking(lock), bed, tmp_path / "pytest.log")
        lock.stdin.close()
    assert "Host is down" in (tmp_path / "pytest.log").read_text()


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


@pytest.mark.parametrize("shortage", [{"memory": 8 * 1024**3}, {"load": 90.0}])
def test_a_host_short_of_memory_or_busy_admits_no_new_pair(shortage: dict[str, float]) -> None:
    pool = PretendPool()
    assert pool.free_pair() == 410
    vars(pool).update(shortage)
    with pytest.raises(bed_host.CapacityUnavailable):
        pool.free_pair()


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


def test_qualifying_batches_balance_whole_modules_and_preserve_collection_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nightly_beds, "SHARED_PAIRS", 3)
    light = Group("tests/test_light.py", ["light-first", "light-second"])
    heavy = Group("tests/test_heavy.py", ["heavy"])
    medium = Group("tests/test_medium.py", ["medium"])
    disruptive = Group("tests/test_light.py::test_disruptive", ["disruptive"])
    small = Group("tests/test_small.py", ["small"])
    groups = qualification_groups(
        [light, heavy, disruptive, medium, small],
        {"light-first": 1, "light-second": 1, "heavy": 8, "medium": 6, "small": 5, "disruptive": 4},
    )
    assert [group.cases for group in groups] == [
        ["heavy"],
        ["light-first", "light-second", "small"],
        ["medium"],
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
