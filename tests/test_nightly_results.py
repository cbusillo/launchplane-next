import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.nightly_results import nightly_receipt, shard_report_args, shard_results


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


@pytest.mark.parametrize("failure", ["collection", "unit", "inspection", "bed"])
def test_launcher_refuses_to_publish_after_a_failed_qualification_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("the Studio nightly launcher runs in zsh")
    launcher = Path(__file__).resolve().parents[1] / "scripts/nightly-bed-suite"
    script = shutil.copy(launcher, tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / launcher.name).symlink_to(script)
    (tmp_path / ".zshenv").write_text(
        """
cd() { builtin cd "$ZDOTDIR"; }
git() {
    case "$1" in
        fetch|checkout|ls-remote|diff) return 0 ;;
        rev-parse) print fixture ;;
        *) print "$1" > "$ZDOTDIR/publish-attempt"; exit 99 ;;
    esac
}
mktemp() { print "$ZDOTDIR"; }
lockf() {
    [[ "$FAILURE" == unit && "$1" == */.unit-db.lock ]] && return 1
    [[ "$FAILURE" == inspection && "$*" == *.inspect.lock* ]] && return 1
    return 0
}
uv() {
    if [[ "$4" == tests.nightly_results && "$5" == --collect ]]; then
        [[ "$FAILURE" != collection ]]
        return
    fi
    if [[ "$4" != tests.nightly_beds ]]; then
        return 99
    fi
    printf '%s\n' "${LAUNCHPLANE_EXECUTOR_PROOF-unset}" > "$ZDOTDIR/runner-env"
    [[ "$FAILURE" != bed ]]
}
"""
    )
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    monkeypatch.setenv("NIGHTLY_LOCKED", "1")
    monkeypatch.setenv("FAILURE", failure)
    monkeypatch.setenv("LAUNCHPLANE_EXECUTOR_PROOF", "1")

    result = subprocess.run([zsh, str(script)], check=False, timeout=15)  # noqa: S603
    log = (tmp_path / "nightly-bed-suite.log").read_text()
    assert result.returncode == 1 and "FAILED fixture:" in log
    assert not (tmp_path / "publish-attempt").exists()
    if failure != "collection":
        assert (tmp_path / "runner-env").read_text().strip() == "unset"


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
