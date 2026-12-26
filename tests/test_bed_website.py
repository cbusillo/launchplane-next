from pathlib import Path
from subprocess import CalledProcessError

import pytest

from tests.bed import needs_test_bed, odoo_exec
from tests.recorded_git_host import RUN, build_of

pytestmark = needs_test_bed


def test_a_websites_form_arrives_or_says_it_failed_while_its_private_values_and_build_change() -> None:
    probe = Path(__file__).with_name("bed_website.py").read_text()
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", build_of(RUN), given=probe)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201
