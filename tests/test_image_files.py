import io
import json
import os
import py_compile
import tarfile
from pathlib import Path
from typing import Any

import pytest

from tests.image_files import differences

TESTED, MERGE = "a" * 40, "b" * 40
FILES: dict[str, str | bytes] = {
    "opt/project/revision": f"{TESTED}\n",
    "opt/project/addons/page.py": "same",
    "opt/project/door.conf": "same",
}
CONFIG: dict[str, Any] = {
    "Env": ["PATH=/bin", f"ODOO_RELEASE_COMMIT={TESTED}"],
    "User": "ubuntu",
    "Labels": {"org.opencontainers.image.revision": TESTED, "kept": "yes"},
}


def packed(entries: dict[str, str | bytes], *, when: int = 0, **owner: int) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, text in entries.items():
            content = text.encode() if isinstance(text, str) else text
            item = tarfile.TarInfo(name)
            item.size, item.mtime = len(content), when
            for key, value in owner.items():
                setattr(item, key, value)
            archive.addfile(item, io.BytesIO(content))
    return data.getvalue()


def saved(path: Path, layers: list[bytes], config: dict[str, Any]) -> Path:
    settings = {
        "architecture": "amd64",
        "os": "linux",
        "config": config,
        "rootfs": {"diff_ids": [str(hash(each)) for each in layers]},
    }
    names = [f"layer{number}.tar" for number in range(len(layers))]
    parts = {"manifest.json": json.dumps([{"Config": "config.json", "Layers": names}]), "config.json": json.dumps(settings)}
    with tarfile.open(path, "w") as image:
        for name, content in [*((name, text.encode()) for name, text in parts.items()), *zip(names, layers, strict=True)]:
            item = tarfile.TarInfo(name)
            item.size = len(content)
            image.addfile(item, io.BytesIO(content))
    return path


OWN: dict[str, Any] = {
    "Env": ["PATH=/bin", f"ODOO_RELEASE_COMMIT={MERGE}"],
    "Labels": {"org.opencontainers.image.revision": MERGE, "kept": "yes"},
}
MERGED = FILES | {"opt/project/revision": f"{MERGE}\n"}


@pytest.mark.parametrize(
    ("layers", "config", "named"),
    [
        pytest.param([packed(MERGED, when=9)], OWN, [], id="only dates and its own commit"),
        pytest.param([packed(MERGED | {"opt/project/door.conf": "other"})], OWN, ["opt/project/door.conf"], id="a file"),
        pytest.param([packed(MERGED | {"opt/extra": ""})], OWN, ["opt/extra"], id="one more file"),
        pytest.param([packed(MERGED, uid=7)], OWN, sorted(FILES), id="an owner"),
        pytest.param([packed(MERGED), packed({"opt/late": ""})], OWN, ["opt/late"], id="one more layer"),
        pytest.param([packed(MERGED)], OWN | {"User": "root"}, ["setting User"], id="a setting"),
        pytest.param([packed(MERGED)], OWN | {"Env": CONFIG["Env"]}, ["setting Env"], id="another commit's variable"),
        pytest.param([packed(MERGED)], OWN | {"Env": [*OWN["Env"], "MORE=1"]}, ["setting Env"], id="one more variable"),
        pytest.param([packed(MERGED)], OWN | {"Labels": OWN["Labels"] | {"kept": "no"}}, ["setting Labels"], id="a label"),
        pytest.param([packed(FILES | {"opt/project/revision": "x"})], OWN, ["opt/project/revision"], id="a wrong commit file"),
        pytest.param([packed(MERGED)], OWN | {"Labels": CONFIG["Labels"]}, ["setting Labels"], id="another commit's label"),
    ],
)
def test_two_images_are_the_same_only_if_nothing_but_the_builds_name_differs(
    tmp_path: Path, layers: list[bytes], config: dict[str, Any], named: list[str]
) -> None:
    tested = saved(tmp_path / "tested.tar", [packed(FILES)], CONFIG)
    published = saved(tmp_path / "published.tar", layers, CONFIG | config)
    assert differences((tested, TESTED), (published, MERGE)) == named


def odoo_version(folder: Path, commit: str, when: int, more: str = "") -> dict[str, str | bytes]:
    source = folder / "release.py"
    source.write_text(f'version = "20.0"\n{more}\nversion += "-{commit[:12]}"\n')
    os.utime(source, (when, when))
    compiled = folder / "release.pyc"
    py_compile.compile(str(source), str(compiled), "/odoo/odoo/release.py", doraise=True)
    return {"odoo/odoo/release.py": source.read_text(), "odoo/odoo/__pycache__/release.cpython-314.pyc": compiled.read_bytes()}


def test_odoos_version_may_name_another_commit_and_nothing_else(tmp_path: Path) -> None:
    tested = odoo_version(tmp_path, TESTED, 1_000_000)
    merged = odoo_version(tmp_path, MERGE, 2_000_000)
    changed = odoo_version(tmp_path, MERGE, 2_000_000, "series = 1")

    def found(published: dict[str, str | bytes]) -> list[str]:
        plain: dict[str, Any] = {"Env": [], "Labels": {}}
        first, second = saved(tmp_path / "1.tar", [packed(tested)], plain), saved(tmp_path / "2.tar", [packed(published)], plain)
        return differences((first, TESTED), (second, MERGE))

    source, compiled = tested
    assert tested != merged and found(merged) == []
    assert found(changed) == sorted(tested)
    assert found(merged | {compiled: changed[compiled]}) == [compiled]
    assert found(merged | {source: tested[source]}) == [source]
    assert found(merged | {"odoo/odoo/other.py": MERGE}) == ["odoo/odoo/other.py"]
