import io
import os
import shlex
from base64 import b64encode
from pathlib import Path
from subprocess import CalledProcessError
from tarfile import open as open_tar
from tempfile import TemporaryDirectory

import pytest

from tests.bed import needs_test_bed, odoo_directory, on_control, optional_bed_fixture

pytestmark = needs_test_bed
RUNNER = """
import base64
import subprocess
import sys
from tempfile import TemporaryDirectory

with TemporaryDirectory(prefix="lp-prov-") as stage:
    status = subprocess.run(
        ["bash", "-c", sys.argv[1], "provider-bed", stage, sys.argv[2], sys.argv[3]],
        input=base64.b64decode(sys.stdin.buffer.read()),
    ).returncode
sys.exit(status)
"""


@optional_bed_fixture(not os.getenv("LAUNCHPLANE_PROVIDER_BUNDLE"), reason="requires the staged provider source bundle")
def test_product_clients_use_the_declared_stand_in_providers() -> None:
    fixture = Path(os.environ["LAUNCHPLANE_PROVIDER_BUNDLE"])
    source = Path(__file__).parent
    with TemporaryDirectory(prefix="provider-proof-") as staging:
        root = Path(staging)
        with open_tar(fixture) as archive:
            archive.extractall(root, filter="data")
        tests = root / "tests"
        tests.mkdir()
        (tests / "__init__.py").touch()
        for name in ("provider_client_bed.py", "provider_stand_ins.py"):
            (tests / name).write_bytes((source / name).read_bytes())
        package = root / "launchplane"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "test_settings.py").write_bytes((source.parent / "src/launchplane/test_settings.py").read_bytes())
        data = io.BytesIO()
        with open_tar(fileobj=data, mode="w") as archive:
            for path in sorted(root.iterdir()):
                archive.add(path, arcname=path.name)
        command = shlex.join(
            [
                "python3",
                "-c",
                RUNNER,
                (source / "provider_bed.sh").read_text(),
                odoo_directory(),
                os.environ.get("LAUNCHPLANE_CONTROL_CONTAINER", ""),
            ]
        )
        try:
            result = on_control(command, given=b64encode(data.getvalue()).decode())
        except CalledProcessError as error:
            pytest.fail(error.stderr or error.stdout, pytrace=False)
    assert "The six HTTP provider clients passed" in result
    assert "The TimeXpress client passed" in result
