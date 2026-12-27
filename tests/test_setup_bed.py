import errno
import json
import os
import socket
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, nullcontext
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import chain, count, repeat
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.parse import urlunsplit

import pytest
import requests

from tests import backup_fixture, bed, bed_odoo, bed_setup, conftest
from tests.backup_fixture import BED_ALLOCATION, BED_BEARER_FILE, MANAGED_BED


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, "control read", stderr="guard is busy\n"),
        subprocess.TimeoutExpired("control read", 1, stderr=b"guard is busy with disposable-test-bearer\n"),
    ],
)
def test_control_failure_reports_stderr_without_the_test_bearer(
    monkeypatch: pytest.MonkeyPatch, failure: subprocess.CalledProcessError | subprocess.TimeoutExpired
) -> None:
    monkeypatch.setenv("LAUNCHPLANE_TEST_BEARER", "disposable-test-bearer")
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))

    with pytest.raises(type(failure)) as failed:
        bed.on_control("control read")

    assert failed.value is failure
    notes = "\n".join(failed.value.__notes__)
    assert "guard is busy" in notes
    assert "disposable-test-bearer" not in notes


@pytest.mark.parametrize(
    "failure", [OSError(errno.EHOSTUNREACH, "No route to host"), URLError(OSError(errno.EHOSTUNREACH, "No route to host"))]
)
def test_request_progress_recovers_after_a_dropped_connection(monkeypatch: pytest.MonkeyPatch, failure: OSError) -> None:
    done = {"stands": "done", "answer": {"outcome": "switched"}}
    read = Mock(side_effect=[failure, (200, done)])
    monkeypatch.setattr(bed, "ask", read)

    assert bed.request_ended(41, seconds=1) == done
    assert [called.args for called in read.call_args_list] == [("/requests/41",)] * 2


@pytest.fixture
def elapsed(monkeypatch: pytest.MonkeyPatch) -> Callable[[], float]:
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        if now > bed.REQUEST_LIMIT_SECONDS + 1:
            pytest.fail("Polling outlived the request limit.")

    def clock() -> float:
        return now

    monkeypatch.setattr(bed, "time", SimpleNamespace(monotonic=clock, sleep=sleep))
    return clock


def test_request_progress_deadline_reports_the_connection_error(
    monkeypatch: pytest.MonkeyPatch, elapsed: Callable[[], float]
) -> None:
    failure = URLError(OSError(errno.EHOSTUNREACH, "No route to host"))
    read = Mock(side_effect=failure)
    monkeypatch.setattr(bed, "ask", read)

    with pytest.raises(URLError, match="No route to host") as expired:
        bed.request_ended(41, seconds=0.2)

    assert elapsed() == pytest.approx(0.2)
    assert expired.value is failure
    assert "request 41" in " ".join(expired.value.__notes__)
    assert [called.kwargs["timeout"] for called in read.call_args_list] == pytest.approx([0.2, 0.1])


STAMP = "2026-01-01T00:00:00"
STEP = {"attempt": 1, "at": STAMP, "did": "start original"}
WORKING = {"id": 41, "stands": "working", "asked_at": STAMP, "events": [STEP]}


@pytest.mark.parametrize(
    "progress",
    [
        {"events": [STEP, STEP]},
        {"events": [STEP | {"outcome": {"at": STAMP}}]},
        {"events": [STEP | {"outcome": {"read_back_at": STAMP}}]},
        {"attempts": [{"number": 1}]},
    ],
)
def test_request_can_finish_after_the_original_deadline(
    monkeypatch: pytest.MonkeyPatch, elapsed: Callable[[], float], progress: dict[str, object]
) -> None:
    def poll(path: str, *_args: object, **_kwargs: object) -> tuple[int, Mapping[str, object]]:
        if path == "/move":
            return 202, {"id": 41}
        if elapsed() > bed.REQUEST_WAIT_SECONDS:
            return 200, WORKING | {"stands": "done", "answer": {"outcome": "switched"}}
        return 200, WORKING | progress if elapsed() > bed.REQUEST_WAIT_SECONDS / 2 else WORKING

    monkeypatch.setattr(bed, "ask", poll)
    assert bed.ask_and_wait("/move", {}) == (200, {"outcome": "switched"})


