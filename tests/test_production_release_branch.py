import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.odoo.production.bed_pass import BedPass

RELEASE = Path(__file__).resolve().parents[1] / "deploy/odoo/production/release"
PASSED = "refs/heads/bed-suite-passed"


def git(folder: Path, *arguments: str, stdin: str | None = None) -> str:
    command = ["git", "-c", "user.name=Proof", "-c", "user.email=proof@example.invalid", "-C", str(folder), *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True, input=stdin).stdout.strip()  # noqa: S603


def commit(folder: Path, message: str) -> str:
    git(folder, "commit", "--allow-empty", "-m", message)
    return git(folder, "rev-parse", "HEAD")


def receipt(folder: Path, revision: str, record: str, publication: str = "") -> str:
    blob = git(folder, "hash-object", "-w", "--stdin", stdin=record + "\n")
    contents = f"100644 blob {blob}\tbed-suite-pass\n"
    if publication:
        image = git(folder, "hash-object", "-w", "--stdin", stdin=publication + "\n")
        contents += f"100644 blob {image}\tbed-suite-image\n"
    tree = git(folder, "mktree", stdin=contents)
    return git(folder, "commit-tree", tree, "-p", revision, "-m", "Suite receipt")


def test_reader_refuses_a_count_only_one_case_receipt(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    revision = commit(tmp_path, "Suite source")
    marker = receipt(tmp_path, revision, f"{revision} nightly-run-abcdefgh 1 1 0 0")

    result = subprocess.run([RELEASE, "--bed-pass-revision", tmp_path, marker], capture_output=True, text=True, check=False)  # noqa: S603

    assert result.returncode == 1
    assert not result.stdout


def qualify(folder: Path, revision: str, publication: str) -> str:
    test = "tests/test_bed_example.py::test_the_site_works"
    details: BedPass = {
        "revision": revision,
        "run": "nightly-run-fixture1",
        "collection": {test: []},
        "passed": [test],
        "skipped": {},
    }
    marker = receipt(folder, revision, json.dumps(details), publication)
    git(folder, "update-ref", PASSED, marker)
    return marker


@pytest.mark.parametrize(
    "invalid", [None, "different_request", "missing_digest", "marker_on_main", "rewritten_main", "newer_serving", "same_build"]
)
def test_a_host_request_selects_the_published_image_of_the_exact_passed_build(tmp_path: Path, invalid: str | None) -> None:
    git(tmp_path, "init", "-b", "main")
    serving = commit(tmp_path, "Serving build")
    test = tmp_path / "tests" / "test_bed_example.py"
    test.parent.mkdir()
    test.touch()
    git(tmp_path, "add", test.relative_to(tmp_path).as_posix())
    tested = commit(tmp_path, "Tested build")
    newer = commit(tmp_path, "A newer build")
    registry = "ghcr.io/example/control"
    image = f"{registry}@sha256:{'a' * 64}"
    run_number, attempt_number = 304, 2
    marker = qualify(tmp_path, tested, "" if invalid == "missing_digest" else f"{run_number} {attempt_number} {image}")
    if invalid == "marker_on_main":
        git(tmp_path, "update-ref", "refs/heads/main", marker)
    if invalid == "rewritten_main":
        git(tmp_path, "update-ref", "refs/heads/main", serving)
    requested = newer if invalid == "different_request" else tested
    original = {"newer_serving": newer, "same_build": tested}.get(invalid or "", serving)

    result = subprocess.run(  # noqa: S603
        [sys.executable, RELEASE.with_name("bed_pass.py"), "--requested-build", tmp_path, registry, requested, original],
        capture_output=True,
        text=True,
        check=False,
    )
    if invalid is None:
        assert result.returncode == 0
        assert result.stdout.split() == [tested, str(run_number), str(attempt_number), image]
    else:
        assert result.returncode == 1
        assert not result.stdout


def executable(path: Path, code: str) -> None:
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + code)
    path.chmod(0o755)


