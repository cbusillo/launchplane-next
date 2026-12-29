from pathlib import Path
from subprocess import CalledProcessError

import pytest

from tests.bed import needs_test_bed, odoo_compose, odoo_exec, on_control
from tests.bed_website import TAKEOVER_BASE
from tests.recorded_git_host import RUN, build_of

pytestmark = needs_test_bed
PROBE = Path(__file__).with_name("bed_website.py").read_text()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("settings", id="a form arrives or says it failed while a value and the build change"),
        pytest.param("database", id="both parts of a site with a database change and restore their keys on its own data"),
    ],
)
def test_a_website_keeps_serving_with_its_own_private_values(case: str) -> None:
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", case, build_of(RUN), given=PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201


# It turns the control guest into an old tool's host, so it needs a pair of its own.
@pytest.mark.isolated_bed
def test_a_websites_form_keeps_arriving_while_its_old_container_is_taken_over_given_back_and_released() -> None:
    worker = on_control(f"{odoo_compose()} ps -q worker").strip()
    image = on_control(f"docker inspect --format '{{{{.Image}}}}' {worker}").strip()
    tools = "-v /var/run/docker.sock:/var/run/docker.sock -v /usr/bin/docker:/usr/local/bin/docker:ro"
    run = f"docker run --rm -i --user 0 --network host --add-host form.example.invalid:127.0.0.1 {tools}"
    try:
        proof = on_control(f"{run} --entrypoint /venv/bin/python {image} - takeover {TAKEOVER_BASE}", given=PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201
