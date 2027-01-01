import json
import os
import re
import shutil
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from launchplane.git_host import ProductionBuild
from tests import nightly_beds
from tests.backup_fixture import MANAGED_BED
from tests.hosted_bed_plan import hosted_plan_file
from tests.nightly_results import case_start_file, nightly_receipt, shard_report_args, shard_results
from tests.release_evidence import DNS_MODULE, GitHubHalf


def run_shard(directory: Path, shard: Path, nodes: list[str]) -> subprocess.CompletedProcess[str]:
    shard.write_text("\n".join(nodes) + "\n")
    command = [sys.executable, "-m", "pytest", "-o", "console_output_style=classic", "-v", f"@{shard}"]
    return subprocess.run(shard_report_args(command, enabled=True), cwd=directory, capture_output=True, text=True, check=False)  # noqa: S603


def test_nightly_reports_each_case_and_refuses_omissions_overlap_and_unnamed_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    Path("tests/test_odoo_running.py").write_text("def test_running():\n    assert True\n")
    Path("tests/test_bed_example.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='optional fixture absent')\n"
        "def test_optional():\n"
        "    raise AssertionError('skipped fixture ran')\n"
        "def test_required():\n"
        "    assert True\n"
    )
    running = "tests/test_odoo_running.py::test_running"
    required = "tests/test_bed_example.py::test_required"
    optional = "tests/test_bed_example.py::test_optional"
    first = run_shard(tmp_path, tmp_path / "bed-1.args", [running])
    second = run_shard(tmp_path, tmp_path / "bed-2.args", [optional])
    third = run_shard(tmp_path, tmp_path / "bed-3.args", [required])
    assert first.returncode == second.returncode == third.returncode == 0
    assert f"{running} PASSED\n" in first.stdout

    collection = {running: [], required: [], optional: ["optional fixture absent"]}
    modules = ["tests/test_odoo_running.py", "tests/test_bed_example.py"]
    revision, run = "a" * 40, "nightly-run-12345678"
    record = nightly_receipt(tmp_path, collection, revision, run, modules, 3)
    assert set(record["passed"]) == {running, required}
    assert record["skipped"] == {optional: "optional fixture absent"}
    with pytest.raises(ValueError, match="one result for every collected case"):
        nightly_receipt(tmp_path, collection | {"tests/test_odoo_running.py::test_missing": []}, revision, run, modules, 3)
    with pytest.raises(ValueError, match="named optional fixture"):
        nightly_receipt(tmp_path, collection | {optional: []}, revision, run, modules, 3)
    report = tmp_path / "bed-3.jsonl"
    report.rename(tmp_path / "preserved.jsonl")
    with pytest.raises(ValueError, match="one report per assigned bed group"):
        nightly_receipt(tmp_path, collection, revision, run, modules, 3)
    (tmp_path / "preserved.jsonl").rename(report)
    with pytest.raises(ValueError, match="assignments"):
        nightly_receipt(tmp_path, collection, revision, run, modules, 4)
    assert run_shard(tmp_path, tmp_path / "bed-2.args", [optional, running]).returncode == 0
    with pytest.raises(ValueError, match="same case"):
        nightly_receipt(tmp_path, collection, revision, run, modules, 3)


def test_split_receipt_covers_untimed_studio_cases_and_cannot_count_a_github_case_twice(tmp_path: Path) -> None:
    module = "test_example.py"
    (tmp_path / module).write_text("def test_new_case(): assert True\ndef test_hosted(): assert True\n")
    new, hosted = f"{module}::test_new_case", f"{module}::test_hosted"
    shard = tmp_path / "bed-1.args"
    assert run_shard(tmp_path, shard, [new]).returncode == 0
    required: dict[str, list[str]] = {new: [], hosted: []}
    revision, run = "a" * 40, "nightly-run-abcdefgh"
    github: dict[str, str | None] = {hosted: None}
    receipt = nightly_receipt(tmp_path, required, revision, run, [module], 1, github=github)
    assert receipt["passed"] == sorted(required)
    assert run_shard(tmp_path, shard, [new, hosted]).returncode == 0
    with pytest.raises(ValueError, match="test_hosted"):
        nightly_receipt(tmp_path, required, revision, run, [module], 1, github=github)


