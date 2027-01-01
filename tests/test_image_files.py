import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from tests.image_files import differences

FILES = {"opt/project/revision": "tested\n", "opt/project/addons/page.py": "same", "opt/project/door.conf": "same"}
CONFIG = {"Env": ["PATH=/bin"], "User": "ubuntu", "Labels": {"org.opencontainers.image.revision": "tested", "kept": "yes"}}


def packed(entries: dict[str, str], *, when: int = 0, **owner: int) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, content in entries.items():
            item = tarfile.TarInfo(name)
            item.size, item.mtime = len(content), when
            for key, value in owner.items():
                setattr(item, key, value)
            archive.addfile(item, io.BytesIO(content.encode()))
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


OWN = {"Labels": {"org.opencontainers.image.revision": "merged", "kept": "yes"}}
MERGED = FILES | {"opt/project/revision": "merged\n"}


@pytest.mark.parametrize(
    ("layers", "config", "named"),
    [
        pytest.param([packed(MERGED, when=9)], OWN, [], id="only dates and its own commit"),
        pytest.param([packed(MERGED | {"opt/project/door.conf": "other"})], OWN, ["opt/project/door.conf"], id="a file"),
        pytest.param([packed(MERGED | {"opt/extra": ""})], OWN, ["opt/extra"], id="one more file"),
        pytest.param([packed(MERGED, uid=7)], OWN, sorted(FILES), id="an owner"),
        pytest.param([packed(MERGED), packed({"opt/late": ""})], OWN, ["layer 1"], id="one more layer"),
        pytest.param([packed(MERGED)], OWN | {"User": "root"}, ["setting User"], id="a setting"),
        pytest.param([packed(MERGED)], {"Labels": OWN["Labels"] | {"kept": "no"}}, ["setting Labels"], id="a label"),
        pytest.param([packed(FILES | {"opt/project/revision": "x"})], OWN, ["opt/project/revision"], id="a wrong commit file"),
        pytest.param([packed(MERGED)], {}, ["setting Labels"], id="another commit's label"),
    ],
)
def test_two_images_are_the_same_only_if_nothing_but_the_builds_name_differs(
    tmp_path: Path, layers: list[bytes], config: dict[str, Any], named: list[str]
) -> None:
    tested = saved(tmp_path / "tested.tar", [packed(FILES)], CONFIG)
    published = saved(tmp_path / "published.tar", layers, CONFIG | config)
    assert differences((tested, "tested"), (published, "merged")) == named
