import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from launchplane.container_host import ContainerHost
from launchplane.control_barrier import (
    ALLOWS_CONNECTIONS,
    DRAIN,
    FENCE,
    PROOF,
    UNFENCE,
    XID_CYCLE,
    BarrierUnproven,
    ControlDoor,
    ControlWriteBarrier,
    DoorNotOpen,
)
from launchplane.down_alert import Door
from launchplane.proxy import TraefikProxy

DATABASE = "launchplane-production-database-control"


def proof_row(
    *,
    opened: bool = False,
    sessions: int = 9,
    start: str = "start",
    **position: str | int,
) -> str:
    fence = {"cluster": "cluster", "timeline": "timeline", "wal_bytes": 500, "catalog_xid": 400, "next_xid": 401}
    return json.dumps([opened, ["database", start, None, sessions], fence | position])


PROOF_AT_SWITCH = proof_row()


def installed(tmp_path: Path) -> tuple[ControlWriteBarrier, Mock]:
    closed = tmp_path / "closed"
    host = Mock()
    host.read_for_move.return_value = Mock(data_sets=[Mock(databases=[Mock(container=DATABASE)])], background_services=[])
    host.find_container.return_value = Mock(id="exact-database-container")
    host.logins = Mock()
    barrier = ControlWriteBarrier(host, closed, "release", lambda: Door.RELEASE if closed.is_file() else Door.ANSWERING)

    def answer(_database: str, _message: str, ask: object) -> str:
        if ask == ALLOWS_CONNECTIONS:
            return "f" if closed.is_file() else "t"
        assert closed.is_file()
        return PROOF_AT_SWITCH if ask == PROOF else ""

    host.logins.answer.side_effect = answer
    return barrier, host