@pytest.mark.parametrize("state", ["working", "waiting"], ids=["worker-died", "waiting-for-person"])
def test_a_stalled_request_reports_its_last_step_and_history(
    monkeypatch: pytest.MonkeyPatch, elapsed: Callable[[], float], state: str
) -> None:
    events = [STEP | {"did": "prepare volume"}, STEP]
    actor = "Director" if state == "waiting" else "Lane worker"
    stalled = WORKING | {"events": events, "stands": state, "next_actor": actor}

    def poll(_path: str, *, timeout: float) -> tuple[int, Mapping[str, object]]:
        assert 0 < timeout <= bed.REQUEST_WAIT_SECONDS - elapsed()
        return 200, stalled | {"retry_at": elapsed()}

    monkeypatch.setattr(bed, "ask", poll)
    with pytest.raises(AssertionError) as expired:
        bed.request_ended(41)
    assert elapsed() == pytest.approx(bed.REQUEST_WAIT_SECONDS)
    assert "start original" in str(expired.value).splitlines()[0]
    assert bed.event_timeline(stalled) in str(expired.value)


@pytest.mark.parametrize("limit", [None, 1.0, 600.0], ids=["repeating-step", "short-caller-budget", "update-budget"])
def test_even_repeated_progress_has_a_deadline(
    monkeypatch: pytest.MonkeyPatch, elapsed: Callable[[], float], limit: float | None
) -> None:
    cap = limit or bed.REQUEST_LIMIT_SECONDS
    interval = min(bed.REQUEST_WAIT_SECONDS, cap) / 2

    def poll(_path: str, *, timeout: float) -> tuple[int, Mapping[str, object]]:
        assert 0 < timeout <= cap - elapsed()
        return 200, WORKING | {"events": [STEP] * (1 + int(elapsed() / interval))}

    monkeypatch.setattr(bed, "ask", poll)
    with pytest.raises(AssertionError, match="start original"):
        bed.request_ended(41, seconds=limit)
    assert elapsed() == pytest.approx(cap)


@pytest.mark.parametrize("status", [404, 503])
def test_request_progress_reports_http_errors_without_retrying(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    read = Mock(return_value=(status, {"error": "request endpoint unavailable"}))
    monkeypatch.setattr(bed, "ask", read)

    with pytest.raises(AssertionError, match=str(status)):
        bed.request_ended(41, seconds=1)

    read.assert_called_once()


def test_request_progress_does_not_retry_an_http_error_with_an_unreadable_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = Mock(closed=False)
    body.read.side_effect = ConnectionResetError("Connection reset")
    error = HTTPError("http://bed.example/requests/41", 503, "Unavailable", Message(), body)
    open_request = Mock(side_effect=error)
    monkeypatch.setattr(bed, "LAUNCHPLANE_URL", "http://bed.example")
    monkeypatch.setattr(bed.urllib.request, "urlopen", open_request)

    with pytest.raises(HTTPError) as failed:
        bed.request_ended(41, seconds=1)

    assert failed.value is error
    open_request.assert_called_once()


def test_request_progress_reports_an_unknown_standing(monkeypatch: pytest.MonkeyPatch) -> None:
    read = Mock(return_value=(200, {"stands": "unexpected"}))
    monkeypatch.setattr(bed, "ask", read)

    with pytest.raises(ValueError, match="unexpected"):
        bed.request_ended(41, seconds=1)

    read.assert_called_once()


def test_lane_change_is_not_resent_after_a_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    send = Mock(side_effect=URLError(OSError(errno.EHOSTUNREACH, "No route to host")))
    monkeypatch.setattr(bed, "ask", send)

    with pytest.raises(URLError, match="No route to host"):
        bed.ask_and_wait("/lanes/example/testing/move", {"run": 1})

    send.assert_called_once()


def test_bed_clients_keep_host_headers_when_name_lookups_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    class EchoHost(BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"host": self.headers["Host"]}).encode())

    resolve = socket.getaddrinfo
    control_name = "lp-tb300.shiny"
    scratch_name = "lp-tb300-host.shiny"

    def refuse_native_name(host: str) -> str:
        raise socket.gaierror(socket.EAI_NONAME, host)

    def resolve_numeric_only(host: str, port: int, *args: int) -> Sequence[tuple[int, int, int, str, object]]:
        if host != "127.0.0.1":
            raise socket.gaierror(socket.EAI_NONAME, host)
        return resolve(host, port, *args)

    with HTTPServer(("127.0.0.1", 0), EchoHost) as server:

        def origin(host: str) -> str:
            return urlunsplit(("http", f"{host}:{server.server_port}", "", "", ""))

        monkeypatch.setattr(socket, "getaddrinfo", resolve_numeric_only)
        monkeypatch.setattr(socket, "gethostbyname", refuse_native_name)
        monkeypatch.setenv("LAUNCHPLANE_URL", f"http://{control_name}:8701")
        monkeypatch.setenv("LAUNCHPLANE_SCRATCH_ADDRESS", scratch_name)
        monkeypatch.setenv(BED_ALLOCATION, "00000000-0000-4000-8000-000000000003")
        monkeypatch.setenv("LAUNCHPLANE_CONTROL_SHELL", "lp-control-tb300")
        monkeypatch.setenv("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch-tb300")
        monkeypatch.setattr(bed, "LAUNCHPLANE_URL", origin(control_name))
        monkeypatch.setattr(backup_fixture.Bed, "verify", Mock(return_value={control_name: "127.0.0.1", scratch_name: "127.0.0.1"}))
        monkeypatch.delenv(BED_BEARER_FILE, raising=False)
        monkeypatch.setenv("no_proxy", "*")
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with ExitStack() as session:
                conftest.pytest_configure(Mock(add_cleanup=session.callback))
                assert bed.ask("/requests") == (200, {"host": f"{control_name}:{server.server_port}"})
                reply = requests.get(origin(control_name), timeout=3)
                assert reply.json() == {"host": f"{control_name}:{server.server_port}"}
                assert socket.gethostbyname(scratch_name) == "127.0.0.1"
                status, _, body = bed.read_page("testing.fixture.test", origin=origin(scratch_name))
                assert (status, json.loads(body)) == (200, {"host": "testing.fixture.test"})
                with pytest.raises(socket.gaierror):
                    bed.read_page("testing.fixture.test", origin=origin("another.invalid"))
            with pytest.raises(socket.gaierror):
                socket.getaddrinfo(control_name, server.server_port)
            with pytest.raises(socket.gaierror):
                socket.gethostbyname(scratch_name)

        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("label", ["00000000-0000-4000-8000-000000000001", ""])
