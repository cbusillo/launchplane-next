import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests

from launchplane.control_release import backup_name, web_name
from tests.bed import ask_for_admission
from tests.website_builds import WEBSITE_B

pytestmark = [
    pytest.mark.skipif(not os.getenv("LAUNCHPLANE_SELF_PROOF"), reason="requires the isolated bed 3 self-release deployment"),
    pytest.mark.usefixtures("website_builds"),
]
DEPLOY = Path("/opt/launchplane-odoo/deploy/odoo")
STATE = DEPLOY / "self-state"
HOLDS = DEPLOY / "holds"
URL = "http://127.0.0.1:8701"
ROLE = "launchplane.control.role"


def run(*command: str, given: str | None = None) -> str:
    return subprocess.run(command, cwd=DEPLOY, input=given, capture_output=True, text=True, check=True, timeout=50).stdout.strip()  # noqa: S603


def sql(statement: str, **variables: int) -> str:
    arguments = [part for name, value in variables.items() for part in ("-v", f"{name}={value:d}")]
    return run(
        "docker",
        "exec",
        "-i",
        "launchplane-odoo-db-1",
        "sh",
        "-ec",
        "export PGPASSWORD=$(cat /run/secrets/postgres_password); "
        'exec psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d launchplane_odoo "$@"',
        "psql",
        *arguments,
        given=statement,
    )


def fingerprints() -> Counter[str]:
    rows = sql("""
        BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
        SET LOCAL TIME ZONE 'UTC';
        SELECT format('SELECT %L, md5(to_jsonb(t)::text) FROM %I.%I t', tablename, schemaname, tablename)
          FROM pg_catalog.pg_tables WHERE schemaname = 'public' ORDER BY tablename
        \\gexec
        COMMIT;
    """)
    return Counter(rows.splitlines())


def call(path: str, body: dict[str, str] | None = None, *, key: str = "") -> requests.Response:
    headers = {"Authorization": f"Bearer {os.environ['LAUNCHPLANE_TEST_BEARER']}"}
    if key:
        headers["Idempotency-Key"] = key
    return requests.request("GET" if body is None else "POST", URL + path, headers=headers, json=body, timeout=45)


def build(tag: str) -> str:
    return run("docker", "image", "inspect", "-f", "{{.Id}}", f"lp31-self:{tag}")


def serving() -> dict[str, str]:
    reply = requests.get(URL + "/launchplane/build", timeout=5)
    reply.raise_for_status()
    return reply.json()


def until(check: Callable[[], bool], seconds: int = 100) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, f"Timed out waiting for {check}"
        time.sleep(0.1)


def current_web() -> str:
    return (
        json.loads((STATE / "gate/routes/control.yml").read_text().split("\n", 1)[1])["http"]["services"]["control"]["loadBalancer"][
            "servers"
        ][0]["url"]
        .split("/")[2]
        .split(":")[0]
    )


def current_workers() -> list[str]:
    return run(
        "docker", "ps", "--filter", "status=running", "--filter", f"label={ROLE}=worker", "--format", "{{.Names}}"
    ).splitlines()


def bound(container: str) -> str:
    return run("docker", "inspect", "--format", "{{.Image}}", container)


@pytest.fixture(autouse=True)
def settled_site() -> None:
    def settled() -> bool:
        active = current_web()
        webs = run("docker", "ps", "--filter", f"label={ROLE}=web", "--format", "{{.Names}}").splitlines()
        workers = current_workers()
        return webs == [active] and workers == [active.replace("lp-web-", "lp-worker-", 1)] and serving_after_restart(bound(active))

    until(settled, seconds=60)
    assert run("docker", "inspect", "-f", "{{.State.Running}}", "launchplane-odoo-worker-1") == "false"


def release_ids() -> set[int]:
    return {int(n) for n in sql("SELECT id FROM launchplane_request WHERE product='launchplane' AND lane='testing';").splitlines()}


