import hashlib
import json
import subprocess
import tarfile
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, NamedTuple

REVISION_FILE: Final = "opt/project/revision"
REVISION_LABEL: Final = "org.opencontainers.image.revision"
RUN_LABELS: Final = {"launchplane.run-id", "launchplane.run-attempt"}
DATES: Final = {"mtime", "atime", "ctime"}


class Entry(NamedTuple):
    kind: bytes
    mode: int
    owner: tuple[int, int]
    device: tuple[int, int]
    link: str
    attributes: tuple[tuple[str, str], ...]
    content: str


def read_json(archive: tarfile.TarFile, name: str) -> Any:  # noqa: ANN401 each file has its own shape
    stream = archive.extractfile(name)
    assert stream is not None
    return json.load(stream)


def read_layer(archive: tarfile.TarFile, name: str) -> dict[str, Entry]:
    entries: dict[str, Entry] = {}
    packed = archive.extractfile(name)
    assert packed is not None
    with tarfile.open(fileobj=packed, mode="r|*") as layer:
        for item in layer:
            stream = layer.extractfile(item) if item.isfile() else None
            content = hashlib.sha256(stream.read()).hexdigest() if stream else ""
            attributes = tuple(sorted((key, value) for key, value in item.pax_headers.items() if key not in DATES))
            entries[item.name] = Entry(
                item.type, item.mode, (item.uid, item.gid), (item.devmajor, item.devminor), item.linkname, attributes, content
            )
    return entries


def read_settings(archive: tarfile.TarFile, commit: str) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    manifest = read_json(archive, "manifest.json")[0]
    image = read_json(archive, manifest["Config"])
    labels: dict[str, str] = image["config"].get("Labels") or {}
    named = {name: "its own" if (name, value) == (REVISION_LABEL, commit) else value for name, value in labels.items()}
    settings = image["config"] | {"Labels": {name: value for name, value in named.items() if name not in RUN_LABELS}}
    settings |= {name: image.get(name) for name in ("architecture", "os")}
    return settings, list(zip(image["rootfs"]["diff_ids"], manifest["Layers"], strict=True))


def read_entries(archive: tarfile.TarFile, name: str, commit: str) -> dict[str, Entry]:
    entries = read_layer(archive, name)
    own = entries.get(REVISION_FILE)
    if own and own.content == hashlib.sha256(f"{commit}\n".encode()).hexdigest():
        entries[REVISION_FILE] = own._replace(content="its own")
    return entries


def differences(tested: tuple[Path, str], published: tuple[Path, str]) -> list[str]:
    """Name all that differs between two saved images but dates, runs, and the commit each of them was built from."""
    (first_path, first_commit), (second_path, second_commit) = tested, published
    with tarfile.open(first_path) as first, tarfile.open(second_path) as second:
        settings, layers = read_settings(first, first_commit)
        other, others = read_settings(second, second_commit)
        found = {f"setting {name}" for name in settings.keys() | other.keys() if settings.get(name) != other.get(name)}
        for number, (one, two) in enumerate(zip_longest(layers, others)):
            if one is None or two is None:
                found.add(f"layer {number}")
            elif one[0] != two[0]:
                before, after = read_entries(first, one[1], first_commit), read_entries(second, two[1], second_commit)
                found |= {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    return sorted(found)


def image_differences(tested: tuple[str, str], published: tuple[str, str]) -> list[str]:
    """Compare two published images, each given with the commit it was built from."""
    with TemporaryDirectory(prefix="launchplane-images-") as folder:
        saved = [Path(folder) / name for name in ("tested.tar", "published.tar")]
        for (image, _), path in zip((tested, published), saved, strict=True):
            subprocess.run(["docker", "pull", "--quiet", "--platform", "linux/amd64", image], check=True, capture_output=True)  # noqa: S603, S607
            subprocess.run(["docker", "save", "--output", str(path), image], check=True, capture_output=True)  # noqa: S603, S607
        return differences((saved[0], tested[1]), (saved[1], published[1]))