def test_first_bed_lookup_refuses_a_wrong_allocation_before_connecting(label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BED_ALLOCATION, label)
    monkeypatch.setenv("LAUNCHPLANE_URL", "http://lp-tb300.shiny:8701")
    monkeypatch.setenv("LAUNCHPLANE_CONTROL_SHELL", "lp-control-tb300")
    monkeypatch.setenv("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch-tb300")
    monkeypatch.setenv("LAUNCHPLANE_SCRATCH_ADDRESS", "lp-tb300-host.shiny")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(bed, "LAUNCHPLANE_URL", "http://lp-tb300.shiny:8701")
    monkeypatch.setattr(backup_fixture, "on_bed", Mock(return_value="00000000-0000-4000-8000-000000000002"))
    lookup = Mock(return_value=[])
    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    with bed.resolve_bed_clients():
        socket.getaddrinfo("independent.invalid", 80)
        lookup.assert_called_once_with("independent.invalid", 80)
        lookup.reset_mock()
        with pytest.raises(ValueError):
            bed.ask("/running")
        lookup.assert_not_called()


@pytest.mark.parametrize("reads", [["present"], ["", "previous-data"], ["", "", "old-website testing"]])
def test_bed_setup_refuses_leftovers_before_deployment(reads: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bed_setup.sys, "argv", ["setup-bed-tests"])
    monkeypatch.setattr(
        bed_setup.os,
        "environ",
        {
            "LAUNCHPLANE_URL": "http://bed.invalid:8701",
            "LAUNCHPLANE_SCRATCH_ADDRESS": "scratch.invalid",
        },
    )
    monkeypatch.setattr(backup_fixture, "on_bed", Mock(side_effect=reads))
    deploy = Mock()
    monkeypatch.setattr(bed_setup, "deploy", deploy)

    with pytest.raises(RuntimeError):
        bed_setup.main()

    deploy.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((503, {"error": "Deadline expired"}), "Deadline expired"),
        ((200, {"host_errors": {"scratch": "timeout"}}), "timeout"),
    ],
)
def test_passing_tests_do_not_qualify_a_bed_with_an_incomplete_inventory(
    answer: tuple[int, dict[str, object]], reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bed_setup, "issue_bearer", Mock(return_value="fake-watch-token"))
    monkeypatch.setattr(bed_setup, "prepare_people_site", Mock())
    monkeypatch.setattr(bed_setup.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))
    monkeypatch.setattr(bed, "ask", Mock(return_value=answer))
    elapsed = 0.0

    def expire_deadline(_pause: float) -> None:
        nonlocal elapsed
        elapsed += 30

    monkeypatch.setattr(bed, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=expire_deadline))
    revoke = Mock()
    monkeypatch.setattr(bed_setup, "revoke_bearer", revoke)

    with pytest.raises(AssertionError, match=reason):
        bed_setup.run_tests(["control"], {}, {"LAUNCHPLANE_CONTROL_CONTAINER": "web"}, ["tests"])

    revoke.assert_called_once()