def ended(number: int) -> dict[str, Any]:
    result: dict[str, Any] = {}

    def terminal() -> bool:
        nonlocal result
        try:
            reply = call(f"/requests/{number}")
        except requests.ConnectionError:
            return False
        if reply.status_code in (502, 503, 504):
            return False
        reply.raise_for_status()
        result = reply.json()
        return result["stands"] in {"done", "failed", "cancelled", "replaced"}

    until(terminal, seconds=240)
    return result


@contextmanager
def hold(point: str, target: str = "control") -> Generator[Path]:
    marker = HOLDS / point
    reached = marker.with_suffix(".reached")
    assert not marker.exists() and not reached.exists()
    marker.write_text(target)
    try:
        yield reached
    finally:
        marker.unlink(missing_ok=True)
        reached.unlink(missing_ok=True)


def kill_container(name: str) -> None:
    pid = int(run("docker", "inspect", "-f", "{{.State.Pid}}", name))
    assert pid > 1
    os.kill(pid, signal.SIGKILL)
    until(lambda: int(run("docker", "inspect", "-f", "{{.State.Pid}}", name)) != pid, seconds=30)


def kill_host() -> None:
    pid = int(run("systemctl", "show", "--value", "--property=MainPID", "launchplane-control-host"))
    assert pid > 1
    os.kill(pid, signal.SIGKILL)
    until(lambda: int(run("systemctl", "show", "--value", "--property=MainPID", "launchplane-control-host")) != pid, seconds=30)


class Visitors:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.answers: list[str] = []
        self.unavailable = 0
        self.overlap: list[list[str]] = []
        self.visits = 0

    def observe(self) -> None:
        while not self.stop.is_set():
            try:
                current = serving()["build"]
                self.visits += 1
                if self.answers[-1:] != [current]:
                    self.answers.append(current)
            except requests.RequestException, ValueError, KeyError:
                self.unavailable += 1
            workers = current_workers()
            if len(workers) > 1:
                self.overlap.append(workers)
            self.stop.wait(0.06)


@contextmanager
def observe_workers() -> Generator[None]:
    [initial] = current_workers()
    with tempfile.TemporaryFile(mode="w+") as events:
        command = [
            "docker",
            "events",
            "--since",
            str(time.time()),
            "--filter",
            f"label={ROLE}=worker",
            "--filter",
            "event=start",
            "--filter",
            "event=die",
            "--format",
            "{{.Action}} {{.Actor.Attributes.name}}",
        ]
        process = subprocess.Popen(command, stdout=events, stderr=subprocess.PIPE, text=True)  # noqa: S603
        try:
            yield
            assert process.poll() is None
        finally:
            process.terminate()
            process.communicate(timeout=10)
        events.seek(0)
        live = {initial}
        for line in events:
            action, name = line.split()
            if action == "die":
                live.discard(name)
            else:
                assert not live, f"{name} started while {live} was running"
                live.add(name)
        assert live == set(current_workers())


@contextmanager
def watch() -> Generator[tuple[str, Visitors]]:
    name = "self-route-watch-" + uuid4().hex[:12]
    run(
        "docker",
        "run",
        "-d",
        "--network",
        "none",
        "--name",
        name,
        "-v",
        f"{STATE}/gate/routes:/routes:ro",
        "busybox:1.37",
        "inotifyd",
        "-",
        "/routes:y",
    )
    visitors = Visitors()
    observer = threading.Thread(target=visitors.observe)
    try:
        until(lambda: bool(run("docker", "exec", name, "sh", "-c", "grep -l '^inotify' /proc/1/fdinfo/* || true")))
        observer.start()
        until(lambda: bool(visitors.answers))
        with observe_workers():
            yield name, visitors
            assert observer.is_alive(), "The independent visitor stopped before the release finished."
    finally:
        visitors.stop.set()
        if observer.ident:
            observer.join(timeout=15)
            assert not observer.is_alive()
        run("docker", "rm", "-f", name)


def verify_records(before: Counter[str]) -> None:
    missing = before - fingerprints()
    assert not missing, Counter(key.split("|")[0] for key in missing)


def renamed(name: str) -> int:
    return sum(line.split()[-1:] == ["control.yml"] for line in run("docker", "logs", name).splitlines())


