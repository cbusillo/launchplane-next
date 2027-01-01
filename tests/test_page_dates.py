import os
import subprocess
import sys
from pathlib import Path

DATES = Path(__file__).resolve().parents[1] / "deploy/odoo/date_page_files.py"


def test_a_page_files_date_follows_its_content_and_nothing_else(tmp_path: Path) -> None:
    builds = {"first": b"let a;", "built again": b"let a;", "changed": b"let b;"}
    for number, (build, content) in enumerate(builds.items()):
        for name in ("shop/static/src/page.js", "shop/models/page.py"):
            file = tmp_path / build / name
            file.parent.mkdir(parents=True)
            file.write_bytes(content)
            os.utime(file, (number, number))
    subprocess.run([sys.executable, DATES, *(tmp_path / build for build in builds)], check=True)  # noqa: S603

    pages = [(tmp_path / build / "shop/static/src/page.js").stat().st_mtime for build in builds]
    assert pages[0] == pages[1] != pages[2]
    # Python compares its compiled files with these dates.
    assert [(tmp_path / build / "shop/models/page.py").stat().st_mtime for build in builds] == [0, 1, 2]