@pytest.mark.parametrize("outcome", ["passed", "studio failed", "github failed", "evidence gone"])
def test_qualification_needs_both_halves_and_only_runs_the_remaining_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str
) -> None:
    module = "test_example.py"
    (tmp_path / module).write_text("def test_untimed(): assert True\n")
    studio, hosted, dns = f"{module}::test_untimed", f"{module}::test_hosted", f"{DNS_MODULE}::test_dns"
    required: dict[str, list[str]] = {studio: [], hosted: [], dns: []}
    output = tmp_path / "reports"
    revision, run = "a" * 40, "nightly-run-abcdefgh"
    studio_done = Event()
    stops: list[bool] = []

    def watch(stopped: Event) -> None:
        assert studio_done.wait(5)
        if outcome == "github failed":
            raise ValueError("test_hosted failed")
        if outcome == "studio failed":
            stops.append(stopped.wait(5))

    gone = ValueError("no report for test_hosted")
    evidence = gone if outcome == "evidence gone" else ({hosted: None, dns: None}, ProductionBuild(7, 1, "example@sha256:5"))
    github = Mock(spec=GitHubHalf, cases={hosted, dns}, watch=watch, keep_asking=Mock(side_effect=[evidence]))
    arguments = Namespace(
        qualify=(revision, run),
        early=False,
        github_reader=tmp_path / "reader",
        durations=None,
        pool=tmp_path / "pool.json",
        identity=tmp_path / "identity",
        output=output,
        collection=tmp_path / "collection.json",
    )
    hosted_plan_file(arguments.collection).write_text(json.dumps({"ordinary-1": [hosted]}))
    groups = [nightly_beds.Group(module, [studio, hosted]), nightly_beds.Group(DNS_MODULE, [dns])]

    def run_remaining(
        _pool: Path, _identity: Path, destination: Path, planned: list[nightly_beds.Group], *, workers: int, cancelled: Event
    ) -> bool:
        assert not cancelled.is_set()
        assert workers == nightly_beds.ACTIVE_PAIRS
        destination.mkdir()
        assert [node for group in planned for node in group.cases] == [studio]
        assert run_shard(tmp_path, destination / "bed-1.args", [studio]).returncode == 0
        studio_done.set()
        return outcome != "studio failed"

    def modules(_root: Path, _revision: str) -> list[str]:
        return [module, DNS_MODULE]

    monkeypatch.setattr(nightly_beds, "run_groups", run_remaining)
    monkeypatch.setattr(nightly_beds, "GitHubHalf", Mock(return_value=github))
    monkeypatch.setattr(nightly_beds, "BACKUP_MODULE", module)
    monkeypatch.setattr(nightly_beds, "bed_modules", modules)
    if outcome == "passed":
        assert nightly_beds.qualify(arguments, groups, required)
        assert json.loads(capsys.readouterr().out)["passed"] == sorted(required)
        assert (output / "image.txt").read_text() == "7 1 example@sha256:5\n"
        assert github.keep_asking.call_args.args[0] == github.verify
    elif outcome == "studio failed":
        assert not nightly_beds.qualify(arguments, groups, required)
        assert stops == [True]
    else:
        with pytest.raises(ValueError, match="test_hosted"):
            nightly_beds.qualify(arguments, groups, required)
    assert not capsys.readouterr().out


def test_a_crash_during_the_first_fixture_already_counts_as_started(tmp_path: Path) -> None:
    case = tmp_path / "test_early_crash.py"
    case.write_text(
        "import os\nimport pytest\n"
        "@pytest.fixture\ndef killed(): os._exit(23)\n"
        "def test_crash(killed): raise AssertionError('the fixture should exit first')\n"
    )
    report = tmp_path / "group.jsonl"
    command = [sys.executable, "-m", "pytest", "-p", "tests.conftest", f"--report-log={report}", str(case)]
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(  # noqa: S603
        command, cwd=root, env=dict(os.environ) | {MANAGED_BED: "1"}, capture_output=True, text=True, check=False
    )

    assert result.returncode == 23, result.stderr
    assert case_start_file(report).is_file()
    assert '"TestReport"' not in report.read_text()