def late_attachment(web: str, value: str) -> int:
    script = f"""
entry = env["ir.attachment"].create({{"name": "control snapshot witness", "raw": {value.encode()!r}, "type": "binary"}})
env.cr.commit()
print(entry.id)
"""
    return int(
        run(
            "docker",
            "exec",
            "-i",
            web,
            "sh",
            "-ec",
            "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error",
            given=script,
        )
    )


def check_attachment(web: str, number: int, value: str) -> None:
    script = f'assert bytes(env["ir.attachment"].browse({number}).raw) == {value.encode()!r}'
    run(
        "docker",
        "exec",
        "-i",
        web,
        "sh",
        "-ec",
        "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error",
        given=script,
    )


def control_resources() -> tuple[str, set[str]]:
    slots = run("docker", "ps", "-a", "--filter", f"label={ROLE}", "--format", "{{.ID}} {{.Names}}")
    artifacts = {str(path.relative_to(STATE)) for folder in ("backups", "sealed", "results") for path in (STATE / folder).iterdir()}
    return "\n".join(sorted(slots.splitlines())), artifacts


def admission_backend() -> int:
    return int(
        sql(
            "SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted AND objsubid=2 AND classid=2 "
            "AND objid=hashtext('launchplane/testing')::oid;"
        )
    )


def backend_is_gone(backend: int) -> bool:
    return sql("SELECT count(*) FROM pg_stat_activity WHERE pid=:'backend'::int;", backend=backend) == "0"


def kill_at(victim: str, ids: set[int]) -> None:
    if victim == "host":
        kill_host()
    elif victim == "web":
        kill_container(current_web())
    elif victim == "candidate":
        [number] = ids
        generation = call(f"/requests/{number}").json()["generation"]
        kill_container(web_name(generation))
    else:
        [worker] = current_workers()
        kill_container(worker)


def resume_restore(container: str, pid: int) -> None:
    def running() -> bool:
        return bool(run("docker", "ps", "-q", "--filter", f"id={container}"))

    if not running():
        return
    try:
        run(
            "docker",
            "exec",
            container,
            "sh",
            "-c",
            'if test "$(cat /proc/$1/comm 2>/dev/null)" = psql; then kill -CONT "$1" || :; fi',
            "resume",
            str(pid),
        )
    except subprocess.CalledProcessError:
        if running():
            raise


def hold_sql_restore(name: str, stack: ExitStack) -> None:
    def stopped() -> bool:
        if not run("docker", "ps", "-q", "--filter", f"name=^/{name}$"):
            return False
        command = """
for file in /proc/[0-9]*/comm; do
    read -r process < "$file" 2>/dev/null || continue
    test "$process" = psql || continue
    pid=${file#/proc/}; pid=${pid%/comm}
    grep -aqF dump.sql "/proc/$pid/cmdline" || continue
    kill -STOP "$pid" || continue
    grep -q '^State:[[:space:]]*T' "/proc/$pid/status" || continue
    echo "$pid"
    break
done
"""
        try:
            observed = run("docker", "exec", name, "sh", "-c", command)
        except subprocess.CalledProcessError:
            if run("docker", "ps", "-q", "--filter", f"name=^/{name}$"):
                raise
            return False
        if not observed:
            return False
        pid = int(observed)
        stack.callback(resume_restore, run("docker", "inspect", "-f", "{{.Id}}", name), pid)
        sys.stdout.write(f"Observed the native psql restore of dump.sql at PID {pid} inside {name}.\n")
        return True

    until(stopped, seconds=120)


def wait_for_cut(point: str, posted: Future[requests.Response], marker: Path | None, stack: ExitStack) -> None:
    if point == "restore-running":
        reply = posted.result()
        assert reply.status_code == 202
        hold_sql_restore("lp-check-" + reply.json()["generation"], stack)
    elif point == "saved":
        reply = posted.result()
        assert reply.status_code == 202
        assert ended(reply.json()["id"])["stands"] == "done"
    else:
        assert marker is not None
        until(marker.is_file, seconds=160)