@pytest.mark.parametrize("already_attached", [False, True])
def test_preparing_attachment_keeps_progress_out_of_shell_exports(
    already_attached: bool, capfd: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    progress = "Pulled the scratch storage image"
    for name in ("prepare-bed-host", "prepare-bed-storage"):
        script = scripts / name
        script.write_text(f"#!/bin/sh\necho '{progress}'\n")
        script.chmod(0o700)

    address = "scratch.test.shiny"
    docker_address = f"tcp://{address}:2396"

    def read_bed(_shell: list[str], command: str) -> str:
        if "/approved" in command:
            return "approved" if already_attached else ""
        if command.endswith("/address"):
            return docker_address
        if command.endswith("/storage"):
            return str(bed_setup.DATA)
        return ""

    monkeypatch.setattr(bed_setup, "ROOT", tmp_path)
    monkeypatch.setattr(bed_setup, "on_bed", read_bed)

    assert bed_setup.prepare_paired_host(["control"], ["scratch"], address, "scratch") == docker_address
    output = capfd.readouterr()
    assert output.out == ""
    assert progress in output.err


def test_nightly_setup_keeps_report_configuration_out_of_the_test_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = tmp_path / "bed-1.args"
    monkeypatch.setattr(bed_setup.os, "environ", {"LAUNCHPLANE_NIGHTLY_REPORTS": "1"})
    monkeypatch.setattr(sys, "argv", ["setup-bed-tests", "--", "uv", "run", "pytest", f"@{shard}"])
    monkeypatch.setattr(bed_setup, "deployed_settings", Mock(return_value={}))
    run = Mock(return_value=0)
    monkeypatch.setattr(bed_setup, "run_tests", run)

    assert bed_setup.main() == 0
    _, environment, _, command = run.call_args.args
    assert "LAUNCHPLANE_NIGHTLY_REPORTS" not in environment
    assert command[-1] == f"--report-log={shard.with_suffix('.jsonl')}"


def test_setup_command_does_not_inherit_the_exported_bearer_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BED_BEARER_FILE, "/previous/export")
    monkeypatch.setattr(bed_setup, "issue_bearer", Mock(return_value="fresh-fixture-key"))

    def prepare_site(_settings: dict[str, str]) -> None:
        assert BED_BEARER_FILE not in os.environ

    site = Mock(side_effect=prepare_site)
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(bed_setup, "prepare_people_site", site)
    monkeypatch.setattr(bed_setup.subprocess, "run", run)
    monkeypatch.setattr(bed_setup, "revoke_bearer", Mock())
    monkeypatch.setattr(bed, "read_running", Mock())

    assert bed_setup.run_tests(["control"], dict(os.environ), {"LAUNCHPLANE_CONTROL_CONTAINER": "web"}, ["tests"]) == 0
    site.assert_called_once()
    assert BED_BEARER_FILE not in run.call_args.kwargs["env"]


def test_required_skips_disqualify_setup_but_a_missing_dedicated_fixture_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "test_qualification.py"
    fixture.write_text(
        "import pytest\n"
        "from tests.bed import optional_bed_fixture\n"
        "@optional_bed_fixture(True, reason='requires a dedicated bed')\n"
        "def test_dedicated_fixture():\n"
        "    pytest.fail('the dedicated fixture should skip')\n"
        "def test_required_fixture():\n"
        "    pytest.skip('required fixture preparation failed')\n"
        "@optional_bed_fixture(True, reason='requires a dedicated bed')\n"
        "@pytest.mark.skipif(True, reason='required fixture unavailable')\n"
        "def test_both_fixtures():\n"
        "    pytest.fail('the required fixture was missing')\n"
    )
    missing_module = tmp_path / "test_missing_module.py"
    missing_module.write_text("import pytest\npytest.skip('required module unavailable', allow_module_level=True)\n")
    monkeypatch.setattr(bed_setup, "issue_bearer", Mock(return_value="fake-watch-token"))
    monkeypatch.setattr(bed_setup, "prepare_people_site", Mock())
    revoke = Mock()
    monkeypatch.setattr(bed_setup, "revoke_bearer", revoke)
    inventory = Mock()
    monkeypatch.setattr(bed, "read_running", inventory)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "--confcutdir", str(tmp_path)]
    env = os.environ | {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTEST_ADDOPTS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }

    def run(*tests: str) -> int:
        return bed_setup.run_tests(["control"], env, {"LAUNCHPLANE_CONTROL_CONTAINER": "web"}, [*command, *tests])

    dedicated = f"{fixture}::test_dedicated_fixture"
    assert run(f"{fixture}::test_required_fixture") == pytest.ExitCode.TESTS_FAILED
    assert run(f"{fixture}::test_both_fixtures") == pytest.ExitCode.TESTS_FAILED
    assert run(dedicated, str(missing_module)) == pytest.ExitCode.INTERRUPTED
    inventory.assert_not_called()
    assert run(dedicated) == pytest.ExitCode.OK
    inventory.assert_called_once()
    assert revoke.call_count == 4


