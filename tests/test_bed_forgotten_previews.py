from collections.abc import Iterator
from uuid import uuid4

import pytest

from tests.bed import describe_bed_product, move_lane, needs_test_bed, odoo_shell, on_scratch, settle_fixture_lane, wait_for
from tests.test_bed_data_set import BUILD_A, DESCRIPTION, build_pretend_product, request

pytestmark = needs_test_bed
FORGET = """
lanes = [("product_id.name", "=", {product!r}), ("name", "like", "preview-")]
env["launchplane.request"].sudo().search([("product", "=", {product!r})]).unlink()
env["launchplane.lane.registration"].sudo().search(lanes).unlink()
env.cr.commit()
"""
# The look and the removal are the real ones. Only GitHub's answer is given.
LOOK = """
from threading import Event
from unittest.mock import MagicMock, patch
from launchplane.git_host import GitHostError, PreviewChange, PreviewChanges
from odoo.addons.launchplane import event_intake

product = env["launchplane.product"].search([("name", "=", {product!r})])
git = MagicMock(source=event_intake.RequestStore.description(product).publishing_source)

def previews(asked):
    if {closed!r} is None:
        raise GitHostError("GitHub does not answer.")
    opened = [PreviewChange(number, "head", True) for number in sorted(asked - {closed!r})]
    return PreviewChanges(opened, asked & {closed!r}, set())

git.previews.side_effect = previews
git.publication.return_value = None
wake = event_intake.Wake(git.source.repository, 1, "wake")
with patch.object(event_intake.git_host, "reader"), patch.object(event_intake, "EventSource", return_value=git):
    event_intake.reconcile(env.registry, wake, Event())
"""


@pytest.fixture
def product() -> Iterator[str]:
    name = f"forgotten-{uuid4().hex[:8]}"
    build_pretend_product(BUILD_A, "a")
    describe_bed_product(name, DESCRIPTION)
    try:
        yield name
    finally:
        look(name, {41, 42})
        wait_for(lambda: not parts(name), seconds=120)
        for lane in ("preview-41", "preview-42"):
            settle_fixture_lane(name, lane)


def look(product: str, closed: set[int] | None) -> None:
    odoo_shell(LOOK.format(product=product, closed=closed), executor=True)


def parts(product: str) -> set[str]:
    marked = f"--filter label=launchplane.product={product} --format '{{{{.Label \"launchplane.lane\"}}}}'"
    commands = (f"docker ps --all {marked}", f"docker volume ls {marked}", f"docker network ls {marked}")
    return {
        f"{kind} of {lane}"
        for kind, command in zip(("container", "volume", "network"), commands, strict=True)
        for lane in on_scratch(command).split()
    }


def test_a_running_preview_without_a_record_goes_with_its_data_once_its_change_closed(product: str) -> None:
    for lane in ("preview-41", "preview-42"):
        assert move_lane(product, lane, BUILD_A)[0] == 200
    publisher = {"repository": f"fixture/{product}", "workflow": ".github/workflows/build.yml", "image": f"example.com/{product}"}
    describe_bed_product(product, DESCRIPTION | {"publisher": publisher})
    odoo_shell(FORGET.format(product=product))
    running = parts(product)
    assert running == {f"{kind} of {lane}" for kind in ("container", "volume", "network") for lane in ("preview-41", "preview-42")}

    look(product, None)
    asked = f"print(env['launchplane.request'].sudo().search_count([('product', '=', {product!r})]))"
    assert odoo_shell(asked).strip().endswith("0"), "GitHub did not answer, so nothing may be asked to go."
    look(product, {41})
    wait_for(lambda: not any(part.endswith("preview-41") for part in parts(product)), seconds=120)
    assert parts(product) == {part for part in running if part.endswith("preview-42")}
    assert request("preview-42", "GET", "/health", product=product)[0] == 200
