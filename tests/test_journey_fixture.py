from launchplane.instance import LaneBuild
from launchplane.product import Product
from launchplane.steps import Outcome
from tests.journey import fixture_data
from tests.pretend_host import GENERATION, PretendHost, PretendProxy, lanes_on


def test_a_fresh_journey_preview_initializes_before_starting_odoo() -> None:
    repository = "owner/lp-journey-odoo"
    product = Product.model_validate(fixture_data(repository, odoo=True))
    preview = LaneBuild(
        product="journey-odoo",
        lane="preview-1",
        build=f"ghcr.io/{repository}@sha256:{'a' * 64}",
        published=True,
    )
    proxy = PretendProxy(PretendHost())
    result = lanes_on(proxy, product).move(preview, GENERATION, 1, recover_first=True)

    assert result.outcome is Outcome.SWITCHED
    assert proxy.loaded_to(result.web_address) == result.container_receiving_visitors
    actions = proxy.host.actions
    initialized = f"initialize {result.data_set}"
    started = f"start {result.container_receiving_visitors}"
    assert initialized in actions and actions.index(initialized) < actions.index(started)