def check_new_pair(number: int, candidate: str, key: str, old: str) -> None:
    result = ended(number)
    assert (result["stands"], result["release_verdict"]) == ("done", "committed"), result
    assert serving()["build"] == candidate
    until(lambda: len(current_workers()) == 1 and bound(current_workers()[0]) == candidate)
    assert bound(current_web()) == candidate
    revision = run("docker", "image", "inspect", "-f", '{{index .Config.Labels "org.opencontainers.image.revision"}}', candidate)
    assert serving()["revision"] == revision
    receipt_name = backup_name(result["generation"], candidate)
    assert result["answer"]["backup"] == receipt_name
    switched = [event for event in result["events"] if event["action"] and event["action"]["to"] == current_web()]
    credited = [event for event in switched if event["outcome"] and (event["outcome"]["made"] or event["outcome"]["read_back_at"])]
    assert len(credited) == 1, switched
    receipt = json.loads((STATE / "results" / f"{receipt_name}.json").read_text())
    assert (receipt["request"], receipt["build"], receipt["source_build"]) == (number, candidate, old)
    assert receipt["worker_attempt"] > 0
    with (STATE / "sealed" / f"{receipt_name}.zip").open("rb") as archive:
        assert hashlib.file_digest(archive, "sha256").hexdigest() == receipt["archive_sha256"]
    status, replay = ask_for_admission(
        "/lanes/launchplane/testing/move", {"build": candidate}, headers={"Idempotency-Key": key}, timeout=45
    )
    assert status == 202 and replay["id"] == number, replay


def check_post(posted: Future[requests.Response], point: str, victim: str) -> None:
    try:
        reply = posted.result()
    except requests.ConnectionError:
        reply = None
    if reply is None or reply.status_code in (502, 503, 504):
        assert victim == "web" and point in ("before-commit", "after-commit")
    else:
        assert reply.status_code == 202, reply.text


def check_late_writes(number: int, attachment: int, other_request: int, value: str) -> None:
    release = ended(number)
    receipt = json.loads((STATE / "results" / f"{release['answer']['backup']}.json").read_text())
    assert other_request > receipt["last_request_id"] and attachment > receipt["last_attachment_id"]
    check_attachment(current_web(), attachment, value)
    assert ended(other_request)["stands"] == "done"


def independent_writes(point: str, ids: set[int]) -> Callable[[], None]:
    if point == "self-backup-published":
        [number] = ids
        value = uuid4().hex
        attachment = late_attachment(current_web(), value)
        other = call("/lanes/executor-proof/website/move", {"build": WEBSITE_B}, key=value)
        assert other.status_code == 202
        return partial(check_late_writes, number, attachment, other.json()["id"], value)
    if point == "self-no-worker":
        assert not current_workers()
        accepted = call("/lanes/executor-proof/website/move", {"build": WEBSITE_B}, key=str(uuid4()))
        assert accepted.status_code == 202 and accepted.json()["stands"] == "waiting"
        number = accepted.json()["id"]

        def recovered() -> None:
            assert ended(number)["stands"] == "done"

        return recovered
    if point == "saved":
        [number] = ids
        saved = ended(number)

        def unchanged() -> None:
            assert ended(number) == saved
            status, next_move = ask_for_admission("/lanes/executor-proof/website/move", {"build": WEBSITE_B}, timeout=45)
            assert status == 202 and ended(next_move["id"])["stands"] == "done", next_move

        return unchanged
    return lambda: None


