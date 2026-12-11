"""Stage provider client source from named git revisions for the bed tests."""

import argparse
import io
import shutil
import subprocess
from pathlib import Path
from tarfile import open as open_tar
from tempfile import TemporaryDirectory

SOURCES = {
    "opw": (
        "addons/ebay_connector/services/ebay_client.py",
        "addons/shipstation_connector/services/client.py",
        "addons/shopify_sync/services/shopify/gql",
        "addons/shopify_sync/services/shopify/helpers.py",
        "addons/shopify_sync/migrations/shopify_identity.py",
    ),
    "cm": ("addons/cm_custom/models/quickbooks_online.py", "addons/cm_data_import/services/timexpress.py"),
    "shared": ("printnode_direct_print/transport.py", "authentik_sso/models/id_token.py"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for source in SOURCES:
        parser.add_argument(f"--{source}", nargs=2, metavar=("REPOSITORY", "REVISION"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        parser.error("Install uv before staging the TimeXpress driver wheel.")
    with TemporaryDirectory(prefix="provider-source-") as directory:
        root = Path(directory)
        for source, files in SOURCES.items():
            repository, revision = getattr(args, source)
            archive = subprocess.check_output(["git", "-C", repository, "archive", revision, "--", *files])  # noqa: S603, S607
            with open_tar(fileobj=io.BytesIO(archive)) as bundle:
                bundle.extractall(root / source, filter="data")
        subprocess.run(  # noqa: S603
            [
                uv,
                "pip",
                "install",
                "--target",
                str(root / "pydeps"),
                "--python-platform",
                "x86_64-manylinux_2_28",
                "--python-version",
                "3.14",
                "--only-binary=:all:",
                "pymssql==2.3.13",
            ],
            check=True,
        )
        with open_tar(args.output, "w:gz") as bundle:
            for path in sorted(root.iterdir()):
                bundle.add(path, arcname=path.name)


if __name__ == "__main__":
    main()
