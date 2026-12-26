import subprocess
import sys
from argparse import Namespace
from contextlib import nullcontext
from io import BytesIO
from os import read
from pathlib import Path
from runpy import run_path
from typing import BinaryIO
from unittest.mock import Mock

import pytest
from requests import Response, Session

from launchplane.data_set import DATA_PATH
from launchplane.legacy_import import LegacyImportError, legacy_archive, legacy_snapshot
from launchplane.odoo import CHECK_WEBSITE_IMAGES


@pytest.fixture
def staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    stage = run_path(str(Path(__file__).parents[1] / "scripts/stage-legacy-import.py"))["stage"]
    catalog = tmp_path / "catalog.json"
    volume = "fixture:backup/ct/301/capture"
    catalog.write_text(f'[{{"volid":"{volume}","ctime":42,"size":100,"verification":{{"state":"ok"}}}}]')
    dump, files = tmp_path / "source.dump", tmp_path / "files"
    dump.touch()
    files.mkdir()
    monkeypatch.setitem(stage.__globals__, "load_database", Mock())
    monkeypatch.setattr("os.chown", Mock())
    return stage(
        Namespace(
            catalog=catalog,
            volume=volume,
            guest=301,
            registration=42,
            dump=dump,
            filestore=files,
            destination=tmp_path,
            image="test",
        )
    )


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


@pytest.mark.parametrize("backed", [False, True])
def test_logical_loader_checks_that_docker_left_the_cluster_in_the_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backed: bool
) -> None:
    load = run_path(str(Path(__file__).parents[1] / "scripts/stage-legacy-import.py"))["load_database"]
    dump = tmp_path / "source.dump"
    dump.write_bytes(b"PGDMP" + bytes(8192))
    database = tmp_path / "database"
    database.mkdir()
    if backed:
        control = database / "data/global"
        control.mkdir(parents=True)
        (control / "pg_control").touch()

    def docker(_command: list[str], *, stdin: BinaryIO, **_options: object) -> subprocess.CompletedProcess[bytes]:
        assert read(stdin.fileno(), 5) == b"PGDMP"
        return subprocess.CompletedProcess([], 0, f"{DATA_PATH}/data\n".encode())

    monkeypatch.setattr(subprocess, "run", docker)
    with nullcontext() if backed else pytest.raises(LegacyImportError, match="did not leave a cluster"):
        load(dump, database, "postgres:18")


@pytest.mark.parametrize("missing", [False, True])
def test_public_image_probe_detects_an_odoo_placeholder(monkeypatch: pytest.MonkeyPatch, missing: bool) -> None:
    def get(_session: Session, url: str, **_options: object) -> Response:
        response = Response()
        response.status_code, response.url = 200, url
        response.headers["Content-Type"] = "image/png"
        if url.endswith("/web/image/42") and missing:
            response.headers["Content-Disposition"] = 'inline; filename="placeholder.png"'
        response.raw = BytesIO(b'<a href="/items/1">Detail</a>' if url.endswith("/items") else b'<img src="/web/image/42">')
        return response

    monkeypatch.setattr(Session, "get", get)
    monkeypatch.setattr(sys, "argv", ["check", "80", "fixture.test", "/items/"])
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    with pytest.raises(SystemExit, match="missing local picture") if missing else nullcontext():
        exec(CHECK_WEBSITE_IMAGES, {})  # noqa: S102 the worker executes this same script