def test_a_failed_group_cannot_qualify_with_a_later_passing_group(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text("def test_first(): assert False\ndef test_later(): assert True\n")
    first, later = "test_example.py::test_first", "test_example.py::test_later"
    assert run_shard(tmp_path, tmp_path / "bed-1.args", [first]).returncode == 1
    assert run_shard(tmp_path, tmp_path / "bed-2.args", [later]).returncode == 0
    with pytest.raises(ValueError, match="test_first"):
        nightly_receipt(tmp_path, {first: [], later: []}, "a" * 40, "nightly-run-12345678", ["test_example.py"], 2)


def test_nightly_refuses_a_passing_report_if_an_assigned_case_is_missing(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text("def test_running():\n    assert True\n")
    shard = tmp_path / "bed-1.args"
    assert run_shard(tmp_path, shard, ["test_example.py::test_running"]).returncode == 0
    with shard.open("a") as stream:
        stream.write("test_example.py::test_other\n")
    with pytest.raises(ValueError, match="did not complete every assigned case"):
        shard_results(shard)


def test_nightly_refuses_xfail_even_if_pytest_returns_success(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text(
        "import pytest\n@pytest.mark.xfail\ndef test_running():\n    raise AssertionError('expected failure')\n"
    )
    shard = tmp_path / "bed-1.args"
    assert run_shard(tmp_path, shard, ["test_example.py::test_running"]).returncode == 0
    with pytest.raises(ValueError, match="did not pass or report an allowed skip"):
        shard_results(shard)


def launcher_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> tuple[list[str], str]:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("the Studio launcher runs in zsh")
    launcher = Path(__file__).resolve().parents[1] / "scripts/nightly-bed-suite"
    script = Path(shutil.copy(launcher, tmp_path))
    evidence = re.search(r"^nightly=(.*)$", script.read_text(), re.MULTILINE)
    assert evidence is not None
    script.write_text(script.read_text().replace(evidence[1], str(tmp_path / "nightly")))
    lock = tmp_path / "lockf"
    lock.write_text(
        """#!/bin/sh
set -eu
shift 3
if [ "$FAILURE" = contended ]; then exit 75; fi
mkdir "$ZDOTDIR/locked"
trap 'rmdir "$ZDOTDIR/locked"' EXIT
"$@"
"""
    )
    lock.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / launcher.name).symlink_to(script)
    (tmp_path / ".zshenv").write_text(
        """
cd() {
    if [[ $1 == "$ZDOTDIR/inspection" && "$FAILURE" == slow-inspection ]]; then
        builtin cd "$1"
    else
        builtin cd "$ZDOTDIR"
    fi
}
zmodload zsh/zselect
git() {
    case "$1" in
        fetch|checkout|status) return 0 ;;
        clone|merge-base) command git "$@" ;;
        -C)
            if [[ "$3" == merge-base ]]; then shift 2; command git -C "$ZDOTDIR" "$@"
            else command git "$@"; fi ;;
        ls-remote) if [[ -n "$QUALIFIED" ]]; then print "$QUALIFIED"; fi ;;
        grep) [[ "$FAILURE" != old-server ]] ;;
        for-each-ref) [[ "$FAILURE" == outside-main ]] || print work/a-change ;;
        rev-parse)
            if [[ "${@: -1}" == *'^2' ]]; then command git -C "$ZDOTDIR" "$@"; return; fi
            if [[ "$2" == HEAD || "${@: -1}" == "$CANDIDATE^{commit}" ]]; then print "$CANDIDATE"; else print "$SERVING"; fi ;;

        --no-pager) print 'The requested change' ;;
        hash-object|mktree|commit-tree|-c) cat >/dev/null; print receipt ;;
        *) exit 99 ;;
    esac
}
curl() {
    touch "$ZDOTDIR/read-status"
    if [[ "$FAILURE" == legacy || "$FAILURE" == missing-sha ]]; then
        print 'No release needs attention.'
    elif [[ "$FAILURE" == wrong-door ]]; then
        print '<html></html>'
    elif [[ "$FAILURE" == ahead ]]; then
        print "$DIVERGED"
    elif [[ "$FAILURE" == down ]]; then
        return 22
    else
        print "$SERVING"
    fi
}
python3() { print "$QUALIFIED"; }
function "$HOME/Developer/codex-skills/skills/github/scripts/gh-with-env-token" {
    if [[ "$1" == --reader ]]; then print "${TRIALS:-0}"; else print "$*" >> "$ZDOTDIR/trial"; fi
}
function "$HOME/Developer/codex-skills/skills/github/scripts/git-push-as-bot" {
    [[ -d "$ZDOTDIR/locked" ]] || return 1
    print "${@: -1}" > "$ZDOTDIR/published"
}
mktemp() { print "$ZDOTDIR"; }
lockf() {
    print started >> "$ZDOTDIR/local-checks"
    if [[ "$FAILURE" == slow-inspection && "$*" == *.inspect.lock* ]]; then
        command git rev-parse HEAD > "$ZDOTDIR/inspecting"
        for _ in {1..100}; do
            [[ ! -f "$ZDOTDIR/published" ]] || return 0
            zselect -t 2 || true
        done
        touch "$ZDOTDIR/inspection-first"
    fi
    [[ "$FAILURE" == unit && "$1" == */.unit-db.lock ]] && return 1
    [[ "$FAILURE" == inspection && "$*" == *.inspect.lock* ]] && return 75
    return 0
}
uv() {
    if [[ "$1" == sync ]]; then return 0; fi
    if [[ "$4" == tests.nightly_results && "$5" == --collect ]]; then
        [[ "$FAILURE" != collection ]]
        return
    fi
    if [[ "$4" == tests.merged_pass ]]; then
        print "$5 $6" > "$ZDOTDIR/carried"
        [[ -n "${CARRY_STATUS:-}" ]] && return "$CARRY_STATUS"
        mkdir -p "$out"
        print '7 1 example' > "$out/image.txt"
        return 0
    fi
    if [[ "$4" != tests.nightly_beds ]]; then
        return 99
    fi
    printf '%s\n' "${LAUNCHPLANE_EXECUTOR_PROOF-unset}" > "$ZDOTDIR/runner-env"
    while (( $# > 1 )) && [[ "$1" != --qualify ]]; do shift; done
    local tested="$2"
    while (( $# > 1 )) && [[ "$1" != --github-reader ]]; do shift; done
    [[ "$1" == --github-reader && "$2" == */gh-with-env-token ]] || return 95
    print "$tested" > "$ZDOTDIR/tested"
    if [[ "$FAILURE" == slow-inspection ]]; then
        for _ in {1..100}; do
            [[ ! -f "$ZDOTDIR/inspecting" ]] || break
            zselect -t 2 || true
        done
        [[ -f "$ZDOTDIR/inspecting" ]] || return 96
    fi
    if [[ "$FAILURE" == busy ]]; then
        print -u2 'The test servers are already booked.'
        return 1
    fi
    mkdir -p "$out"
    if [[ "$FAILURE" != unpublished ]]; then print '7 1 example' > "$out/image.txt"; fi
    [[ "$FAILURE" != bed ]]
}
"""
    )
    from tests.test_production_release_branch import commit, git

    git(tmp_path, "init", "-b", "main")
    serving = commit(tmp_path, "Original")
    candidate = commit(tmp_path, "Requested build")
    newer = commit(tmp_path, "Another build in the shared checkout")
    git(tmp_path, "branch", "origin/main", serving if failure == "outside-main" else newer)
    git(tmp_path, "switch", "--detach", serving)
    diverged = commit(tmp_path, "Unrelated build")
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    monkeypatch.delenv("NIGHTLY_LOCKED", raising=False)
    monkeypatch.setenv("FAILURE", failure)
    monkeypatch.setenv("LAUNCHPLANE_EXECUTOR_PROOF", "1")
    monkeypatch.setenv("SERVING", serving)
    monkeypatch.setenv("CANDIDATE", candidate)
    monkeypatch.setenv("DIVERGED", diverged)
    monkeypatch.setenv("QUALIFIED", {"resume": candidate, "older": newer, "forward": serving}.get(failure, ""))

    command = [zsh, str(script), candidate, "https://control.example"]
    command.extend([serving] if failure in {"legacy", "down"} else [])
    return command, candidate


def check_launcher_locks(tmp_path: Path, failure: str, result: subprocess.CompletedProcess[str]) -> None:
    if failure == "contended":
        assert result.returncode == os.EX_TEMPFAIL
        assert not (tmp_path / "read-status").exists()
    if failure in {"inspection", "slow-inspection"}:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not (tmp_path / "inspection").exists() and (tmp_path / "inspect.txt").read_text().strip():
                return
            time.sleep(0.05)
        pytest.fail("The inspection did not leave a result and remove its checkout.")


@pytest.mark.parametrize(
    "failure",
    [
        "collection",
        "unit",
        "bed",
        "busy",
        "inspection",
        "slow-inspection",
        "forward",
        "older",
        "contended",
        "outside-main",
        "unpublished",
        "resume",
        "down",
        "legacy",
        "missing-sha",
        "wrong-door",
        "ahead",
    ],
)
def test_launcher_publishes_only_passed_main_commits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    command, candidate = launcher_command(tmp_path, monkeypatch, failure)
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)  # noqa: S603
    published = tmp_path / "published"
    assert not (tmp_path / "inspection-first").exists()
    if failure == "slow-inspection":
        assert (tmp_path / "inspecting").read_text().strip() == candidate
    check_launcher_locks(tmp_path, failure, result)
    if failure in {"down", "legacy", "slow-inspection", "forward"}:
        assert (tmp_path / "tested").read_text().strip() == candidate
        assert result.returncode == 0, result.stdout
        assert published.exists()
        return
    if failure == "resume":
        assert result.returncode == 0 and not published.exists()
        assert not (tmp_path / "tested").exists()
        return
    if failure in {"outside-main", "missing-sha", "wrong-door", "ahead", "older", "contended"}:
        assert result.returncode != 0
        assert not (tmp_path / "tested").exists()
    else:
        assert "The requested change" in result.stdout
        if failure != "collection":
            assert (tmp_path / "runner-env").read_text().strip() == "unset"
            assert (tmp_path / "tested").read_text().strip() == candidate
    if failure == "inspection":
        assert result.returncode == 0 and published.exists()
    else:
        assert result.returncode != 0 and not published.exists()
    if failure == "busy":
        assert "already booked" in result.stdout
    if failure == "bed":
        second = subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)  # noqa: S603
        assert second.returncode != 0 and not published.exists()
        assert f"FAILED {candidate}" in result.stdout and f"FAILED {candidate}" in second.stdout


