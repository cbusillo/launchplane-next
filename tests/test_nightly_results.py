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


@pytest.mark.parametrize("fails_at", [None, "suite", "interruption", "allocation verification"])
def test_nightly_retires_fresh_pairs_after_the_suite_or_a_failed_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails_at: str | None
) -> None:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("the Studio nightly launcher runs in zsh")
    launcher = Path(__file__).resolve().parents[1] / "scripts/nightly-bed-suite"
    script = shutil.copy(launcher, tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / launcher.name).symlink_to(script)
    beds = tmp_path / "allocated"
    bed_ids = ["322", "324"]
    # noinspection HttpUrlsUsage
    beds.write_text("".join(f"http://lp-tb{number}.shiny:8701 control scratch address label\n" for number in bed_ids))
    allocation = (
        f'echo "Made beds: {" ".join(bed_ids)} on prox-main; finishing each." >&2; exit 1'
        if fails_at == "allocation verification"
        else 'cat "$ZDOTDIR/allocated"'
    )
    for helper, command in (
        ("bed-up", f'test "$1" = 2 && test "$LP_CHECKOUT" = "$ZDOTDIR" || exit 1\n{allocation}'),
        ("bed-down", 'printf "%s\\n" "$@" > "$ZDOTDIR/retired"; echo "retirement finished"'),
    ):
        path = tmp_path / helper
        path.write_text(f"#!/bin/sh\n{command}\n")
        path.chmod(0o755)
    (tmp_path / ".zshenv").write_text(
        """
cd() { builtin cd "$ZDOTDIR"; }
git() {
    case "$1" in
        fetch|checkout|ls-remote|diff) return 0 ;;
        rev-parse) print fixture ;;
        *) exit 99 ;;
    esac
}
mktemp() { print "$ZDOTDIR"; }
uv() {
    case "$4" in
        tests.nightly_results)
            [[ "$5" == --collect ]] && return 0
            [[ -f "$ZDOTDIR/retired" ]] || exit 98
            exit 55 ;;
        tests.bed_booking)
            [[ ! -e "$ZDOTDIR/retired" ]] || exit 97
            [[ "${@[-1]}" == "$ZDOTDIR/"* ]] || exit 96
            cat "${@[-1]}" > "$ZDOTDIR/assigned"
            /bin/sh -c 'printf "%s\n" "${LAUNCHPLANE_EXECUTOR_PROOF-unset}"' > "$ZDOTDIR/runner-env"
            mkdir -p "$ZDOTDIR/launchplane-next-fixture-${OUT_TAG}"
            print done > "$ZDOTDIR/launchplane-next-fixture-${OUT_TAG}/DONE"
            if [[ "$SUITE_STATUS" == 143 ]]; then
                /bin/sh -c 'kill -TERM "$1"; sleep 0.1' sh "$$"
            fi
            return "$SUITE_STATUS" ;;
        *) exit 99 ;;
    esac
}
"""
    )
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    monkeypatch.setenv("NIGHTLY_LOCKED", "1")
    monkeypatch.setenv("SUITE_STATUS", {"suite": "7", "interruption": "143"}.get(fails_at or "", "0"))
    monkeypatch.setenv("LAUNCHPLANE_EXECUTOR_PROOF", "1")

    result = subprocess.run([zsh, str(script)], check=False, timeout=15)  # noqa: S603
    assert (tmp_path / "retired").read_text().splitlines() == bed_ids
    if fails_at == "allocation verification":
        assert not (tmp_path / "assigned").exists()
    else:
        assert (tmp_path / "assigned").read_text() == beds.read_text()
        assert (tmp_path / "runner-env").read_text().strip() == "unset"
    expected_status = 55 if fails_at is None else 143 if fails_at == "interruption" else 1
    log = (tmp_path / "nightly-bed-suite.log").read_text()
    assert result.returncode == expected_status, log
    assert log.index("retirement finished") < log.index("FAILED fixture:")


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