@pytest.mark.parametrize(
    ("point", "victim"),
    [
        ("before-commit", "web"),
        ("after-commit", "web"),
        ("before-commit", "worker"),
        ("after-commit", "worker"),
        ("self-before-backup", "worker"),
        ("self-backup-writing", "worker"),
        ("self-backup-published", "worker"),
        ("self-before-restore", "host"),
        ("restore-running", "host"),
        ("self-restored", "host"),
        ("self-private-web-created", "host"),
        ("self-before-verification-receipt", "host"),
        ("self-verification-published", "host"),
        ("self-before-switch", "candidate"),
        ("self-before-rename", "worker"),
        ("self-after-rename", "worker"),
        ("self-before-rename", "web"),
        ("self-after-rename", "web"),
        ("self-before-worker-stop", "host"),
        ("self-no-worker", "host"),
        ("self-new-worker", "host"),
        ("self-before-web-retire", "host"),
        ("self-after-web-retire", "host"),
        ("self-before-result", "worker"),
        ("saved", "worker"),
        ("saved", "web"),
    ],
)
def test_control_release_survives_one_kill(point: str, victim: str) -> None:
    old = serving()["build"]
    candidate = build("b" if old == build("a") else "a")
    before_ids = release_ids()
    before = fingerprints()
    key = str(uuid4())
    rollback = (point, victim) == ("before-commit", "web")
    resources = control_resources() if rollback else None
    old_worker = current_workers()
    assert len(old_worker) == 1
    with watch() as (monitor, visitors), ThreadPoolExecutor(max_workers=1) as pool:
        with ExitStack() as stack:
            marker = None
            if point == "self-after-rename":
                stack.enter_context(hold("self-before-worker-stop"))
            if point not in ("restore-running", "saved"):
                target = "testing.launchplane.test" if point in ("before-commit", "after-commit") else "control"
                marker = stack.enter_context(hold(point, target))
            posted = pool.submit(call, "/lanes/launchplane/testing/move", {"build": candidate}, key=key)
            wait_for_cut(point, posted, marker, stack)
            ids = release_ids() - before_ids
            assert len(ids) == (0 if point == "before-commit" else 1)
            check_writes = independent_writes(point, ids)
            backend = admission_backend() if rollback else None
            sys.stdout.write(f"Cut {point}: admitted {sorted(ids)}, renames {renamed(monitor)}, workers {current_workers()}.\n")
            sys.stdout.flush()
            kill_at(victim, ids)
            if backend is not None:
                until(partial(backend_is_gone, backend))
                assert release_ids() == before_ids
        check_post(posted, point, victim)
        if rollback:
            until(lambda: bool(current_workers()) and serving_after_restart(old))
            assert release_ids() == before_ids and control_resources() == resources
        else:
            [number] = release_ids() - before_ids
            check_new_pair(number, candidate, key, old)
        check_writes()
        until(lambda: bool(visitors.answers) and visitors.answers[-1] == (old if rollback else candidate))
        assert renamed(monitor) == int(not rollback)
        assert not visitors.overlap, visitors.overlap
        assert visitors.answers == ([old] if rollback else [old, candidate]), visitors.answers
        if victim != "web":
            assert not visitors.unavailable, visitors.unavailable
        verify_records(before)
        sys.stdout.write(
            f"{point}, {victim} killed: {int(not rollback)} renames; {visitors.visits} visits, "
            f"{visitors.unavailable} unavailable. {sum(before.values())} previous rows intact.\n"
        )


def serving_after_restart(build_id: str) -> bool:
    try:
        return serving()["build"] == build_id
    except requests.RequestException:
        return False


@pytest.mark.parametrize(
    ("tag", "reason"),
    [
        ("incompatible", "module upgrade for launchplane"),
        ("schema", "change the control database schema"),
        ("broken-worker", "candidate executor could not take up"),
    ],
)
def test_incompatible_candidate_is_refused_with_original_pair_and_records_intact(tag: str, reason: str) -> None:
    old = serving()
    before = fingerprints()
    [worker] = current_workers()
    with watch() as (monitor, visitors):
        reply = call("/lanes/launchplane/testing/move", {"build": build(tag)}, key=str(uuid4()))
        assert reply.status_code == 202, reply.text
        result = ended(reply.json()["id"])
        assert result["stands"] == "failed" and result["release_verdict"] == "none", result
        assert reason in result["error"]
        assert renamed(monitor) == 0 and serving() == old
        assert current_workers() == [worker] and not visitors.overlap and not visitors.unavailable
        verify_records(before)


