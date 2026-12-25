import fcntl
import json
import time
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from tests import bed_host
from tests.bed_host import BED_TEMPLATES, GIB, NoRoom, Pair, claim_pair

ONE_PAIR = bed_host.MEMORY_RESERVE + bed_host.PAIR_MEMORY
OWN_JOB, LIVE_JOB, DEAD_JOB = "own-job", "live-job", "dead-job"


class PretendHost:
    def __init__(self) -> None:
        self.guests: dict[int, dict[str, Any]] = {}
        self.datasets: dict[int, dict[str, str]] = {}
        self.age = 600
        self.running = {OWN_JOB, LIVE_JOB}
        self.during: dict[str, Callable[[], None]] = {}
        self.changes: list[tuple[str, ...]] = []

    def call(self, *words: str, given: str | None = None) -> str:
        assert given is None
        answer = getattr(self, f"{words[0]}_{words[1]}")(*words[2:])
        if action := self.during.pop(" ".join(words[:2]), None):
            action()
        return answer or ""

    def pvesh_get(self, _path: str, *_options: str) -> str:
        return json.dumps([{"vmid": number, **guest} for number, guest in self.guests.items()])

    def pct_clone(self, template: str, guest: str, *options: str) -> None:
        self.changes.append(("clone", template, guest))
        given = dict(zip(options[::2], options[1::2], strict=True))
        assert int(guest) not in self.guests, "Proxmox refuses a number in use"
        self.guests[int(guest)] = {"hostname": given["--hostname"], "description": given.get("--description", "")}

    def pct_set(self, guest: str, *options: str) -> None:
        self.guests[int(guest)]["tags"] = options[1]

    def pct_config(self, _guest: str) -> str:
        return "lxc.mount.entry: /dev/zfs"

    def pct_status(self, _guest: str) -> str:
        return "status: running"

    def pct_stop(self, guest: str) -> None:
        self.changes.append(("stop", guest))

    def pct_destroy(self, guest: str) -> None:
        self.changes.append(("destroy", guest))
        del self.guests[int(guest)]

    def zfs_create(self, *options: str) -> None:
        guest = int(options[-1].rpartition("tb")[2])
        assert guest not in self.datasets, "ZFS refuses a name in use"
        properties = dict(option.split("=") for option in options[1:-1:2])
        self.claim(guest, properties[bed_host.ALLOCATION_PROPERTY], properties[bed_host.JOB_PROPERTY], created=time.time())

    def zfs_list(self, *options: str) -> str:
        if "available" in options:
            return str(2000 * GIB)
        rows = [
            f"{bed_host.scratch_dataset(guest)}\t{row['created']}\t{row['label']}\t{row['job']}"
            for guest, row in self.datasets.items()
        ]
        return "\n".join([f"{bed_host.DATASETS}\t0\t-\t-", f"{bed_host.DATASETS}/testing\t0\t-\t-", *rows])

    def zfs_get(self, *options: str) -> str:
        return f"{self.datasets[int(options[-1].rpartition('tb')[2])]['label']}\tlocal"

    def zfs_destroy(self, _recursive: str, dataset: str) -> None:
        self.changes.append(("destroy", dataset))
        del self.datasets[int(dataset.rpartition("tb")[2])]

    def claim(self, guest: int, label: str, job: str, *, created: float | None = None) -> None:
        self.datasets[guest] = {
            "label": label,
            "job": job,
            "created": str(int(time.time() - self.age if created is None else created)),
        }

    def add_pair(self, number: int, job: str, *, used: int = 0) -> Pair:
        pair = Pair(number)
        self.claim(pair.scratch, pair.label, job)
        for guest in (pair.control, pair.scratch):
            self.guests[guest] = {
                "hostname": pair.hostname(guest),
                "description": pair.description,
                "tags": bed_host.BED_TAG,
                "mem": used // 2,
            }
        return pair


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PretendHost:
    pretend = PretendHost()
    monkeypatch.setattr(bed_host, "CLAIM_LOCK", tmp_path / "claim.lock")
    monkeypatch.setattr(bed_host, "host_call", pretend.call)
    monkeypatch.setattr(bed_host, "guest_config", lambda guest: pretend.guests[guest])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(bed_host, "running_arguments", lambda: pretend.running)
    monkeypatch.setattr(bed_host, "require_bed_templates", Mock())
    monkeypatch.setattr(bed_host, "available_memory", Mock(return_value=ONE_PAIR))
    monkeypatch.setattr(bed_host, "pressure", Mock(return_value=0.0))
    return pretend