def test_the_earlier_build_can_be_checked_with_the_door_still_closed(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    assert [call.args[-1] for call in host.logins.answer.call_args_list] == [FENCE, DRAIN, PROOF]

    barrier.reopen_database(DATABASE, returning=True)
    assert host.logins.answer.call_args.args[-1] == UNFENCE
    assert barrier.closed.is_file()
    with pytest.raises(BarrierUnproven):
        barrier.open_door(returned=False)
    barrier.open_door(returned=True)
    assert not barrier.closed.exists()


def test_a_finished_release_finds_its_door_and_database_already_open(tmp_path: Path) -> None:
    barrier, _ = installed(tmp_path)
    barrier.arm(DATABASE)
    assert not barrier.is_open(DATABASE)
    barrier.reopen_database(DATABASE, returning=False)
    barrier.open_door(returned=False)

    assert barrier.is_open(DATABASE)
    barrier.open_door(returned=False)


def test_a_door_that_needs_a_moment_after_opening_calls_no_person(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    barrier.reopen_database(DATABASE, returning=False)
    late = iter([Door.FAILED, Door.FAILED])
    barrier.door = lambda: Door.RELEASE if barrier.closed.is_file() else next(late, Door.ANSWERING)

    barrier.open_door(returned=False)

    assert host.sleep.call_count == 2


def test_a_door_that_does_not_answer_after_opening_is_not_taken_for_open(tmp_path: Path) -> None:
    barrier, _ = installed(tmp_path)
    barrier.arm(DATABASE)
    barrier.reopen_database(DATABASE, returning=False)
    barrier.door = lambda: Door.RELEASE if barrier.closed.is_file() else Door.NEEDS_PERSON

    with pytest.raises(DoorNotOpen):
        barrier.open_door(returned=False)
    assert not barrier.is_open(DATABASE)
    with pytest.raises(DoorNotOpen, match="already opened"):
        barrier.open_door(returned=False)

    def proxy_gone() -> Door:
        raise BarrierUnproven("The local proxy for the control site's private route could not be identified.")

    barrier.door = proxy_gone
    with pytest.raises(DoorNotOpen, match="already opened"):
        barrier.open_door(returned=False)


@pytest.mark.parametrize(
    "proof",
    [
        "",
        proof_row(sessions=10),
        proof_row(start="restart", sessions=0),
        proof_row(start="restart", opened=True),
        proof_row(start="restart", cluster="another cluster"),
        proof_row(start="restart", timeline="another timeline"),
        proof_row(start="restart", catalog_xid=401),
        proof_row(start="restart", next_xid=399),
        proof_row(start="restart", next_xid=400 + XID_CYCLE),
        proof_row(start="restart", wal_bytes=499),
    ],
)
def test_return_refuses_if_connections_may_have_reopened_after_the_switch(tmp_path: Path, proof: str) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    host.logins.answer.side_effect = None
    host.logins.answer.return_value = proof

    with pytest.raises(BarrierUnproven, match="did not stay closed"):
        barrier.reopen_database(DATABASE, returning=True)

    assert all(call.args[-1] != UNFENCE for call in host.logins.answer.call_args_list)
    assert barrier.closed.is_file()


def test_return_from_a_restart_with_the_same_durable_fence(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    proving(host, proof_row(start="restart", next_xid=410, wal_bytes=600))

    barrier.reopen_database(DATABASE, returning=True)

    assert host.logins.answer.call_args.args[-1] == UNFENCE
    assert barrier.closed.is_file()
    barrier.open_door(returned=True)


def test_an_empty_session_count_cannot_distinguish_a_clean_restart(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    proving(host, proof_row(sessions=0))
    barrier.arm(DATABASE)
    proving(host, proof_row(start="restart", sessions=0))

    with pytest.raises(BarrierUnproven, match="did not stay closed"):
        barrier.reopen_database(DATABASE, returning=True)

    assert all(call.args[-1] != UNFENCE for call in host.logins.answer.call_args_list)


def test_a_receipt_without_a_durable_fence_cannot_prove_a_restart(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    old_receipt = json.loads(barrier.closed.read_text())
    del old_receipt["position"]
    barrier.closed.write_text(json.dumps(old_receipt))
    proving(host, proof_row(start="restart"))

    with pytest.raises(BarrierUnproven, match="did not stay closed"):
        barrier.reopen_database(DATABASE, returning=True)

    proving(host, PROOF_AT_SWITCH)
    barrier.reopen_database(DATABASE, returning=True)


WARNING = "WARNING:  there is no transaction in progress"


def proving(host: Mock, output: str) -> None:
    def answer(_database: str, _message: str, ask: object) -> str:
        return output if ask == PROOF else ""

    host.logins.answer.side_effect = answer


@pytest.mark.parametrize(
    "output",
    [
        WARNING,
        f"{WARNING}\n{PROOF_AT_SWITCH}",
        f"{PROOF_AT_SWITCH}\n{PROOF_AT_SWITCH}",
        '[false, ["database", "start", null]]',
        '[false, ["database", "start", null, "9"]]',
        proof_row(opened=True),
    ],
)
def test_only_one_well_formed_proof_row_can_arm_the_barrier(tmp_path: Path, output: str) -> None:
    barrier, host = installed(tmp_path)
    proving(host, output)

    with pytest.raises(BarrierUnproven):
        barrier.arm(DATABASE)

    receipt = barrier.receipt()
    assert receipt is not None
    assert receipt.proof is None
    assert barrier.closed.exists()


def test_a_warning_beside_the_same_proof_row_cannot_authorize_a_return(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE)
    proving(host, f"{WARNING}\n{PROOF_AT_SWITCH}")

    with pytest.raises(BarrierUnproven, match="did not stay closed"):
        barrier.reopen_database(DATABASE, returning=True)

    assert all(call.args[-1] != UNFENCE for call in host.logins.answer.call_args_list)


def test_a_missing_receipt_cannot_authorize_a_return(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.closed.touch()

    with pytest.raises(BarrierUnproven, match="no readable"):
        barrier.reopen_database(DATABASE, returning=True)

    host.logins.answer.assert_not_called()
    assert barrier.closed.is_file()


def test_an_interrupted_switch_can_only_disarm_its_own_unchanged_fence(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE, attempt=1)
    with pytest.raises(BarrierUnproven):
        barrier.disarm(DATABASE, fenced_attempt=2)
    for unproven in (WARNING, proof_row(opened=True)):
        proving(host, unproven)
        with pytest.raises(BarrierUnproven):
            barrier.disarm(DATABASE, fenced_attempt=1)

    assert barrier.closed.is_file()
    assert all(call.args[-1] != UNFENCE for call in host.logins.answer.call_args_list)

    proving(host, PROOF_AT_SWITCH)
    barrier.disarm(DATABASE, fenced_attempt=1)

    assert host.logins.answer.call_args.args[-1] == UNFENCE
    assert not barrier.closed.exists()


def test_disarming_after_a_restart_uses_the_same_attempt_and_durable_fence(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE, attempt=1)
    proving(host, proof_row(start="restart", next_xid=410, wal_bytes=600))

    barrier.disarm(DATABASE, fenced_attempt=1)

    assert host.logins.answer.call_args.args[-1] == UNFENCE
    assert not barrier.closed.exists()


def test_losing_the_reply_when_unfencing_an_unswitched_release_can_resume(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    barrier.arm(DATABASE, attempt=1)

    def lost_reply(_database: str, _message: str, ask: object) -> str:
        if ask == UNFENCE:
            raise BarrierUnproven
        return PROOF_AT_SWITCH

    host.logins.answer.side_effect = lost_reply
    with pytest.raises(BarrierUnproven):
        barrier.disarm(DATABASE, fenced_attempt=1)
    proving(host, "")

    barrier.disarm(DATABASE)

    assert not barrier.closed.exists()


@pytest.mark.parametrize("returning", [False, True])
@pytest.mark.parametrize("another_session", [False, True])
@pytest.mark.parametrize("postgres_restarted", [False, True])
def test_resuming_after_an_interrupted_database_open_checks_the_original_proof(
    tmp_path: Path, *, returning: bool, another_session: bool, postgres_restarted: bool
) -> None:
    barrier, host = installed(tmp_path)
    database_open = False
    start = "start"

    def answer(_database: str, _message: str, ask: object) -> str:
        nonlocal database_open
        if ask == UNFENCE:
            assert not database_open
            database_open = True
            reason = "The process stopped after PostgreSQL reopened."
            raise InterruptedError(reason)
        if ask == PROOF:
            sessions = 10 if database_open and another_session else 9
            return proof_row(opened=database_open, sessions=sessions, start=start)
        return ""

    host.logins.answer.side_effect = answer
    barrier.arm(DATABASE)
    if postgres_restarted:
        start = "restart"
    with pytest.raises(InterruptedError):
        barrier.reopen_database(DATABASE, returning=returning)
    assert database_open
    assert barrier.closed.exists()

    restarted = ControlWriteBarrier(host, barrier.closed, barrier.generation, barrier.door)
    if another_session:
        with pytest.raises(BarrierUnproven):
            restarted.reopen_database(DATABASE, returning=returning)
        assert barrier.closed.exists()
    else:
        restarted.reopen_database(DATABASE, returning=returning)
        restarted.open_door(returned=returning)
        assert not barrier.closed.exists()


@pytest.mark.parametrize("reopened", [False, True])
def test_an_unanswered_reopen_can_finish_or_return_using_the_database_readback(tmp_path: Path, *, reopened: bool) -> None:
    barrier, host = installed(tmp_path)
    database_open = False
    must_lose_reply = True
    lost_reply = BarrierUnproven()

    def answer(_database: str, _message: str, ask: object) -> str:
        nonlocal database_open, must_lose_reply
        if ask == UNFENCE:
            if must_lose_reply:
                must_lose_reply = False
                database_open = reopened
                raise lost_reply
            database_open = True
        if ask == PROOF:
            return proof_row(opened=database_open)
        return ""

    host.logins.answer.side_effect = answer
    barrier.arm(DATABASE)
    if reopened:
        barrier.reopen_database(DATABASE, returning=False)
        barrier.open_door(returned=False)
    else:
        with pytest.raises(BarrierUnproven) as refused:
            barrier.reopen_database(DATABASE, returning=False)
        assert refused.value is lost_reply
        barrier.reopen_database(DATABASE, returning=True)
        barrier.open_door(returned=True)
    assert database_open
    assert not barrier.closed.exists()


def test_a_second_attempt_does_not_change_a_barrier_during_a_transition(tmp_path: Path) -> None:
    barrier, host = installed(tmp_path)
    competing, _ = installed(tmp_path)

    with barrier.transition(), pytest.raises(BarrierUnproven, match="Another operation"):
        competing.arm(DATABASE)

    host.logins.answer.assert_not_called()
    assert not barrier.closed.exists()


@pytest.mark.parametrize(
    "bind_ip, origin",
    [
        ("192.0.2.10", "https://127.0.0.1:19443"),
        ("127.0.0.1", "https://public.example.invalid"),
    ],
)
def test_the_barrier_refuses_a_route_that_could_bypass_the_sign_in_door(tmp_path: Path, bind_ip: str, origin: str) -> None:
    host = Mock(spec=ContainerHost)
    host.find_container.return_value = Mock(
        id="proxy-container",
        status="running",
        attrs={"HostConfig": {"PortBindings": {"443/tcp": [{"HostIp": bind_ip, "HostPort": "19443"}]}}},
    )
    with pytest.raises(BarrierUnproven, match="loopback-only HTTPS port"):
        ControlDoor(tmp_path, "public.example.invalid").barrier(
            host, TraefikProxy(host, direct_origin=origin, control_port=19443), "release"
        )
