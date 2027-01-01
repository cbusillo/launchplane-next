import json
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from io import StringIO
from os import EX_TEMPFAIL
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from docker.errors import APIError
from requests import Timeout

from launchplane import control_entry
from launchplane.act import Cancelled, Lanes, NeedsOperator, RefreshWaiting, Stopped, Waiting
from launchplane.control_barrier import BarrierBusy
from launchplane.control_entry import Publication, check_publication
from launchplane.control_handoff import ControlHandoff
from launchplane.control_move import ControlResult
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.down_alert import Door
from launchplane.host_images import HostImages
from launchplane.instance import (
    InstanceState,
    LoadedRoute,
    PageFailure,
    PageState,
    ProxySeen,
    RouteStatus,
    RunningInstance,
    Verdict,
)
from launchplane.product import Product
from launchplane.proxy import PROXY, ProxyError
from launchplane.proxy_swap import Answers, SwapFailed
from launchplane.record import RELEASE_HELD
from launchplane.steps import MoveResult, Outcome, PutBack
from launchplane.telling import Witness


def test_control_candidate_must_match_its_qualified_workflow_attempt() -> None:
    publication = Publication(revision="a" * 40, run=42, attempt=2, build="control@sha256:" + "a" * 64)
    host = Mock()
    image = host.client.images.get.return_value
    image.labels = {
        "org.opencontainers.image.revision": publication.revision,
        "launchplane.run-id": str(publication.run),
        "launchplane.run-attempt": str(publication.attempt - 1),
    }
    with pytest.raises(Stopped):
        check_publication(host, publication)

    image.labels["launchplane.run-attempt"] = str(publication.attempt)
    check_publication(host, publication)


@pytest.mark.parametrize("verdict", [Verdict.NONE, Verdict.COMMITTED])
@pytest.mark.parametrize("request_same_build", [False, True])
def test_a_lost_control_file_can_only_resume_before_the_switch(
    tmp_path: Path, verdict: Verdict, *, request_same_build: bool
) -> None:
    state = tmp_path / "control-release.json"
    working_image = "sha256:" + "a" * 64
    original = RunningInstance(
        product="launchplane",
        lane="production",
        build="control:earlier",
        container="earlier",
        state=InstanceState.RUNNING,
        networks=(),
    )
    handoff = ControlHandoff(
        generation="fixture-generation",
        working_image=working_image,
        build="control:qualified",
        original=original,
        original_product=Product(),
        description=Product(),
        registration=1,
        hostname="example.invalid",
    )
    control = Mock()
    revision = "a" * 40
    control.serving.return_value = original
    control.host.find_container.return_value.image = Mock(
        id=working_image,
        labels={"org.opencontainers.image.revision": revision},
    )
    control.request.return_value = {"handoff": handoff.model_dump(mode="json"), "request": 42}
    control.proxy.gate.verdict.return_value.verdict = verdict
    last_attempt = 7
    control.proxy.gate.recovery_attempt.return_value = last_attempt
    publication = Publication(revision=revision, run=42, attempt=2, build=handoff.build) if request_same_build else None
    with patch.object(control_entry, "STATE", state), patch.object(control_entry, "check_publication") as qualify:
        if verdict is Verdict.COMMITTED:
            with pytest.raises(NeedsOperator):
                control_entry.prepare(control, publication, revision)
            assert not state.exists()
        else:
            control_entry.prepare(control, publication, revision)
            recovered = ControlHandoff.model_validate_json(state.read_bytes())
            assert recovered.generation == handoff.generation
            assert recovered.build == handoff.build
            assert recovered.attempt == last_attempt
            assert recovered.backup.capture is not None
        if publication is None:
            qualify.assert_not_called()
        else:
            qualify.assert_called_once_with(control.host, publication)


def test_control_backup_never_connects_using_a_different_guests_binding(tmp_path: Path) -> None:
    folder = tmp_path / "executor-tls" / "control"
    folder.mkdir(parents=True)
    facts = {"origin": "https://fixture.invalid", "node": "pve", "storage": "pbs", "vmid": 160, "hostname": "another-guest"}
    (folder / "guest.json").write_text(json.dumps(facts))
    with (
        patch.object(control_entry, "DEPLOYMENT", tmp_path),
        patch.object(control_entry, "gethostname", return_value="this-guest"),
        patch.object(control_entry.GuestBackup, "connect") as connect,
        pytest.raises(Stopped),
    ):
        control_entry.backup_binding()
    connect.assert_not_called()