def test_a_job_asking_while_another_takes_the_last_room_gets_none(host: PretendHost, monkeypatch: pytest.MonkeyPatch) -> None:
    refusals: list[str] = []

    def second_job_asks() -> None:
        with pytest.raises(NoRoom) as refused:
            claim_pair(LIVE_JOB, BED_TEMPLATES)
        refusals.append(str(refused.value))

    host.during["pvesh get"] = second_job_asks
    host.during["zfs create"] = second_job_asks
    host.during["pct clone"] = second_job_asks
    first = claim_pair(OWN_JOB, BED_TEMPLATES)
    assert len(refusals) == 3
    monkeypatch.setattr(bed_host, "PRESSURE_WINDOW_SECONDS", 0)
    second_job_asks()
    assert "memory" in refusals[-1]
    assert set(host.guests) == {first.control, first.scratch}


def test_each_shortage_is_named_and_takes_nothing(host: PretendHost, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bed_host, "available_memory", Mock(return_value=ONE_PAIR - 1))
    monkeypatch.setattr(bed_host, "available_storage", Mock(return_value=0))
    monkeypatch.setattr(bed_host, "pressure", Mock(return_value=bed_host.PRESSURE_LIMIT + 1))
    with pytest.raises(NoRoom) as refused:
        claim_pair(OWN_JOB, BED_TEMPLATES)
    assert all(short in str(refused.value) for short in ("memory", "storage", "processor", "disk"))
    assert not host.changes


@pytest.mark.parametrize(("used", "has_room"), [(0, False), (bed_host.PAIR_MEMORY, True)])
def test_memory_a_running_pair_may_still_use_is_not_offered_again(host: PretendHost, used: int, has_room: bool) -> None:
    host.add_pair(300, LIVE_JOB, used=used)
    if has_room:
        assert claim_pair(OWN_JOB, BED_TEMPLATES).control == 302
        return
    with pytest.raises(NoRoom, match="memory"):
        claim_pair(OWN_JOB, BED_TEMPLATES)


def test_a_sealed_image_template_does_not_hold_memory(host: PretendHost) -> None:
    template = host.add_pair(300, OWN_JOB)
    for guest in (template.control, template.scratch):
        host.guests[guest]["template"] = 1
    assert claim_pair(OWN_JOB, (300, 301)).control == 302


def test_a_pair_too_new_to_show_in_the_readings_delays_the_next(host: PretendHost) -> None:
    host.age = 5
    host.add_pair(300, LIVE_JOB, used=bed_host.PAIR_MEMORY)
    with pytest.raises(NoRoom, match="full minute"):
        claim_pair(OWN_JOB, BED_TEMPLATES)


def test_only_a_dead_jobs_servers_are_removed_before_looking_for_room(host: PretendHost) -> None:
    used = bed_host.PAIR_MEMORY
    dead, live = host.add_pair(300, DEAD_JOB), host.add_pair(302, LIVE_JOB, used=used)
    older_checkout = host.add_pair(304, bed_host.UNSET)
    by_hand = host.add_pair(306, bed_host.UNSET, used=used)
    host.datasets[by_hand.scratch]["label"] = bed_host.UNSET
    assert claim_pair(OWN_JOB, BED_TEMPLATES).control == dead.control
    destroyed = {name for action, *name in host.changes for name in name if action == "destroy"}
    assert destroyed == {str(guest) for pair in (dead, older_checkout) for guest in (pair.control, pair.scratch)} | {
        dead.dataset,
        older_checkout.dataset,
    }
    assert {live.control, live.scratch, by_hand.control, by_hand.scratch} <= host.guests.keys()


def test_linked_pairs_of_a_dead_job_go_before_the_template_they_share(host: PretendHost) -> None:
    template = host.add_pair(300, DEAD_JOB)
    for guest in (template.control, template.scratch):
        host.guests[guest] |= {"template": 1, "tags": bed_host.SEED_TAG}
    host.age = 60
    host.add_pair(302, DEAD_JOB)
    with bed_host.claiming(OWN_JOB) as left:
        assert not left
    assert [change[1] for change in host.changes if change[0] == "destroy"][-1] == template.dataset
    assert not host.guests


