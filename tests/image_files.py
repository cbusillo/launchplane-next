import hashlib
import json
import subprocess
import tarfile
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, NamedTuple

# The one file and the labels that name the commit and the run an image was built from.
NAMES_THE_BUILD: Final = "opt/project/revision"
LABELS: Final = {"org.opencontainers.image.revision", "launchplane.run-id", "launchplane.run-attempt"}


class Entry(NamedTuple):
    kind: bytes
    mode: int
    owner: tuple[int, int]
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
            attributes = tuple(sorted((key, value) for key, value in item.pax_headers.items() if not key.endswith("time")))
            entries[item.name] = Entry(item.type, item.mode, (item.uid, item.gid), item.linkname, attributes, content)
    return entries


def differences(tested: Path, published: Path) -> list[str]:
    """Name everything but dates and the build's own name that differs between two saved images."""
    found: set[str] = set()
    with tarfile.open(tested) as first, tarfile.open(published) as second:
        manifests = [read_json(archive, "manifest.json")[0] for archive in (first, second)]
        settings, other = (
            read_json(archive, manifest["Config"]) for archive, manifest in zip((first, second), manifests, strict=True)
        )
        for each in (settings["config"], other["config"]):
            labels: dict[str, str] = each.get("Labels") or {}
            each["Labels"] = {name: value for name, value in labels.items() if name not in LABELS}
        for one, two, names in (
            (settings["config"], other["config"], settings["config"].keys() | other["config"].keys()),
            (settings, other, ("architecture", "os")),
        ):
            found |= {f"setting {name}" for name in names if one.get(name) != two.get(name)}
        layers = zip_longest(
            zip(settings["rootfs"]["diff_ids"], manifests[0]["Layers"], strict=True),
            zip(other["rootfs"]["diff_ids"], manifests[1]["Layers"], strict=True),
        )
        for number, (one, two) in enumerate(layers):
            if one is None or two is None:
                found.add(f"layer {number}")
            elif one[0] != two[0]:
                before, after = read_layer(first, one[1]), read_layer(second, two[1])
                found |= {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    return sorted(found - {NAMES_THE_BUILD})


def image_differences(tested: str, published: str) -> list[str]:
    with TemporaryDirectory(prefix="launchplane-images-") as folder:
        saved = [Path(folder) / name for name in ("tested.tar", "published.tar")]
        for image, path in zip((tested, published), saved, strict=True):
            subprocess.run(["docker", "pull", "--quiet", "--platform", "linux/amd64", image], check=True, capture_output=True)  # noqa: S603, S607
            subprocess.run(["docker", "save", "--output", str(path), image], check=True, capture_output=True)  # noqa: S603, S607
        return differences(*saved)