@pytest.mark.parametrize("unit_state, saved", [("disabled", False), ("", False), ("enabled", True)])
def test_control_release_requires_boot_recovery_and_resumes_saved_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_state: str, *, saved: bool
) -> None:
    deployment = tmp_path / "odoo"
    production = deployment / "production"
    production.mkdir(parents=True)
    private = deployment / "private"
    private.mkdir()
    if saved:
        (private / "control-release.json").touch()
    command = production / "control-move"
    shutil.copy2(RELEASE.with_name("control-move"), command)
    shutil.copy2(RELEASE.with_name("door.sh"), production)
    tools = tmp_path / "tools"
    tools.mkdir()
    docker_called = tmp_path / "docker-called"
    started = tmp_path / "started"
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("DOCKER_CALLED", str(docker_called))
    monkeypatch.setenv("SYSTEMCTL_STARTED", str(started))
    monkeypatch.setenv("BOOT_UNIT_STATE", unit_state)
    executable(tools / "docker", 'touch "$DOCKER_CALLED"; exit 1')
    executable(tools / "flock", "exit 0")
    executable(
        tools / "systemctl",
        r"""case "$*" in
    start\ *) printf '%s\n' "${@: -1}" > "$SYSTEMCTL_STARTED" ;;
    *ActiveState*) echo inactive ;;
    *UnitFileState*production-release.timer) echo disabled ;;
    *UnitFileState*) printf '%s\n' "$BOOT_UNIT_STATE" ;;
    *) exit 1 ;;
esac""",
    )

    result = subprocess.run([command, "1" * 40], capture_output=True, text=True, check=False)  # noqa: S603

    assert not docker_called.exists()
    if saved:
        assert result.returncode == 0
        service = RELEASE.with_name("launchplane-control-move.service")
        assert started.read_text().strip() == service.name
    else:
        assert result.returncode != 0
        assert not started.exists()