@pytest.mark.parametrize("error", [ProxyError("Proxy did not answer."), Timeout("Docker response timed out.")])
def test_control_unit_retries_without_logging_host_error_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    state = tmp_path / "control-release.json"
    state.touch()
    with (
        patch.object(control_entry, "STATE", state),
        patch.object(control_entry.sys, "argv", ["control-entry", "resume"]),
        patch.object(control_entry.sys, "stdin", StringIO("{}\n{}\n")),
        patch.object(control_entry, "ControlRoles"),
        patch.object(control_entry.docker, "DockerClient"),
        patch.object(control_entry, "ContainerHost"),
        patch.object(control_entry, "installed_control"),
        patch.object(control_entry, "resume", side_effect=error),
        pytest.raises(SystemExit) as failure,
    ):
        control_entry.main()
    assert failure.value.code == EX_TEMPFAIL
    journal = capsys.readouterr().err
    assert journal
    assert str(error) not in journal


def test_worker_failure_is_not_logged_as_a_release_hold() -> None:
    actor = "Control administrator"
    hold = RefreshWaiting(RELEASE_HELD, actor)
    worker = RefreshWaiting("A private value from the failed worker", actor)

    assert control_entry.journal_reason(hold, "resume") == RELEASE_HELD
    reason = control_entry.journal_reason(worker, "resume")
    assert reason != RELEASE_HELD
    assert str(worker) not in reason


def test_wait_writeback_failure_omits_host_error_details(capsys: pytest.CaptureFixture[str]) -> None:
    failure = ContainerHostRefused("A private value from the writeback response")
    control = Mock(clean=str)
    control.request.side_effect = failure

    control_entry.record_wait(control, Mock(generation="fixture-request"), Waiting("The proxy is still checking the route."))

    journal = capsys.readouterr().err
    assert journal
    assert str(failure) not in journal


def test_refused_cleanup_does_not_replace_the_saved_control_result() -> None:
    pending = Mock()
    saved = pending.handoff.finished
    saved.move.error = "The candidate did not pass its check."
    pending.move.side_effect = ContainerHostRefused("Docker refused to remove the candidate.")
    control = Mock(clean=str)
    with patch.object(control_entry, "PendingControlMove", return_value=pending), pytest.raises(NeedsOperator) as failure:
        control_entry.resume(control)
    assert saved.move.error in str(failure.value)
    pending.save.assert_not_called()


def test_a_control_result_refusal_records_the_reason_on_the_same_request() -> None:
    control = Mock(clean=str)
    pending = Mock()
    pending.move.return_value = Mock(), Verdict.COMMITTED
    error = Stopped("The serving data differs from the release result.")
    with (
        patch.object(control_entry, "PendingControlMove", return_value=pending),
        patch.object(control_entry, "record_result", side_effect=error),
        pytest.raises(Stopped) as stopped,
    ):
        control_entry.resume(control)

    assert stopped.value is error
    _, action, payload = control.request.call_args.args
    assert action == "wait"
    assert payload["generation"] == pending.handoff.generation
    assert payload["reason"] == str(error)


def test_control_cancel_keeps_retrying_if_docker_times_out_during_readback() -> None:
    pending = Mock()
    pending.handoff.finished = None
    pending.move.side_effect = Cancelled(PutBack())
    control = Mock(clean=str)
    error = Timeout("Docker did not answer during readback.")
    control.serving.side_effect = error
    with patch.object(control_entry, "PendingControlMove", return_value=pending), pytest.raises(Timeout) as failure:
        control_entry.resume(control)
    assert failure.value is error
    pending.save.assert_not_called()


