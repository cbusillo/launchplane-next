import os
import shlex
import subprocess

from launchplane.storage import OVERLAY_IMAGE
from tests.backup_fixture import Bed, on_bed
from tests.bed_setup import registry_auth
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.website_builds import prepare_websites


def warm_scratch(bed: Bed) -> None:
    subprocess.run(["./scripts/prepare-bed-packages", bed.scratch], check=True)  # noqa: S603
    prepare_websites()
    on_bed([bed.scratch], f"docker pull --quiet {shlex.quote(OVERLAY_IMAGE)}")
    images = (build_of(RUN), build_of(LATER_RUN))
    pulls = shlex.join(images)
    on_bed(
        [bed.scratch],
        f"""
set -eu
test "$(findmnt -n -o FSTYPE /dev/shm)" = tmpfs
umask 077
config=$(mktemp -d /dev/shm/lp-registry.XXXXXXXX)
trap 'rm -f "$config/config.json"; rmdir "$config"' EXIT
cat > "$config/config.json"
for image in {pulls}; do docker --config "$config" pull --quiet "$image"; done
""",
        given=registry_auth(images[0].partition("/")[0]),
    )


def main() -> None:
    bed = Bed.from_env(dict(os.environ))
    bed.verify()
    subprocess.run(["./scripts/deploy-control", "--bed-image-only"], check=True)
    warm_scratch(bed)


if __name__ == "__main__":
    main()