@pytest.mark.parametrize("main_after_pull", ["unchanged", "advanced", "rewritten", "publishing_rerun"])
def test_only_the_passed_main_commit_reaches_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_after_pull: str
) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    for file in ("deploy/odoo/production/compose.yaml", "src/launchplane/git_host.py", "tests/test_bed_example.py"):
        path = remote / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        git(remote, "add", file)
    serving = commit(remote, "Serving")
    passed = commit(remote, "Passed the bed suite")
    tip = commit(remote, "New main tip")
    git(remote, "switch", "--detach", serving)
    outside = commit(remote, "Outside main")
    git(remote, "branch", "outside", outside)
    git(remote, "switch", "main")
    ahead = git(remote, "commit-tree", git(remote, "rev-parse", "HEAD^{tree}"), "-p", tip, "-m", "Main advances during pull")

    install = tmp_path / "install"
    runner = install / "deploy/odoo/offline-backups/runner"
    runner.mkdir(parents=True)
    (install / "deploy/odoo/.env").write_text(f"LAUNCHPLANE_PRODUCTION_REVISION={serving}\n")
    release = install / "production-release"
    shutil.copy2(RELEASE, release)
    scripts = tmp_path / "bin"
    scripts.mkdir()
    visits = tmp_path / "lookups"
    selected = tmp_path / "selected"
    image = "sha256:" + "1" * 64
    monkeypatch.setenv("PATH", f"{scripts}:{os.environ['PATH']}")
    for key, value in {
        "LAUNCHPLANE_RELEASE_GIT": str(remote),
        "LAUNCHPLANE_RELEASE_REPOSITORY": "cbusillo/launchplane-next",
        "LAUNCHPLANE_RELEASE_IMAGE": "ghcr.io/cbusillo/launchplane-next",
        "SERVING": serving,
        "PASSED": passed,
        "IMAGE": image,
        "VISITS": str(visits),
        "SELECTED": str(selected),
    }.items():
        monkeypatch.setenv(key, value)
    executable(scripts / "flock", "")
    executable(scripts / "install", 'if [[ $1 == -d ]]; then mkdir -p "${@: -1}"; fi')
    executable(scripts / "systemctl", "")
    (runner / "serving-revision").write_text(serving)
    production = install / "deploy/odoo/production"
    production.mkdir()
    (production / "git-host.py").touch()
    shutil.copy2(RELEASE.with_name("host_files.py"), production)
    shutil.copy2(RELEASE.with_name("host_files.py"), runner)
    shutil.copy2(RELEASE.with_name("control-backup.py"), production)
    shutil.copy2(RELEASE.with_name("bed_pass.py"), runner)
    shutil.copy2(RELEASE.with_name("bed_pass.py"), production)
    (production / "quiet.yaml").touch()
    shutil.copy2(RELEASE, production / "release")
    executable(production.parent / "upgrade-offline", "exit 1")
    executable(
        scripts / "docker",
        """
case "$1:$*" in
    compose:"compose ps -q odoo") [[ -n ${WEB_STOPPED:-} ]] || echo web ;;
    compose:"compose ps -aq odoo") echo maintenance; printf '%s\n' "${WEB_IDS-web}" ;;
    inspect:*com.docker.compose.oneoff*) printf '%s\n' "${WEB_IDS-web}" ;;
    run:*)
        printf '%s\n' "${@: -1}" >> "$VISITS"
        if [[ ${LOOKUP_ERROR:-} ]]; then exit 1; fi
        if [[ ${NO_PUBLISHER:-} ]]; then exit 0; fi
        printf '42 3 %s@%s\n' "$LAUNCHPLANE_RELEASE_IMAGE" "$IMAGE"
        ;;
    --config:*)
        [[ ${@: -1} == "$LAUNCHPLANE_RELEASE_IMAGE@$IMAGE" ]]
        if [[ -n ${MOVE_MARKER_AFTER_PULL:-} ]]; then
            git -C "$LAUNCHPLANE_RELEASE_GIT" update-ref refs/heads/bed-suite-passed "$MOVE_MARKER_AFTER_PULL"
        fi
        if [[ -n ${MAIN_AFTER_PULL:-} ]]; then
            git -C "$LAUNCHPLANE_RELEASE_GIT" update-ref refs/heads/main "$MAIN_AFTER_PULL"
        fi
        ;;
    inspect:*launchplane.run-attempt*) printf '%s 42 3\n' "$PASSED" ;;
    inspect:*org.opencontainers.image.revision*) [[ ${@: -1} == web ]] && printf '%s\n' "$SERVING" || exit 1 ;;
    inspect:*) printf '%s\n' "$IMAGE" ;;
    *) exit 1 ;;
esac
""",
    )
    executable(
        runner / "upgrade-offline",
        """
if [[ ${BACKUP_WAIT:-} ]]; then exit 75; fi
if [[ ${PREFLIGHT_BROKEN:-} ]]; then exit 1; fi
state=$LAUNCHPLANE_UPGRADE_DIRECTORY/offline-backups
if [[ $1 == --restore ]]; then
    if [[ ${RESTORE_FAILS:-} ]]; then exit 1; fi
    rm "$state/pending"
    touch "$state/recovered"
    exit 0
fi
if [[ ${SIGN_IN_INTERRUPTED:-} ]]; then
    mkdir -p "$state/upgrade-12345678"
    touch "$state/upgrade-12345678/production-release"
    echo upgrade-12345678 > "$state/pending"
    exit 75
fi
printf '%s\n' "$3" > "$SELECTED"
printf "LAUNCHPLANE_PRODUCTION_REVISION=%s\n" "$3" > "$LAUNCHPLANE_UPGRADE_DIRECTORY/.env"
""",
    )

    subprocess.run([release], check=True)  # noqa: S603
    assert not visits.exists() and not selected.exists()

    cache = runner.parent / "release.git"
    cache.mkdir()
    git(cache, "init", "--bare")
    git(cache, "fetch", str(remote), "refs/heads/outside:refs/heads/outside")
    git(remote, "update-ref", PASSED, outside)
    subprocess.run([release], check=True)  # noqa: S603
    assert not visits.exists() and not selected.exists()
    assert not list(runner.parent.glob("*refused"))

    status = runner.parents[1] / "private/release-status/bed-pass-refused"
    assert status.is_file()
    required = "tests/test_bed_example.py::test_running"
    optional = "tests/test_bed_example.py::test_optional"
    record = {
        "revision": passed,
        "run": "nightly-run-abcdefgh",
        "collection": {required: [], optional: ["dedicated fixture absent"]},
        "passed": [required],
        "skipped": {optional: "dedicated fixture absent"},
    }
    good = receipt(remote, passed, json.dumps(record))
    for marker in (
        passed,
        receipt(remote, passed, f"{passed} nightly-run-abcdefgh 1 1 0 0"),
        receipt(remote, passed, json.dumps(record | {"revision": tip})),
        receipt(remote, passed, json.dumps(record | {"skipped": {}})),
        receipt(remote, passed, json.dumps(record | {"skipped": {optional: "not a declared fixture"}})),
        receipt(remote, passed, json.dumps(record), f"42 0 ghcr.io/cbusillo/launchplane-next@{image}"),
        receipt(remote, passed, json.dumps(record), f"42 3 ghcr.io/cbusillo/other-image@{image}"),
    ):
        git(remote, "update-ref", PASSED, marker)
        result = subprocess.run([release], capture_output=True, text=True, check=True)  # noqa: S603
        assert marker in result.stderr
        assert status.is_file() and not visits.exists() and not selected.exists()
    git(remote, "update-ref", PASSED, good)
    monkeypatch.setenv("WEB_STOPPED", "1")
    for ambiguous in ("", "web\nsecond"):
        monkeypatch.setenv("WEB_IDS", ambiguous)
        assert subprocess.run([release], check=False).returncode != 0  # noqa: S603
        assert not visits.exists() and not selected.exists()
    monkeypatch.delenv("WEB_IDS")
    monkeypatch.setenv("SERVING", tip)
    subprocess.run([release], check=True)  # noqa: S603
    assert not visits.exists() and not selected.exists()

    monkeypatch.setenv("SERVING", serving)
    clock = tmp_path / "clock"
    executable(scripts / "date", f"cat {clock}")
    lookup_time = tmp_path / "lookup-time"
    executable(scripts / "stat", f"cat {lookup_time}")
    clock.write_text("10000")
    lookup_time.write_text("10000")
    monkeypatch.setenv("LOOKUP_ERROR", "1")
    result = subprocess.run([release], check=False)  # noqa: S603
    assert result.returncode != 0
    monkeypatch.delenv("LOOKUP_ERROR")
    monkeypatch.setenv("NO_PUBLISHER", "1")
    subprocess.run([release], check=True)  # noqa: S603
    assert visits.read_text().splitlines() == [passed]

    clock.write_text("10030")
    subprocess.run([release], check=True)  # noqa: S603
    lookup_time.write_text(clock.read_text())
    clock.write_text("10060")
    subprocess.run([release], check=True)  # noqa: S603
    assert visits.read_text().splitlines() == [passed] * 2

    clock.write_text("10090")
    monkeypatch.delenv("NO_PUBLISHER")
    monkeypatch.setenv("MOVE_MARKER_AFTER_PULL", outside)
    subprocess.run([release], check=True)  # noqa: S603
    assert visits.read_text().splitlines() == [passed] * 3
    assert not selected.exists() and not list(runner.parent.glob("*refused"))

    monkeypatch.delenv("MOVE_MARKER_AFTER_PULL")
    (runner.parent / "public-lookup").unlink()
    git(remote, "update-ref", PASSED, good)
    monkeypatch.setenv("BACKUP_WAIT", "1")
    subprocess.run([release], check=True)  # noqa: S603
    assert visits.read_text().splitlines() == [passed] * 4
    assert not selected.exists() and not list(runner.parent.glob("*refused"))
    monkeypatch.delenv("BACKUP_WAIT")
    (runner.parent / "public-lookup").unlink()
    monkeypatch.setenv("SIGN_IN_INTERRUPTED", "1")
    monkeypatch.setenv("RESTORE_FAILS", "1")
    interrupted = subprocess.run([release], check=False)  # noqa: S603
    assert interrupted.returncode == 1
    assert (runner.parent / "pending").exists()
    monkeypatch.delenv("RESTORE_FAILS")
    subprocess.run([release], check=True)  # noqa: S603
    assert (runner.parent / "recovered").exists()
    (runner.parent / "public-lookup").unlink()
    subprocess.run([release], check=True)  # noqa: S603
    assert len(visits.read_text().splitlines()) == 5
    assert not selected.exists()
    monkeypatch.delenv("SIGN_IN_INTERRUPTED")
    preflight = runner.parent / "preflight-refused"
    lookup = runner.parent / "public-lookup"
    preflight.write_text(f"{passed} {serving} 0\n")
    monkeypatch.setenv("PREFLIGHT_BROKEN", "1")
    assert subprocess.run([release], check=False).returncode == 1  # noqa: S603
    _, _, _, retry_at, delay = preflight.read_text().split()

    lookup.unlink()
    subprocess.run([release], check=True)  # noqa: S603
    assert len(visits.read_text().splitlines()) == 6
    assert not selected.exists()

    clock.write_text(retry_at)
    assert subprocess.run([release], check=False).returncode == 1  # noqa: S603
    _, _, _, next_retry, next_delay = preflight.read_text().split()
    assert int(next_delay) > int(delay)
    assert not selected.exists()

    clock.write_text(next_retry)
    monkeypatch.delenv("PREFLIGHT_BROKEN")
    preflight.write_text(f"{passed} {serving} 9999999999 {next_retry} {next_delay}\n")
    executable(scripts / "df", "echo Header; echo disk 0 0 999999999")
    executable(production.parent / "upgrade-offline", 'touch "$SELECTED.new"')
    (runner.parent / "public-lookup").unlink()
    pinned = main_after_pull == "publishing_rerun"
    if pinned:
        publication = f"42 3 ghcr.io/cbusillo/launchplane-next@{image}"
        git(remote, "update-ref", PASSED, receipt(remote, passed, json.dumps(record), publication))
        monkeypatch.setenv("LOOKUP_ERROR", "1")
    future = {"advanced": ahead, "rewritten": outside}.get(main_after_pull, tip)
    monkeypatch.setenv("MAIN_AFTER_PULL", future)
    subprocess.run([release], check=True)  # noqa: S603
    assert visits.read_text().splitlines() == [passed] * (7 if pinned else 8)
    assert git(remote, "rev-parse", "main") == future
    if main_after_pull == "rewritten":
        assert not selected.exists()
        return
    assert selected.read_text().strip() == passed
    assert not status.exists() and not preflight.exists()
    subprocess.run([runner / "upgrade-offline"], check=True)  # noqa: S603
    assert selected.with_suffix(".new").exists()
    assert (runner / "control-backup.py").read_bytes() == (production / "control-backup.py").read_bytes()
