import re
import sys
from typing import Final

from githubkit.exception import GitHubException
from pydantic import TypeAdapter, ValidationError

from launchplane.git_host import GitHostError, QualifiedBuild, public_reader, qualified_main_build
from launchplane.workflow import Publisher

PRODUCT: Final = "launchplane"
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
PUBLISHER: Final = Publisher(
    repository="cbusillo/launchplane-next", workflow=".github/workflows/ci.yml", image="ghcr.io/cbusillo/launchplane-next"
)


# Only the gated release moves Launchplane's own production, and nothing moves its other lanes.
def is_control(product: str, lane: str) -> bool:
    return product == PRODUCT and lane != "production"


def find_release(serving_revision: str) -> QualifiedBuild | None:
    try:
        with public_reader() as client:
            return qualified_main_build(client, PUBLISHER, serving_revision)
    except (GitHubException, ValidationError) as error:
        raise GitHostError("Could not read Launchplane's qualified build from the git host. Retry when it answers.") from error


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Supply the source revision read from the serving Launchplane image.")
    try:
        build = find_release(sys.argv[1])
    except GitHostError as error:
        raise SystemExit(str(error)) from None
    if build is not None:
        sys.stdout.write(TypeAdapter(QualifiedBuild).dump_json(build).decode() + "\n")


if __name__ == "__main__":
    main()
