import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from os import read
from pathlib import Path
from runpy import run_path
from tarfile import TarInfo
from tarfile import open as tar_open
from threading import Thread
from typing import BinaryIO

import pytest

from launchplane.legacy_import import CheckedCapture, LegacyImportError, legacy_archive, legacy_snapshot
from launchplane.odoo import CHECK_WEBSITE_IMAGES


@pytest.fixture
def staged(tmp_path: Path) -> str:
    packed = BytesIO()
    with tar_open(fileobj=packed, mode="w") as tar:
        for name in ("plain", "plain/database", "plain/files"):
            tar.addfile(TarInfo(name))
    archive = packed.getvalue()
    receipt = (
        CheckedCapture(
            registration=42,
            guest=301,
            volume="fixture:backup/ct/301/capture",
            capture=datetime.now(UTC),
            archive_sha256=sha256(archive).hexdigest(),
        )
        .model_dump_json()
        .encode()
    )
    digest = sha256(receipt).hexdigest()
    folder = tmp_path / digest
    folder.mkdir()
    (folder / "checked.json").write_bytes(receipt)
    (folder / "plain.tar").write_bytes(archive)
    return digest


def test_capture_and_data_pair_are_bound_to_the_request(tmp_path: Path, staged: str) -> None:
    first = legacy_snapshot(tmp_path, staged, "example", 42, "first")
    again = legacy_snapshot(tmp_path, staged, "example", 42, "second")
    assert first.guid == again.guid and first.created == again.created
    assert first.facts.generation != again.facts.generation
    with legacy_archive(tmp_path, again) as stream:
        assert b"".join(stream) == (tmp_path / staged / "plain.tar").read_bytes()
    with pytest.raises(LegacyImportError, match="registration"):
        legacy_snapshot(tmp_path, staged, "example", 43, "first")
    (tmp_path / staged / "checked.json").write_bytes((tmp_path / staged / "checked.json").read_bytes() + b" ")
    with pytest.raises(LegacyImportError, match="receipt has changed"):
        legacy_snapshot(tmp_path, staged, "example", 42, "first")


def test_changed_pair_is_refused_before_any_bytes_are_delivered(tmp_path: Path, staged: str) -> None:
    source = legacy_snapshot(tmp_path, staged, "example", 42, "request")
    (tmp_path / staged / "plain.tar").write_bytes(b"other database or files")
    with pytest.raises(LegacyImportError, match="no longer match"), legacy_archive(tmp_path, source):
        pytest.fail("The unverified pair was opened for delivery.")


def test_logical_loader_passes_the_dump_header_to_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load = run_path(str(Path(__file__).parents[1] / "scripts/stage-legacy-import.py"))["load_database"]
    dump = tmp_path / "source.dump"
    dump.write_bytes(b"PGDMP" + bytes(8192))

    def docker(_command: list[str], *, stdin: BinaryIO, **_options: object) -> subprocess.CompletedProcess[bytes]:
        assert read(stdin.fileno(), 5) == b"PGDMP"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(subprocess, "run", docker)
    load(dump, tmp_path / "database", "postgres:18")


@pytest.mark.parametrize("missing", [False, True])
def test_public_image_probe_detects_an_odoo_placeholder(missing: bool) -> None:
    class Site(BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            self.send_response(200)
            if self.path == "/web/image/42":
                self.send_header("Content-Type", "image/png")
                if missing:
                    self.send_header("Content-Disposition", 'inline; filename="placeholder.png"')
                body = b"fixture picture"
            else:
                self.send_header("Content-Type", "text/html")
                body = b'<a href="/items/1">Detail</a>' if self.path == "/items" else b'<img src="/web/image/42">'
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-c", CHECK_WEBSITE_IMAGES, str(site.server_port), "fixture.test", "/items/"],
                check=False,
                capture_output=True,
            )
        finally:
            site.shutdown()
            thread.join()
    assert bool(result.returncode) == missing
