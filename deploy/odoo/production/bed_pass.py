import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple, TypedDict

BED_MODULES = "tests/test_bed_*.py"


class Publication(NamedTuple):
    run: int
    attempt: int
    image: str


class BedPass(TypedDict):
    revision: str
    run: str
    collection: dict[str, list[str]]
    passed: list[str]
    skipped: dict[str, str]


def check_pass(receipt: BedPass, revision: str, modules: Iterable[str]) -> None:
    if receipt.keys() != BedPass.__annotations__.keys():
        raise ValueError("The bed receipt does not have the full-pass format.")
    if not re.fullmatch(r"[0-9a-f]{40}", receipt["revision"]) or receipt["revision"] != revision:
        raise ValueError("The bed receipt does not name its tested parent.")
    if not re.fullmatch(r"nightly-run-[A-Za-z0-9]{8}", receipt["run"]):
        raise ValueError("The bed receipt does not identify a nightly run.")
    collection, passed, skipped = receipt["collection"], receipt["passed"], receipt["skipped"]
    if type(collection) is not dict or type(passed) is not list or type(skipped) is not dict:
        raise ValueError("The bed receipt does not contain case lists.")
    if any("::" not in node for node in collection) or {node.split("::", 1)[0] for node in collection} != set(modules):
        raise ValueError("The bed receipt does not cover every bed test module in the tested commit.")
    passed_nodes = set(passed)
    if (
        not passed
        or len(passed_nodes) != len(passed)
        or passed_nodes & skipped.keys()
        or passed_nodes | skipped.keys() != collection.keys()
    ):
        raise ValueError("The bed receipt does not report one result for every collected case.")
    if any(type(collection[node]) is not list or reason not in collection[node] for node, reason in skipped.items()):
        raise ValueError("The bed receipt reports a skip without its named optional fixture.")


def git_read(repository: Path, *arguments: str) -> str:
    command = ["git", "-C", str(repository), *arguments]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout  # noqa: S603


def bed_modules(repository: Path, revision: str) -> list[str]:
    names = git_read(repository, "ls-tree", "--name-only", f"{revision}:tests").splitlines()
    paths = (Path("tests") / name for name in names)
    return [path.as_posix() for path in paths if path.match(BED_MODULES)]


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("The bed receipt contains duplicate fields or case names.")
    return fields


def passed_revision(repository: Path, marker: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", marker):
        raise ValueError("The bed receipt does not identify a commit.")
    parent = git_read(repository, "rev-parse", f"{marker}^1").strip()
    receipt: BedPass = json.loads(git_read(repository, "show", f"{marker}:bed-suite-pass"), object_pairs_hook=unique_fields)
    check_pass(receipt, parent, bed_modules(repository, parent))
    return parent


def publication_for(repository: Path, marker: str, registry: str) -> Publication | None:
    if not git_read(repository, "ls-tree", "--name-only", marker, "--", "bed-suite-image"):
        return None
    record = git_read(repository, "show", f"{marker}:bed-suite-image").removesuffix("\n")
    publication = re.fullmatch(rf"([1-9][0-9]*) ([1-9][0-9]*) ({re.escape(registry)}@sha256:[0-9a-f]{{64}})", record)
    if publication is None:
        raise ValueError("The bed receipt does not identify one published image and attempt.")
    return Publication(int(publication[1]), int(publication[2]), publication[3])


def main(repository: Path, marker: str, registry: str = "") -> None:
    revision = passed_revision(repository, marker)
    if registry and (publication := publication_for(repository, marker, registry)):
        sys.stdout.write(f"{revision} {publication.run} {publication.attempt} {publication.image}\n")
        return
    sys.stdout.write(f"{revision}\n")


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), *sys.argv[2:])
    except subprocess.CalledProcessError:
        sys.exit("Git could not read the nightly bed receipt or its tested commit.")
    except (KeyError, AttributeError, TypeError, ValueError, OSError) as error:
        sys.exit(f"Could not verify the nightly bed receipt: {error}")
