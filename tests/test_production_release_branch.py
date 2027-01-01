import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.odoo.production.bed_pass import BedPass

PRODUCTION = Path(__file__).resolve().parents[1] / "deploy/odoo/production"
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
        [sys.executable, PRODUCTION / "bed_pass.py", "--requested-build", tmp_path, registry, requested, original],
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


def test_a_suite_receipt_counts_only_if_it_reports_every_case_of_its_own_commit(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_bed_example.py").touch()
    git(tmp_path, "add", ".")
    passed = commit(tmp_path, "Passed the bed suite")
    newer = commit(tmp_path, "A newer build")
    required, optional = (f"tests/test_bed_example.py::test_{name}" for name in ("running", "optional"))
    record: BedPass = {
        "revision": passed,
        "run": "nightly-run-abcdefgh",
        "collection": {required: [], optional: ["dedicated fixture absent"]},
        "passed": [required],
        "skipped": {optional: "dedicated fixture absent"},
    }
    image = f"@sha256:{'1' * 64}"

    def accepts(marker: str) -> bool:
        command = [sys.executable, PRODUCTION / "bed_pass.py", tmp_path, marker, "ghcr.io/example/control"]
        result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        assert (result.returncode == 0) == bool(result.stdout), result.stderr
        return result.returncode == 0

    good = json.dumps(record)
    assert accepts(receipt(tmp_path, passed, good))
    assert accepts(receipt(tmp_path, passed, good, f"42 3 ghcr.io/example/control{image}"))
    refused = {
        "no receipt": passed,
        "counts only": receipt(tmp_path, passed, f"{passed} nightly-run-abcdefgh 1 1 0 0"),
        "another commit": receipt(tmp_path, passed, json.dumps(record | {"revision": newer})),
        "a missing case": receipt(tmp_path, passed, json.dumps(record | {"skipped": {}})),
        "an undeclared skip": receipt(tmp_path, passed, json.dumps(record | {"skipped": {optional: "not a declared fixture"}})),
        "no attempt": receipt(tmp_path, passed, good, f"42 0 ghcr.io/example/control{image}"),
        "another image": receipt(tmp_path, passed, good, f"42 3 ghcr.io/example/other{image}"),
    }
    assert [name for name, marker in refused.items() if accepts(marker)] == []


def test_a_pass_of_a_merged_head_counts_only_for_its_own_merge_with_the_same_files(tmp_path: Path) -> None:
    def save(name: str, message: str) -> str:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(message)
        git(tmp_path, "add", ".")
        return commit(tmp_path, message)

    def join(before: str, *merged: str, files: str) -> str:
        parents = [part for parent in (before, *merged) for part in ("-p", parent)]
        return git(tmp_path, "commit-tree", f"{files}^{{tree}}", *parents, "-m", "Merged")

    git(tmp_path, "init", "-b", "main")
    before = save("tests/test_bed_example.py", "Main before the merge")
    tested = save("addon.py", "The tested head")
    merge = join(before, tested, files=tested)
    git(tmp_path, "switch", "--detach", before)
    landed = save("other.py", "Landed while the suite ran")
    node = "tests/test_bed_example.py::test_the_site_works"
    record: BedPass = {
        "revision": tested,
        "run": "nightly-run-fixture1",
        "collection": {node: []},
        "passed": [node],
        "skipped": {},
    }

    def counts_for(revision: str) -> bool:
        command = [sys.executable, PRODUCTION / "bed_pass.py", tmp_path, receipt(tmp_path, revision, json.dumps(record))]
        return subprocess.run(command, capture_output=True, check=False).returncode == 0  # noqa: S603

    assert counts_for(tested) and counts_for(merge)
    refused = {
        "the next merge": join(merge, tested, files=tested),
        "a later commit with the same files": join(merge, files=tested),
        "a merge with other files": join(before, tested, files=landed),
        "a merge after something else landed": join(landed, tested, files=tested),
        "a merge of two heads": join(before, tested, landed, files=tested),
        "the tested files without a merge": join(before, files=tested),
    }
    assert [name for name, revision in refused.items() if counts_for(revision)] == []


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
    shutil.copy2(PRODUCTION / "control-move", command)
    shutil.copy2(PRODUCTION / "door.sh", production)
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
        service = PRODUCTION / "launchplane-control-move.service"
        assert started.read_text().strip() == service.name
    else:
        assert result.returncode != 0
        assert not started.exists()
