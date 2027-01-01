import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

BED_MODULES = "tests/test_bed_*.py"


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


# A pass of the head that was merged counts for that one merge, when the merge changed none of its files.
def is_merge_of(repository: Path, merge: str, tested: str) -> bool:
    before, *merged = git_read(repository, "rev-list", "--parents", "--max-count=1", merge).split()[1:]
    return (
        merged == [tested]
        and precedes(repository, before, tested)
        and git_read(repository, "rev-parse", f"{merge}^{{tree}}") == git_read(repository, "rev-parse", f"{tested}^{{tree}}")
    )


def passed_revision(repository: Path, marker: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", marker):
        raise ValueError("The bed receipt does not identify a commit.")
    parent = git_read(repository, "rev-parse", f"{marker}^1").strip()
    receipt: BedPass = json.loads(git_read(repository, "show", f"{marker}:bed-suite-pass"), object_pairs_hook=unique_fields)
    tested = receipt["revision"]
    if not re.fullmatch(r"[0-9a-f]{40}", tested) or (tested != parent and not is_merge_of(repository, parent, tested)):
        raise ValueError("The bed receipt is for other files than those of the build it names.")
    check_pass(receipt, tested, bed_modules(repository, parent))
    return parent


def publication_for(repository: Path, marker: str, registry: str) -> str:
    if not git_read(repository, "ls-tree", "--name-only", marker, "--", "bed-suite-image"):
        return ""
    record = git_read(repository, "show", f"{marker}:bed-suite-image").removesuffix("\n")
    if not re.fullmatch(rf"[1-9][0-9]* [1-9][0-9]* {re.escape(registry)}@sha256:[0-9a-f]{{64}}", record):
        reason = "The bed receipt does not identify one published image and attempt."
        raise ValueError(reason)
    return record


def precedes(repository: Path, earlier: str, later: str) -> bool:
    if not all(re.fullmatch(r"[0-9a-f]{40}", revision) for revision in (earlier, later)):
        reason = "Supply the full commit IDs of the installed and requested builds."
        raise ValueError(reason)
    try:
        git_read(repository, "merge-base", "--is-ancestor", earlier, later)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return True


def requested_build(repository: Path, registry: str, requested: str, serving: str) -> str:
    main_tip = git_read(repository, "rev-parse", "refs/heads/main").strip()
    marker = git_read(repository, "rev-parse", "refs/heads/bed-suite-passed").strip()
    revision = passed_revision(repository, marker)
    if revision != requested:
        reason = "This request does not name the build that passed the full bed suite."
        raise ValueError(reason)
    if precedes(repository, marker, main_tip) or not precedes(repository, requested, main_tip):
        reason = "The full-suite receipt must be separate from main and cover a commit on main."
        raise ValueError(reason)
    if requested == serving or not precedes(repository, serving, requested):
        reason = "Request a tested descendant of the installed control build."
        raise ValueError(reason)
    publication = publication_for(repository, marker, registry)
    if not publication:
        reason = "The full-suite receipt must identify the exact published attempt and image."
        raise ValueError(reason)
    return f"{revision} {publication}"


# Each receipt's last parent is the receipt before it, so an earlier build that passed can still be named.
def passed_build(repository: Path, registry: str, requested: str) -> str:
    marker = "refs/heads/bed-suite-passed"
    while True:
        marker, tested, *earlier = git_read(repository, "rev-list", "--parents", "--max-count=1", marker).split()
        if tested == requested:
            break
        if not earlier:
            reason = "This build never passed the full bed suite."
            raise ValueError(reason)
        [marker] = earlier
    passed_revision(repository, marker)
    publication = publication_for(repository, marker, registry)
    if not publication:
        reason = "The full-suite receipt for this build does not identify its published image."
        raise ValueError(reason)
    return publication


def main(repository: Path, marker: str, registry: str = "") -> None:
    revision = passed_revision(repository, marker)
    publication = publication_for(repository, marker, registry) if registry else ""
    sys.stdout.write(f"{revision} {publication}\n" if publication else f"{revision}\n")


def cli(arguments: list[str]) -> None:
    match arguments:
        case ["--requested-build", repository, registry, requested, serving]:
            sys.stdout.write(requested_build(Path(repository), registry, requested, serving) + "\n")
        case ["--passed-build", repository, registry, requested]:
            sys.stdout.write(passed_build(Path(repository), registry, requested) + "\n")
        case ["--requested-build", *_]:
            sys.exit("Supply the release repository, image registry, requested commit and installed commit.")
        case [repository, *selector]:
            main(Path(repository), *selector)
        case _:
            sys.exit("Supply the release repository and full-suite marker commit.")


if __name__ == "__main__":
    try:
        cli(sys.argv[1:])
    except subprocess.CalledProcessError:
        sys.exit("Git could not read the nightly bed receipt or its tested commit.")
    except (KeyError, AttributeError, TypeError, ValueError, OSError) as failure:
        sys.exit(f"Could not verify the nightly bed receipt: {failure}")