def test_an_older_checkout_holding_the_host_keeps_its_servers(host: PretendHost) -> None:
    host.add_pair(300, bed_host.UNSET)
    with bed_host.CLAIM_LOCK.open("a") as whole_run:
        fcntl.flock(whole_run, fcntl.LOCK_EX)
        with pytest.raises(NoRoom, match="Another job"):
            claim_pair(OWN_JOB, BED_TEMPLATES)
    assert not host.changes


def test_no_job_is_judged_dead_when_this_job_cannot_see_itself(host: PretendHost) -> None:
    host.add_pair(300, LIVE_JOB)
    host.running = set()
    with pytest.raises(RuntimeError, match="no other job was judged dead"):
        claim_pair(OWN_JOB, BED_TEMPLATES)
    assert not host.changes


def test_a_dead_pair_with_unproved_ownership_is_kept_and_does_not_stop_a_job(
    host: PretendHost, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = host.add_pair(300, DEAD_JOB, used=bed_host.PAIR_MEMORY)
    host.guests[dead.scratch]["description"] = "Another allocation"
    assert claim_pair(OWN_JOB, BED_TEMPLATES).control == 302
    assert not [change for change in host.changes if change[0] in ("stop", "destroy")]
    assert "Could not remove bed 300" in capsys.readouterr().err


def test_retirement_succeeds_when_another_job_takes_the_freed_number(host: PretendHost) -> None:
    pair = host.add_pair(300, OWN_JOB)
    host.during["zfs destroy"] = lambda: (host.add_pair(300, LIVE_JOB), None)[1]
    pair.retire()
    assert set(host.guests) == {300, 301}


def test_an_interrupted_claim_leaves_nothing_behind(host: PretendHost) -> None:
    def stop() -> None:
        raise SystemExit(143)

    host.during["pct clone"] = stop
    with pytest.raises(SystemExit):
        claim_pair(OWN_JOB, BED_TEMPLATES)
    assert not host.guests
    assert not host.datasets


def test_a_failed_start_is_retired_and_the_job_can_take_another_pair(
    host: PretendHost, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Pair, "start", Mock(side_effect=[RuntimeError("start interrupted"), {"control": 300}]))
    monkeypatch.setattr(bed_host.sys, "stdin", StringIO("allocate\nping\nallocate\nallocate\n"))
    monkeypatch.setattr(bed_host.signal, "signal", Mock())
    monkeypatch.setattr(bed_host.signal, "alarm", Mock())
    bed_host.serve(OWN_JOB)
    _ready, *replies = map(str, capsys.readouterr().out.splitlines())
    failed, started, waiting = map(json.loads, replies)
    assert failed == {"failed": "start interrupted"}
    assert started == {"control": 300}
    assert "memory" in waiting["busy"]
    assert not host.guests
    assert not host.datasets


def test_a_job_cannot_retire_a_pair_it_did_not_claim(host: PretendHost) -> None:
    other = host.add_pair(300, LIVE_JOB)
    with pytest.raises(RuntimeError, match="did not claim"):
        bed_host.retire_pair({}, other.control, other.label)
    assert not host.changes


def test_a_running_jobs_name_is_found_among_the_hosts_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number, arguments in (("10", b"python3\0-u\0serve\0live-job\0"), ("11", b"")):
        (tmp_path / number).mkdir()
        (tmp_path / number / "cmdline").write_bytes(arguments)
    (tmp_path / "12").mkdir()
    monkeypatch.setattr(bed_host, "PROCESSES", tmp_path)
    assert LIVE_JOB in bed_host.running_arguments()


def test_pressure_reads_the_share_of_the_last_minute_that_work_waited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "io").write_text("some avg10=1.00 avg60=27.30 avg300=3.00 total=4\nfull avg10=5.00 avg60=6.00 avg300=7.00 total=8\n")
    monkeypatch.setattr(bed_host, "PRESSURE", tmp_path)
    assert bed_host.pressure("io") == 27.3