def test_damage_to_verified_backup_refuses_the_switch_and_preserves_the_only_serving_pair() -> None:
    old = serving()["build"]
    candidate = build("b" if old == build("a") else "a")
    before = fingerprints()
    [original_worker] = current_workers()
    with watch() as (monitor, visitors), ExitStack() as cleanup:
        with hold("self-before-switch") as marker:
            posted = call("/lanes/launchplane/testing/move", {"build": candidate}, key=str(uuid4()))
            assert posted.status_code == 202, posted.text
            accepted = posted.json()
            until(marker.is_file, seconds=150)
            key = backup_name(accepted["generation"], candidate)
            archive = STATE / "sealed" / f"{key}.zip"
            preserved = archive.with_suffix(".preserved")
            os.link(archive, preserved)
            cleanup.callback(preserved.replace, archive)
            damaged = archive.with_suffix(".damaged")
            damaged.write_bytes(b"deliberately damaged verification copy")
            damaged.chmod(0o444)
            damaged.replace(archive)
        result = ended(accepted["id"])
        assert result["stands"] == "failed" and result["release_verdict"] == "none", result
        assert "backup changed after verification" in result["error"]
        assert renamed(monitor) == 0 and serving()["build"] == old and current_workers() == [original_worker]
        assert not visitors.overlap and not visitors.unavailable
        verify_records(before)


@pytest.mark.parametrize("point", ["self-before-switch", "self-after-rename"])
def test_cancel_at_the_control_gate_returns_the_result_of_the_actual_rename(point: str) -> None:
    old = serving()["build"]
    candidate = build("b" if old == build("a") else "a")
    committed = point == "self-after-rename"
    with watch() as (monitor, visitors), ExitStack() as recovery:
        if committed:
            recovery.enter_context(hold("self-before-worker-stop"))
        with hold(point) as marker:
            posted = call("/lanes/launchplane/testing/move", {"build": candidate}, key=str(uuid4()))
            assert posted.status_code == 202, posted.text
            number = posted.json()["id"]
            until(marker.is_file, seconds=150)
            assert renamed(monitor) == int(committed)
            if committed:
                # The host gate still holds its lock until the command completes.
                kill_container(current_workers()[0])
                until(lambda: serving_after_restart(candidate))
            cancelled = call(f"/requests/{number}/cancel", {})
            assert cancelled.status_code == (409 if committed else 202), cancelled.text
        recovery.close()
        result = ended(number)
        assert result["stands"] == ("done" if committed else "cancelled"), result
        assert result["release_verdict"] == ("committed" if committed else "abandoned")
        assert renamed(monitor) == int(committed)
        assert not visitors.overlap and not visitors.unavailable


def test_an_unstaged_local_image_cannot_be_deployed_with_control_credentials() -> None:
    existing = bound("launchplane-odoo-db-1")
    original = serving()
    [worker] = current_workers()
    with watch() as (monitor, _visitors):
        posted = call("/lanes/launchplane/testing/move", {"build": existing}, key=str(uuid4()))
        assert posted.status_code == 202
        result = ended(posted.json()["id"])
        assert result["stands"] == "failed" and "published Launchplane images" in result["error"]
        assert renamed(monitor) == 0 and serving() == original and current_workers() == [worker]


def test_another_request_for_the_serving_build_keeps_the_actual_web_and_creates_no_backup() -> None:
    actual = serving()
    web = current_web()
    before = control_resources()
    with watch() as (monitor, _visitors):
        posted = call("/lanes/launchplane/testing/move", {"build": actual["build"]}, key=str(uuid4()))
        assert posted.status_code == 202
        result = ended(posted.json()["id"])
        assert result["answer"]["outcome"] == "unchanged" and result["answer"]["container_receiving_visitors"] == web
        assert result["answer"]["backup"] is None and renamed(monitor) == 0
    assert control_resources() == before