@pytest.mark.parametrize("permission_reads", [1, 3])
def test_control_cancel_seen_at_the_close_check_never_calls_the_close(tmp_path: Path, permission_reads: int) -> None:
    state = tmp_path / "control-release.json"
    state.touch()
    pending = Mock()
    control = Mock()
    control.request.side_effect = [
        *({"refusal": None, "cancelled": False} for _ in range(permission_reads - 1)),
        {"refusal": RELEASE_HELD, "cancelled": True},
    ]
    close = Mock()
    result = ControlResult(Mock(outcome=Outcome.NOT_UPDATED), None)

    def move(_lanes: object, witness: Witness, *, permission: Callable[[str], str | None]) -> tuple[ControlResult, Verdict]:
        if not witness.cancel_asked():
            for _ in range(permission_reads):
                permission(pending.handoff.generation)
            close()
        return result, Verdict.ABANDONED

    pending.move.side_effect = move
    with (
        patch.object(control_entry, "STATE", state),
        patch.object(control_entry, "PendingControlMove", return_value=pending),
        patch.object(control_entry, "Lanes"),
        patch.object(control_entry, "record_result", return_value={"request": 42}) as record,
    ):
        assert control_entry.resume(control)

    close.assert_not_called()
    record.assert_called_once_with(control, pending.handoff.generation, result, Verdict.ABANDONED)
    assert not state.exists()


def test_a_cancel_crossing_writeback_returns_to_the_shared_move_after_an_interruption() -> None:
    move = MoveResult(
        product="launchplane",
        lane="production",
        build="control:qualified",
        web_address=control_entry.ADDRESS,
        outcome=Outcome.CHECK_FAILED,
        container_receiving_visitors="earlier",
    )
    pending = Mock()
    control = Mock()
    lost = Timeout("The gate reply was lost.")
    cancellation_seen: list[bool] = []

    def lose_gate_reply(_lanes: object, witness: Witness, **_options: object) -> tuple[ControlResult, Verdict]:
        cancellation_seen.append(witness.cancel_asked())
        if not cancellation_seen[-1]:
            return ControlResult(move, None), Verdict.NONE
        pending.handoff.model_copy.assert_called_once_with(update={"finished": None})
        pending.save.assert_called_once_with(pending.handoff.model_copy.return_value)
        raise lost

    pending.move.side_effect = lose_gate_reply
    with (
        patch.object(control_entry, "PendingControlMove", return_value=pending),
        patch.object(control_entry, "Lanes"),
        patch.object(control_entry, "record_result", return_value={"request": None}),
        patch.object(control_entry, "record_wait") as record,
        pytest.raises(Timeout),
    ):
        control_entry.resume(control)
    assert cancellation_seen == [False, True]
    record.assert_called_once_with(control, pending.handoff, lost)


@pytest.mark.parametrize(
    ("serving", "failure", "door", "works"),
    [
        ("new", None, Door.ANSWERING, True),
        ("earlier", None, Door.ANSWERING, False),
        ("new", "HTTP 503", Door.ANSWERING, False),
        ("new", None, Door.FAILED, False),
        ("new", ContainerHostError("Docker did not answer."), Door.ANSWERING, False),
    ],
)
def test_a_wait_for_a_person_says_whether_the_new_version_was_just_seen_working(
    monkeypatch: pytest.MonkeyPatch, serving: str, failure: str | Exception | None, door: Door, *, works: bool
) -> None:
    control, handoff = Mock(clean=str), Mock(generation="fixture-request", build="new")
    control.serving.return_value.build = serving
    if isinstance(failure, Exception):
        control.read_lane.side_effect = failure
    control.read_lane.return_value.web_address_failure = failure
    control.is_working = partial(control_entry.InstalledControl.is_working, control)
    monkeypatch.setattr(control_entry, "nginx_door", Mock(return_value=door))
    error = NeedsOperator("The active container differs from the route.")
    control_entry.record_wait(control, handoff, error)
    control.request.assert_called_once_with(
        control.serving.return_value.container,
        "wait",
        {"generation": "fixture-request", "reason": str(error), "actor": "Control administrator", "works": works},
    )


def test_a_control_failure_can_be_recorded_while_the_earlier_worker_is_down() -> None:
    control = Mock()
    control.host.prove_control_roles.side_effect = ContainerHostRefused("The earlier worker is stopped.")
    control.request.return_value = {"request": 42}
    result = ControlResult(
        MoveResult(
            product="launchplane",
            lane="production",
            build="control:qualified",
            web_address=control_entry.ADDRESS,
            outcome=Outcome.NOT_UPDATED,
            container_receiving_visitors="earlier",
        ),
        None,
    )

    assert control_entry.record_result(control, "fixture-request", result, Verdict.NONE) == control.request.return_value
    assert control.request.call_args.args[1] == "finish"


