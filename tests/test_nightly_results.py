import subprocess
import sys
from pathlib import Path

import pytest

from tests.nightly_results import nightly_counts, shard_counts, shard_report_args


def run_shard(directory: Path, shard: Path, nodes: list[str]) -> subprocess.CompletedProcess[str]:
    shard.write_text("\n".join(nodes) + "\n")
    command = [sys.executable, "-m", "pytest", "-o", "console_output_style=classic", "-v", f"@{shard}"]
    return subprocess.run(shard_report_args(command, enabled=True), cwd=directory, capture_output=True, text=True, check=False)  # noqa: S603


def test_nightly_qualifies_passing_shards_without_progress_percentages(tmp_path: Path) -> None:
    (tmp_path / "test_odoo_running.py").write_text("def test_running():\n    assert True\n")
    (tmp_path / "test_bed_example.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='optional fixture absent')\n"
        "def test_optional():\n"
        "    raise AssertionError('skipped fixture ran')\n"
        "def test_required():\n"
        "    assert True\n"
    )
    first = run_shard(tmp_path, tmp_path / "bed-1.args", ["test_odoo_running.py::test_running"])
    second = run_shard(
        tmp_path, tmp_path / "bed-2.args", ["test_bed_example.py::test_optional", "test_bed_example.py::test_required"]
    )
    assert first.returncode == second.returncode == 0
    assert "test_odoo_running.py::test_running PASSED\n" in first.stdout
    assert nightly_counts(tmp_path) == {"passed": 2, "skipped": 1}


def test_nightly_refuses_a_passing_report_if_an_assigned_case_is_missing(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text("def test_running():\n    assert True\n")
    shard = tmp_path / "bed-1.args"
    assert run_shard(tmp_path, shard, ["test_example.py::test_running"]).returncode == 0
    with shard.open("a") as stream:
        stream.write("test_example.py::test_other\n")
    with pytest.raises(ValueError, match="did not complete every assigned case"):
        shard_counts(shard)


def test_nightly_refuses_xfail_even_if_pytest_returns_success(tmp_path: Path) -> None:
    (tmp_path / "test_example.py").write_text(
        "import pytest\n@pytest.mark.xfail\ndef test_running():\n    raise AssertionError('expected failure')\n"
    )
    shard = tmp_path / "bed-1.args"
    assert run_shard(tmp_path, shard, ["test_example.py::test_running"]).returncode == 0
    with pytest.raises(ValueError, match="did not pass or report an allowed skip"):
        shard_counts(shard)
