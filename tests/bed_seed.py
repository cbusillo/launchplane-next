import os
import shlex
import subprocess
from pathlib import Path

from deploy.odoo.host_access import EXCHANGE_IMAGE
from launchplane.proxy import BACK_SOON_PAGE, TRAEFIK_IMAGE
from launchplane.storage import OVERLAY_IMAGE
from tests.backup_fixture import Bed, on_bed
from tests.bed_setup import registry_auth
from tests.bed_website import TAKEOVER_IMAGES
from tests.odoo_product import TK
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.website_builds import prepare_websites

CONTROL_COMPOSE = Path("deploy/odoo/compose.yaml")
PRETEND_PRODUCT = Path("tests/pretend_product/Dockerfile")


# Docker Hub limits downloads by address, and live sites share this one. A pair still downloads an image missing here.
def store_public_images(bed: Bed) -> None:
    assert TK.database is not None
    on_bed([bed.control], "docker compose -f - pull --quiet db", given=CONTROL_COMPOSE.read_text())
    pretend_base = next(line.split()[1] for line in PRETEND_PRODUCT.read_text().splitlines() if line.startswith("FROM "))
    scratch = (pretend_base, OVERLAY_IMAGE, EXCHANGE_IMAGE, TK.database.image, TRAEFIK_IMAGE, BACK_SOON_PAGE.image)
    for shell, images in ((bed.control, TAKEOVER_IMAGES), (bed.scratch, scratch)):
        on_bed([shell], "\n".join(["set -e", *(shlex.join(["docker", "pull", "--quiet", image]) for image in images)]))


def warm_scratch(bed: Bed) -> None:
    subprocess.run(["./scripts/prepare-bed-packages", bed.scratch], check=True)  # noqa: S603
    prepare_websites()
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
    store_public_images(bed)
    warm_scratch(bed)


if __name__ == "__main__":
    main()