def test_control_stop_behind_the_closed_door_keeps_the_failure_for_the_administrator() -> None:
    control = Mock()
    control.serving.side_effect = Waiting("The fixture door is closed.")
    reason = "The fixture could not remove the old container."
    pending = Mock()
    pending.handoff.finished = None
    with pytest.raises(NeedsOperator) as failure:
        control_entry.terminal_stop(control, pending, Stopped(reason))
    control.serving.assert_called_once_with()
    assert reason in str(failure.value)


def test_control_resume_restarts_its_existing_private_proxy(tmp_path: Path) -> None:
    requested = tmp_path / "private"
    requested.mkdir()
    (requested / "production-sign-in.json").write_text(json.dumps({"web_base_url": "https://control.example.invalid"}))
    host = Mock()
    proxy = host.find_container.return_value
    proxy.id = "private-proxy"
    proxy.status = "exited"
    port = 19443
    proxy.attrs = {"HostConfig": {"PortBindings": {"443/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}}}

    def start(_name: str, _witness: object) -> None:
        proxy.status = "running"

    host.start_part.side_effect = start
    with patch.object(control_entry, "DEPLOYMENT", tmp_path):
        installed = control_entry.installed_control(host, resuming=True)
    host.start_part.assert_called_once()
    assert installed.proxy.control_port == port


@pytest.mark.parametrize(
    ("state", "swaps"),
    [("due", True), ("current", False), ("failed before", False), ("no image", False), ("not answering", False)],
)
def test_the_own_proxy_is_replaced_only_when_it_can_be_judged(monkeypatch: pytest.MonkeyPatch, state: str, *, swaps: bool) -> None:
    host, replaced = Mock(), Mock()
    host.images.has_image.return_value = state != "no image"
    bad = frozenset(["site"] if state == "not answering" else [])
    for name, value in {
        "wanted_proxy": Mock(return_value=PROXY),
        "is_current": Mock(return_value=state == "current"),
        "failed_proxy": Mock(return_value=Mock() if state == "failed before" else None),
        "runs_as": Mock(return_value=True),
        "read_own_answers": Mock(return_value=Answers({}, frozenset(), bad)),
        "replace_proxy": replaced,
    }.items():
        monkeypatch.setattr(control_entry, name, value)
    control_entry.update_own_proxy(host, Mock())
    assert replaced.called == swaps


@pytest.mark.parametrize("problem", [SwapFailed("no answer"), ContainerHostError("away"), ProxyError("no routes")])
@pytest.mark.parametrize("serves", [True, False])
def test_after_a_failed_proxy_update_the_release_goes_on_only_once_the_old_proxy_serves(
    monkeypatch: pytest.MonkeyPatch, problem: Exception, *, serves: bool
) -> None:
    host = Mock()
    host.secrets_seen.return_value = frozenset()
    answers = Mock(return_value=Answers({}, frozenset(), frozenset([] if serves else ["site"])))
    for name, value in {
        "is_current": Mock(side_effect=problem),
        "wanted_proxy": Mock(return_value=PROXY),
        "settle": Mock(),
        "sleep": Mock(),
        "read_own_answers": answers,
    }.items():
        monkeypatch.setattr(control_entry, name, value)
    with nullcontext() if serves else pytest.raises(BarrierBusy):
        control_entry.update_own_proxy(host, Mock())


@pytest.mark.parametrize("went_back", [True, False])
def test_the_request_hears_once_that_the_proxy_went_back(*, went_back: bool) -> None:
    control = Mock()
    left = Mock() if went_back else None
    control.host.find_container.return_value = left
    move = MoveResult(
        product="launchplane",
        lane="production",
        build="new",
        web_address="site",
        container_receiving_visitors="web",
        outcome=Outcome.SWITCHED,
    )
    result = ControlResult(move, None)
    control_entry.record_result(control, "generation", result, Verdict.COMMITTED)
    [(_container, action, said)] = [call.args for call in control.request.call_args_list]
    assert (action, said["proxy_went_back"]) == ("finish", went_back)
    if left is not None:
        left.rename.assert_called_once_with("launchplane-proxy-failed")


def test_a_public_name_the_proxy_does_not_serve_counts_as_no_answer() -> None:
    route = LoadedRoute("web", RouteStatus.ENABLED, public_host="own.example")

    def why(name: str, _container: str) -> PageFailure | None:
        return PageFailure(PageState.DOWN, "404") if name == "own.example" else None

    proxy = Mock(read=Mock(return_value=ProxySeen(True, True, loaded={control_entry.ADDRESS: route})), why_control_health_fails=why)
    answers = control_entry.read_own_answers(proxy)
    assert (answers.good, answers.bad) == ({control_entry.ADDRESS}, {"own.example"})


@pytest.mark.parametrize(("phase", "returned", "swaps"), [("checked", False, True), (None, False, False), ("checked", True, False)])
def test_the_proxy_is_swapped_only_behind_back_soon_and_the_door_is_proven_again(
    phase: str | None, *, returned: bool, swaps: bool
) -> None:
    update, renewed = Mock(), Mock()
    lanes = Lanes(Mock(), Mock(), control_door=Mock(update_proxy=update))
    lanes.control_barrier = Mock(return_value=renewed)
    barrier = Mock(receipt=Mock(return_value=phase and Mock(phase=phase)))
    lanes.open_control_door(Mock(), barrier, "web", returned=returned)
    assert update.called == swaps
    barrier.open_door.assert_called_once_with(returned=returned)
    # What is asked of the door later in the release goes through the proxy that stands there now.
    assert (barrier.door is renewed.door) == swaps


OWN = "registry.example/launchplane"
BEFORE_THAT, EARLIER, NEW, HELD = (f"{OWN}@sha256:{letter * 64}" for letter in "abcd")
OTHERS = "registry.example/shop@sha256:" + "e" * 64


def finish_release(tmp_path: Path, outcome: Outcome, client: Mock) -> int:
    state = tmp_path / "control-release.json"
    state.touch()
    pending = Mock()
    pending.handoff.configure_mock(build=NEW, original=Mock(build=EARLIER))
    move = Mock(move=Mock(outcome=outcome))
    pending.move.return_value = (move, Verdict.COMMITTED)
    control = Mock()
    control.host.configure_mock(client=client, address="fixture", images=HostImages(client, "fixture", Mock()))
    client.api.images.return_value = [{"Id": name, "RepoDigests": [name]} for name in (BEFORE_THAT, EARLIER, NEW, HELD, OTHERS)]
    client.api.containers.return_value = [
        {"Names": [f"/{name}"], "Image": image, "ImageID": image, "State": state, "Labels": {}, "Mounts": []}
        | {"NetworkSettings": {"Networks": {}}}
        for name, image, state in (("web", NEW, "running"), ("old-updater", HELD, "exited"))
    ]

    def record(*_details: object) -> dict[str, int]:
        client.images.remove.assert_not_called()
        return {"request": 1}

    with (
        patch.object(control_entry, "STATE", state),
        patch.object(control_entry, "SOURCE", tmp_path / "source"),
        patch.object(control_entry, "PendingControlMove", return_value=pending),
        patch.object(control_entry, "Lanes"),
        patch.object(control_entry, "fetch_own_proxy"),
        patch.object(control_entry, "record_result", side_effect=record),
    ):
        result = control_entry.resume(control)
    assert not state.exists()
    return result


def test_a_recorded_release_leaves_the_version_that_serves_and_the_one_before_it(tmp_path: Path) -> None:
    client = Mock()
    assert finish_release(tmp_path, Outcome.SWITCHED, client) == 0
    client.images.remove.assert_called_once_with(BEFORE_THAT)


@pytest.mark.parametrize("outcome", [Outcome.PUBLIC_CHECK_FAILED, Outcome.CHECK_FAILED, Outcome.NOT_UPDATED, Outcome.UNCHANGED])
def test_a_release_that_did_not_bring_a_new_version_removes_nothing(tmp_path: Path, outcome: Outcome) -> None:
    client = Mock()
    finish_release(tmp_path, outcome, client)
    client.images.remove.assert_not_called()


@pytest.mark.parametrize("failing", ["api.images", "images.remove"])
@pytest.mark.parametrize("error", [Timeout("No answer."), APIError("In use.")])
def test_a_release_still_counts_when_an_old_image_cannot_be_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failing: str, error: Exception
) -> None:
    client = Mock()
    client.configure_mock(**{f"{failing}.side_effect": error})
    assert finish_release(tmp_path, Outcome.SWITCHED, client) == 0
    assert "The next release tries again." in capsys.readouterr().err