def test_a_backup_without_a_working_odoo_request_cannot_start_a_candidate_or_switch_the_site() -> None:
    old = serving()
    candidate = build("b" if old["build"] == build("a") else "a")
    generation = str(uuid4())
    key = backup_name(generation, candidate)
    archive = STATE / "backups" / f"{key}.zip"
    result = STATE / "results" / f"{key}.json"
    source = next((STATE / "sealed").glob("*.zip"))
    before = release_ids()
    with watch() as (monitor, _visitors):
        try:
            os.link(source, archive)
            until(result.is_file)
            assert "No working Odoo request" in json.loads(result.read_text())["refused"]
            assert not run("docker", "ps", "-aq", "--filter", f"name=^/{web_name(generation)}$")
            assert release_ids() == before and serving() == old and renamed(monitor) == 0
        finally:
            archive.unlink(missing_ok=True)
            result.unlink(missing_ok=True)


def test_host_restart_after_rename_keeps_old_executor_until_the_proxy_loads_the_candidate() -> None:
    old = serving()["build"]
    candidate = build("b" if old == build("a") else "a")
    [original_worker] = current_workers()
    held_config = STATE / "gate" / "routes" / "held-self-release.toml"
    key = str(uuid4())
    with watch() as (monitor, visitors):
        with held_config.open("x") as stream:
            stream.write("[")
        try:
            reply = call("/lanes/launchplane/testing/move", {"build": candidate}, key=key)
            assert reply.status_code == 202
            number = reply.json()["id"]
            until(lambda: renamed(monitor) == 1, seconds=180)
            assert serving()["build"] == old and bound(current_web()) == candidate
            kill_host()
            until(lambda: run("systemctl", "show", "--value", "--property=ActiveState", "launchplane-control-host") == "active")
            status, work = ask_for_admission("/lanes/executor-proof/website/move", {"build": WEBSITE_B}, timeout=45)
            assert status == 202 and ended(work["id"])["stands"] == "done", work
            assert current_workers() == [original_worker] and serving()["build"] == old
            assert call(f"/requests/{number}").json()["stands"] == "working"
        finally:
            held_config.unlink(missing_ok=True)
        check_new_pair(number, candidate, key, old)
        until(lambda: visitors.answers[-1:] == [candidate])
        assert renamed(monitor) == 1
        assert visitors.answers == [old, candidate] and not visitors.unavailable and not visitors.overlap


def test_repeating_enrollment_cannot_promote_a_different_build() -> None:
    original = serving()
    before = control_resources()
    different = build("b" if original["build"] == build("a") else "a")
    with watch() as (monitor, _visitors):
        run(sys.executable, str(DEPLOY / "self" / "host.py"), "--bootstrap", different)
        assert serving() == original and renamed(monitor) == 0
        assert control_resources() == before


def test_missing_filestore_payload_refuses_the_restore_and_leaves_the_original_serving() -> None:
    old = serving()
    candidate = build("b" if old["build"] == build("a") else "a")
    value = uuid4().hex
    number = late_attachment(current_web(), value)
    payload = sql("SELECT store_fname FROM ir_attachment WHERE id=:'attachment'::integer;", attachment=number)
    assert payload
    before = fingerprints()
    with watch() as (monitor, visitors), ExitStack() as cleanup:
        with hold("self-before-restore") as marker:
            reply = call("/lanes/launchplane/testing/move", {"build": candidate}, key=str(uuid4()))
            assert reply.status_code == 202
            row = reply.json()
            until(marker.is_file)
            original = STATE / "backups" / (backup_name(row["generation"], candidate) + ".zip")
            preserved = original.with_suffix(".preserved")
            os.link(original, preserved)
            cleanup.callback(preserved.replace, original)
            damaged = original.with_suffix(".damaged")
            cleanup.callback(damaged.unlink, missing_ok=True)
            with zipfile.ZipFile(original) as source, zipfile.ZipFile(damaged, "w") as copy:
                excluded = "filestore/" + payload
                assert excluded in source.namelist()
                for entry in source.infolist():
                    if entry.filename != excluded:
                        copy.writestr(entry, source.read(entry))
            damaged.chmod(0o644)
            damaged.replace(original)
        result = ended(row["id"])
        assert result["stands"] == "failed" and "no readable file" in result["error"]
        assert serving() == old and renamed(monitor) == 0 and not visitors.unavailable and not visitors.overlap
        check_attachment(current_web(), number, value)
        verify_records(before)
