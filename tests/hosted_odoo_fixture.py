import json
import os
import shlex
from collections.abc import Iterator
from pathlib import Path

import pytest

from launchplane.odoo import USER
from launchplane.product import Product
from tests import bed_odoo
from tests.bed import on_control, on_scratch
from tests.odoo_product import TK, first_start_product
from tests.recorded_git_host import LATER_RUN, RUN

IMAGE = "hosted-orchard"
MODULE = "hosted_orchard"


def public_builds() -> dict[int, str]:
    dockerfile = Path(__file__).resolve().parents[1] / "deploy/odoo/Dockerfile"
    base = next(line.split()[1] for line in dockerfile.read_text().splitlines() if line.startswith("FROM "))
    addon = f"/odoo/addons/{MODULE}"
    manifest = {"name": "Hosted Orchard", "depends": ["crm", "website"], "installable": True}
    builds: dict[int, str] = {}
    for run in (RUN, LATER_RUN):
        tag = f"{IMAGE}:{run}"
        recipe = (
            f"FROM {base}\nUSER root\nRUN mkdir -p {addon} && touch {addon}/__init__.py "
            f"&& echo {shlex.quote(repr(manifest))} > {addon}/__manifest__.py\n"
            f"LABEL hosted-orchard.build={run}\nUSER {USER}\n"
        )
        on_scratch(f"docker build -q -t {tag} -", given=recipe)
        build = f"{IMAGE}@{on_scratch(f'docker image inspect -f {{{{.Id}}}} {tag}').strip()}"
        on_scratch(f"docker image inspect {build} >/dev/null")
        builds[run] = build
    return builds


def public_product(description: Product, *, modules: tuple[str, ...] | None = None) -> Product:
    if description.odoo is None:
        return description
    public_modules = ["base"] if modules == ("base",) else [MODULE]
    if modules and "auth_oauth" in modules:
        public_modules.append("auth_oauth")
    recipe = description.odoo.model_copy(
        update={"image": IMAGE, "modules": public_modules, "addons_path": ["/odoo/addons", "/odoo/odoo/addons"]}
    )
    return description.model_copy(update={"odoo": recipe})


@pytest.fixture(scope="session", autouse=True)
def hosted_odoo_product(request: pytest.FixtureRequest) -> Iterator[None]:
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        pytest.fail("The public Odoo fixture trial needs its disposable GitHub-hosted runner.")
    [test_module] = {item.module for item in request.session.items if isinstance(item, pytest.Function)}
    builds = public_builds()

    def describe(name: str, description: Product = TK) -> None:
        recipe = description.odoo
        chosen = None if recipe is None else tuple(recipe.modules)
        bed_odoo.describe(name, public_product(description, modules=chosen))

    def seed(name: str, lane: str, modules: list[str] | None = None, *, attachment: bool = True) -> None:
        bed_odoo.seed(name, lane, modules if modules is not None else [MODULE], attachment=attachment, build=builds[RUN])

    def publisher() -> None:
        folder = shlex.quote(bed_odoo.publisher_directory())
        on_control(f"mkdir -p {folder} && cat > {folder}/builds.json", given=json.dumps(builds))
        bed_odoo.serve_recorded_git_host()

    def first_start_description(modules: tuple[str, ...] | None = None) -> Product:
        return public_product(first_start_product(), modules=modules)

    with pytest.MonkeyPatch.context() as fixture:
        fixture.setattr(bed_odoo, "TK", public_product(TK))
        fixture.setattr(bed_odoo, "build_of", builds.__getitem__)
        replacements = {
            "build_of": builds.__getitem__,
            "describe": describe,
            "seed": seed,
            "serve_recorded_git_host": publisher,
            "watch_description": first_start_description,
        }
        for attribute, replacement in replacements.items():
            fixture.setattr(test_module, attribute, replacement)
        yield