@pytest.mark.parametrize(
    ("required_mark", "status"),
    [
        ("pytest.mark.skipif('True', reason='required fixture unavailable')", pytest.ExitCode.TESTS_FAILED),
        ("pytest.mark.skip(reason='required fixture unavailable')", pytest.ExitCode.TESTS_FAILED),
        ("pytest.mark.skipif('False', reason='required fixture unavailable')", pytest.ExitCode.OK),
    ],
)
def test_case_optional_skip_cannot_hide_a_required_module_skip(tmp_path: Path, required_mark: str, status: pytest.ExitCode) -> None:
    fixture = tmp_path / "test_required_module.py"
    fixture.write_text(
        "import pytest\n"
        "from tests.bed import optional_bed_fixture\n"
        f"pytestmark = {required_mark}\n"
        "@optional_bed_fixture(True, reason='dedicated fixture unavailable')\n"
        "def test_fixture():\n"
        "    pytest.fail('unavailable fixture ran')\n"
    )
    command = [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "--confcutdir", str(tmp_path), str(fixture)]
    env = os.environ | {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTEST_ADDOPTS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        MANAGED_BED: "1",
    }
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == status, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("allocated", "has_pending", "restores"),
    [
        pytest.param(True, True, True, id="restore-pending-before-deploy"),
        pytest.param(True, False, False, id="clean-bed-needs-no-restore"),
        pytest.param(False, True, False, id="unallocated-control-keeps-its-pending-upgrade"),
    ],
)
def test_setup_only_restores_a_pending_upgrade_on_a_verified_bed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allocated: bool, has_pending: bool, restores: bool
) -> None:
    state = tmp_path / "offline-backups"
    state.mkdir()
    pending = state / "pending"
    if has_pending:
        pending.touch()
    restore = tmp_path / "upgrade-offline"
    restore.write_text(
        '#!/bin/sh\nset -eu\ntest "$1" = --restore\ntest -f verified\nmv offline-backups/pending offline-backups/restored\n'
    )
    restore.chmod(0o755)
    control = tmp_path / ("lp-control-tb304" if allocated else "control")
    control.write_text('#!/bin/sh\nexec sh -c "$1"\n')
    control.chmod(0o755)
    monkeypatch.setattr(backup_fixture, "DEPLOY", str(tmp_path))

    def verify(_bed: backup_fixture.Bed) -> dict[str, str]:
        (tmp_path / "verified").touch()
        return {}

    monkeypatch.setattr(backup_fixture.Bed, "verify", verify)
    monkeypatch.setattr(bed_setup, "require_clean_bed", Mock())
    monkeypatch.setattr(bed_setup.sys, "argv", ["setup-bed-tests"])
    monkeypatch.setattr(
        bed_setup.os,
        "environ",
        {
            "LAUNCHPLANE_URL": "http://lp-tb304.shiny:8701" if allocated else "http://bed.invalid:8701",
            "LAUNCHPLANE_SCRATCH_ADDRESS": "lp-tb304-host.shiny" if allocated else "scratch.invalid",
            "LAUNCHPLANE_CONTROL_SHELL": str(control),
            "LAUNCHPLANE_SCRATCH_SHELL": "lp-scratch-tb304" if allocated else "scratch",
        },
    )

    def deploy(_env: dict[str, str]) -> dict[str, str]:
        assert pending.exists() is (has_pending and not restores)
        assert (state / "restored").exists() is restores
        raise RuntimeError("deploy began")

    monkeypatch.setattr(bed_setup, "deploy", deploy)
    with pytest.raises(RuntimeError, match="deploy began"):
        bed_setup.main()


