from typing import Literal

from launchplane import steps
from launchplane.instance import BACK_SOON
from launchplane.steps import MaintenanceOutcome
from launchplane.telling import Answered, Said, Witness
from tests.pretend_host import WEB_ADDRESS
from tests.test_act import lane_brought_up_with_a, lanes_on


def test_a_change_the_gate_did_not_make_is_told_as_refused_and_the_lane_is_read_again_and_decided_again() -> None:
    proxy = lane_brought_up_with_a()
    edit = proxy.edit
    told: list[tuple[str, Said | None, str | None]] = []

    def write(did: str, sent: steps.Sent | steps.Command) -> Answered:
        return lambda said, error: told.append((did, said, error)) if isinstance(sent, steps.Sent) else None

    def not_the_route_read_once(
        web_address: str,
        generation: str,
        attempt: int,
        read: str,
        container: str | None,
        port: int = 80,
        *,
        events: bool = False,
        private: bool = False,
        bridge: tuple[str, ...] = (),
        public_host: str | Literal[False] | None = False,
    ) -> str:
        proxy.edit = edit
        return edit(
            web_address,
            generation,
            attempt,
            f"{read}, as it no longer is",
            container,
            port,
            events=events,
            private=private,
            bridge=bridge,
            public_host=public_host,
        )

    proxy.edit = not_the_route_read_once
    answer = lanes_on(proxy).begin_maintenance("site", "testing", Witness(write=write))
    switch = f"send {WEB_ADDRESS} to {BACK_SOON}"
    assert (answer.outcome, told[:2]) == (
        MaintenanceOutcome.IN_MAINTENANCE,
        [(switch, Said.REFUSED, "The gate left the route: it was not the one read."), (switch, Said.CHANGED, None)],
    )
