import argparse
import json
import subprocess
import sys
import tarfile
from contextlib import suppress
from pathlib import Path
from threading import Event
from typing import Any, Final

from githubkit import GitHub

from deploy.odoo.production.bed_pass import BedPass, bed_modules, check_pass, is_merge_of, unique_fields
from launchplane.git_host import GitHostError, ProductionBuild, main_build, verified_manifest
from tests.image_files import image_differences
from tests.release_evidence import (
    CI_WORKFLOW,
    DNS_MODULE,
    HOSTED_WORKFLOW,
    OWNER,
    PUBLISHER,
    REPO,
    GitHubHalf,
    Unfinished,
    check_progress,
)

# The launcher runs the full suite on the merge itself when it reads this status.
DOES_NOT_COUNT: Final = 3


class DoesNotCount(ValueError):
    pass


def without_dns(collection: dict[str, list[str]]) -> dict[str, list[str]]:
    return {node: skips for node, skips in collection.items() if node.partition("::")[0] != DNS_MODULE}


def head_image(client: GitHub[Any], tested: str) -> str:
    runs = client.rest.actions.list_workflow_runs(
        OWNER, REPO, Path(CI_WORKFLOW).name, event="pull_request", head_sha=tested, status="success", per_page=100
    ).parsed_data.workflow_runs
    numbers = [run.id for run in runs if run.head_sha == tested]
    if not numbers:
        raise DoesNotCount(f"CI published no image of {tested} to compare with.")
    try:
        manifest = verified_manifest(client, PUBLISHER, max(numbers))
    except GitHostError as error:
        raise DoesNotCount(f"The image of {tested} could not be read. {error}") from None
    return f"{PUBLISHER.image}@{manifest.digest}"


def full_receipt(early: BedPass, collection: dict[str, list[str]], dns: dict[str, str | None], modules: list[str]) -> BedPass:
    if early["collection"] != without_dns(collection):
        raise DoesNotCount("The early run didn't cover the cases this commit has now.")
    receipt: BedPass = {
        "revision": early["revision"],
        "run": early["run"],
        "collection": collection,
        "passed": sorted([*early["passed"], *(node for node, skipped in dns.items() if skipped is None)]),
        "skipped": early["skipped"] | {node: skipped for node, skipped in dns.items() if skipped is not None},
    }
    check_pass(receipt, early["revision"], modules)
    return receipt


def carry_over(merge: str, early: BedPass, collection: dict[str, list[str]], reader: Path) -> tuple[BedPass, ProductionBuild]:
    tested = early["revision"]
    if not is_merge_of(Path.cwd(), merge, tested):
        raise DoesNotCount(f"{merge} is not the merge of {tested} alone, or it holds other files.")
    github = GitHubHalf(merge, collection, {}, reader)
    # The early pass holds the hosted results, so main's own needn't finish. A failure there still stops the release.
    del github.jobs[HOSTED_WORKFLOW]

    def read(client: GitHub[Any]) -> tuple[dict[str, str | None], ProductionBuild, str]:
        return github.reports(client), main_build(client, PUBLISHER, merge), head_image(client, tested)

    def look_for_failures(client: GitHub[Any]) -> None:
        with suppress(Unfinished):
            check_progress(client, merge, HOSTED_WORKFLOW, {}, collection)

    dns, build, image = github.keep_asking(read, Event())
    receipt = full_receipt(early, collection, dns, bed_modules(Path.cwd(), merge))
    try:
        found = image_differences((image, tested), (build.image, merge))
    except (subprocess.CalledProcessError, OSError, tarfile.TarError) as error:
        raise DoesNotCount(f"The images could not be compared. {error} {getattr(error, 'stderr', '') or ''}") from None
    if found:
        raise DoesNotCount(f"The published image is not the tested one. {len(found)} differ: {', '.join(found[:10])}.")
    github.keep_asking(look_for_failures, Event())
    return receipt, build


def main() -> int:
    parser = argparse.ArgumentParser(description="Let a pass of a merged head count for its merge, if nothing differs.")
    parser.add_argument("merge")
    parser.add_argument("early", type=Path)
    parser.add_argument("collection", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--github-reader", type=Path, required=True)
    args = parser.parse_args()
    early, collection = (json.loads(path.read_text(), object_pairs_hook=unique_fields) for path in (args.early, args.collection))
    try:
        receipt, build = carry_over(args.merge, early, collection, args.github_reader)
    except DoesNotCount as reason:
        sys.stderr.write(f"The early pass doesn't count. {reason}\n")
        return DOES_NOT_COUNT
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"{error} {error.stderr or ''}\n")
    except (GitHostError, ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    args.output.mkdir()
    (args.output / "image.txt").write_text(f"{build.run} {build.attempt} {build.image}\n")
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