def test_inventory_report_keeps_findings_and_route_error_for_an_unread_lane(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lane = {
        "product": "ledger",
        "lane": "testing",
        "findings": [
            {"subject": "db", "sentence": "Database readiness was not checked", "shown": "wrong"},
            {"subject": "db", "sentence": "Login check missed its deadline", "shown": "could not be read"},
        ],
    }
    route = {"web_address": "testing.ledger.test", "standing": "could not be read", "error": "The route probe did not finish"}
    body = {"read_at": "2026-12-19T10:00:00Z", "lanes": [lane], "web_addresses": [route]}
    unavailable = {"error": "The inventory deadline expired"}
    monkeypatch.setattr(bed, "ask", Mock(side_effect=[(503, unavailable), (200, body)]))
    readings = iter((10.0, 10.0, 11.2, 11.3, 13.8))
    monkeypatch.setattr(bed, "time", SimpleNamespace(monotonic=lambda: next(readings), sleep=Mock()))

    assert bed.read_running() == body
    for detail in (
        "2.500",
        "1.200",
        unavailable["error"],
        "ledger/testing",
        "Database readiness was not checked",
        "Login check missed its deadline",
        route["error"],
    ):
        assert detail in caplog.text


@pytest.mark.parametrize(
    ("unread", "detail"),
    [
        (
            {
                "lanes": [
                    {"product": "ledger", "lane": "testing", "findings": [{"shown": bed.Shown.UNREAD, "sentence": "db unread"}]}
                ]
            },
            "db unread",
        ),
        (
            {"web_addresses": [{"web_address": "testing.ledger.test", "standing": bed.Standing.UNREAD, "error": "route unread"}]},
            "route unread",
        ),
    ],
)
@pytest.mark.parametrize("recovers", [True, False])
def test_complete_inventory_retries_unread_observations_and_keeps_their_findings(
    monkeypatch: pytest.MonkeyPatch, unread: dict[str, object], detail: str, recovers: bool
) -> None:
    complete: dict[str, object] = {"read_at": "later", "lanes": [], "web_addresses": []}
    next_answer: object = (200, complete) if recovers else TimeoutError("last request timed out")
    ask = Mock(side_effect=[(200, unread), next_answer])
    readings = iter((0.0, 0.0, 0.2, 0.3, 0.5, 1.1, 1.2))
    monkeypatch.setattr(bed, "ask", ask)
    monkeypatch.setattr(bed, "time", SimpleNamespace(monotonic=lambda: next(readings), sleep=Mock()))

    if recovers:
        assert bed.read_running(complete=True, seconds=1) == complete
    else:
        with pytest.raises(AssertionError, match=detail) as error:
            bed.read_running(complete=True, seconds=1)
        assert "last request timed out" in str(error.value)
    assert ask.call_count == 2


def test_cleanup_can_read_parts_with_unread_routes_but_waits_for_missing_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"web_addresses": [{"web_address": "retired.test", "standing": bed.Standing.UNREAD, "error": "no instance"}]}
    ask = Mock(side_effect=[(200, answer | {"host_errors": {"scratch": "unavailable"}}), (200, answer)])
    monkeypatch.setattr(bed, "ask", ask)
    monkeypatch.setattr(bed.time, "sleep", Mock())

    assert bed.read_running(complete_parts=True) == answer
    assert ask.call_count == 2


@pytest.mark.parametrize(
    ("answers", "stops"),
    [
        ([None, ConnectionResetError, ConnectionRefusedError], True),
        ([None], False),
        ([ConnectionResetError], False),
    ],
)
def test_the_recorded_git_host_has_stopped_only_once_it_refuses_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[type[OSError] | None], stops: bool
) -> None:
    replies, clock = chain(answers, repeat(answers[-1])), count()

    def connect(*_address: object, **_options: object) -> Mock:
        if problem := next(replies):
            raise problem
        return Mock()

    def run(*_command: str, given: str) -> None:
        exec(given, {})  # noqa: S102

    monkeypatch.setattr("socket.create_connection", connect)
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    monkeypatch.setattr("time.sleep", Mock())
    monkeypatch.setattr(bed_odoo, "odoo_exec", run)
    monkeypatch.setattr(bed_odoo, "PUBLISHER", str(tmp_path))
    with nullcontext() if stops else pytest.raises(SystemExit, match="did not stop"):
        bed_odoo.stop_recorded_git_host()