@pytest.mark.parametrize("carry_status", [None, 3, 1, "old server"])
def test_a_head_that_passed_is_not_run_again_after_its_merge_unless_something_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, carry_status: int | str | None
) -> None:
    from tests.test_production_release_branch import git

    command, head = launcher_command(tmp_path, monkeypatch, "early")
    git(tmp_path, "update-ref", "origin/main", git(tmp_path, "rev-parse", f"{head}^"))

    def launch() -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)  # noqa: S603

    first = launch()
    assert first.returncode == 0, first.stdout
    assert "PASSED EARLY" in first.stdout and not (tmp_path / "published").exists()
    assert "--ref work/a-change" in (tmp_path / "trial").read_text()
    (tmp_path / "tested").unlink()
    assert launch().returncode == 0 and not (tmp_path / "tested").exists()

    merge = git(tmp_path, "commit-tree", f"{head}^{{tree}}", "-p", f"{head}^", "-p", head, "-m", "Merged")
    git(tmp_path, "update-ref", "origin/main", merge)
    monkeypatch.setenv("CANDIDATE", merge)
    if carry_status == "old server":
        monkeypatch.setenv("FAILURE", "old-server")
    elif carry_status:
        monkeypatch.setenv("CARRY_STATUS", str(carry_status))
    command[2] = merge
    second = launch()

    assert (tmp_path / "carried").exists() == (carry_status != "old server")
    assert (tmp_path / "tested").exists() == (carry_status in {3, "old server"})
    assert (second.returncode == 0) == (tmp_path / "published").exists() == (carry_status != 1), second.stdout


def test_nightly_splitter_collects_the_same_cases_as_the_probed_shard(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/test_bed_lanes.py"]
    monkeypatch.delenv("LAUNCHPLANE_EXECUTOR_PROOF", raising=False)
    splitter = subprocess.check_output(command, cwd=root, text=True, timeout=30)  # noqa: S603
    monkeypatch.setenv("LAUNCHPLANE_EXECUTOR_PROOF", "1")
    shard = subprocess.check_output(command, cwd=root, text=True, timeout=30)  # noqa: S603

    splitter_cases = {line for line in splitter.splitlines() if "::" in line}
    shard_cases = {line for line in shard.splitlines() if "::" in line}
    assert splitter_cases
    assert splitter_cases == shard_cases
