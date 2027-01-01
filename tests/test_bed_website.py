import shlex
from pathlib import Path
from subprocess import CalledProcessError

import pytest

from tests.bed import needs_test_bed, odoo_compose, odoo_exec, on_control
from tests.bed_website import TAKEOVER_BASE, TAKEOVER_DATABASE
from tests.odoo_product import TK
from tests.recorded_git_host import RUN, build_of

pytestmark = [needs_test_bed, pytest.mark.independent]
PROBE = Path(__file__).with_name("bed_website.py").read_text()
SWAP = Path(__file__).parents[1] / "scripts/swap-swarm-pair.py"
DATABASE_PROBE = Path(__file__).with_name("bed_site_database.py").read_text()
COPY_PROBE = Path(__file__).with_name("bed_website_copy.py").read_text()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("settings", id="a form arrives or says it failed while a value and the build change"),
        pytest.param("keys", id="both parts of a site with a database change and restore their keys on its own data"),
    ],
)
def test_a_website_keeps_serving_with_its_own_private_values(case: str) -> None:
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", case, build_of(RUN), given=PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201


def test_a_site_returns_to_its_earlier_build_after_a_cleanup_with_the_registry_gone() -> None:
    try:
        odoo_exec("worker", "/venv/bin/python", "-", "way back", TAKEOVER_BASE, given=PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)


def test_a_websites_own_database_change_reaches_live_data_only_after_it_worked_on_a_copy() -> None:
    assert TK.database is not None
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", build_of(RUN), TK.database.image, given=DATABASE_PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201


def test_a_websites_testing_copy_opens_only_without_its_live_private_details_and_two_releases_follow() -> None:
    assert TK.database is not None
    try:
        proof = odoo_exec("worker", "/venv/bin/python", "-", build_of(RUN), TK.database.image, given=COPY_PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201


# It turns the control guest into an old tool's host, so each case needs a pair of its own.
def take_over_on_control(exercise: str, *others: str, base: str = "") -> None:
    worker = on_control(f"{odoo_compose()} ps -q worker").strip()
    image = on_control(f"docker inspect --format '{{{{.Image}}}}' {worker}").strip()
    plugins = "/usr/libexec/docker/cli-plugins"
    tools = f"-v /var/run/docker.sock:/var/run/docker.sock -v /usr/bin/docker:/usr/local/bin/docker:ro -v {plugins}:{plugins}:ro"
    run = f"docker run --rm -i --user 0 --network host --add-host form.example.invalid:127.0.0.1 {tools}"
    arguments = shlex.join((exercise, base or image, *others))
    try:
        proof = on_control(f"{run} --entrypoint /venv/bin/python {image} - {arguments}", given=PROBE)
    except CalledProcessError as error:
        pytest.fail("\n".join(part for part in (error.stdout, error.stderr) if part), pytrace=False)
    print(proof, end="")  # noqa: T201


@pytest.mark.isolated_bed
def test_a_websites_form_keeps_arriving_while_its_old_container_is_taken_over_given_back_and_released() -> None:
    take_over_on_control("takeover", base=TAKEOVER_BASE)


@pytest.mark.isolated_bed
def test_a_websites_own_database_moves_whole_and_the_old_site_returns_until_the_switch() -> None:
    take_over_on_control("database", TAKEOVER_DATABASE, SWAP.read_text())
