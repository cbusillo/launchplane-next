from datetime import datetime

from pydantic import BaseModel

from launchplane.act import Status
from launchplane.instance import DataSet, HostNetwork, Reading, RunningBackgroundService, RunningInstance
from launchplane.judge import Condition, Finding, Judgement, Shown, Standing, WebAddressJudged, Work
from launchplane.page import NOTHING_ON_THE_HOST, Card, cards
from launchplane.record import Kept, Stands
from launchplane.record import Request as KeptRequest


class InstanceAnswer(RunningInstance, frozen=True):
    receives_visitors_for: str | None


class LaneAnswer(BaseModel):
    product: str
    lane: str
    condition: Condition
    work: Work | None
    a_move_is_at_work: bool | None
    in_maintenance: bool
    in_maintenance_since: datetime | None
    findings: list[Finding]
    problems: list[str]
    release_under_way: list[str]
    left_unfinished: list[str]
    parts: dict[str, Standing]


class HostInventory(BaseModel):
    read_at: datetime
    instances: list[InstanceAnswer]
    background_services: list[RunningBackgroundService]
    data_sets: list[DataSet]
    networks: list[HostNetwork]
    web_addresses: list[WebAddressJudged]


class RunningAnswer(HostInventory):
    lanes: list[LaneAnswer]
    requests: list[Kept]
    cancels: list[KeptRequest]
    record_error: str | None
    cards: list[Card]


class HostUnreadable(BaseModel):
    read_at: datetime
    error: str


def lane_answer(judged: Judgement) -> LaneAnswer:
    return LaneAnswer(
        product=judged.lane.product,
        lane=judged.lane.lane,
        condition=judged.condition,
        work=judged.work,
        a_move_is_at_work=None if judged.work_unread else judged.work is not None,
        in_maintenance=judged.lane.in_maintenance,
        in_maintenance_since=judged.lane.maintenance_since,
        findings=list(judged.findings),
        problems=judged.shown_as(Shown.CONFLICTING, Shown.WRONG, Shown.UNREAD),
        release_under_way=judged.shown_as(Shown.UNDER_WAY),
        left_unfinished=judged.shown_as(Shown.LEFT_UNFINISHED),
        parts=dict(judged.parts),
    )


def host_inventory(reading: Reading, web_addresses: list[WebAddressJudged]) -> HostInventory:
    on_host = reading.parts
    receives = {entry.sends_to_container: entry.web_address for entry in web_addresses}
    return HostInventory(
        read_at=reading.read_at,
        instances=[
            InstanceAnswer(**instance.model_dump(), receives_visitors_for=receives.get(instance.container))
            for instance in on_host.instances
        ],
        background_services=on_host.background_services,
        data_sets=on_host.data_sets,
        networks=on_host.networks,
        web_addresses=web_addresses,
    )


def running_answer(status: Status, *, product_scoped: bool = False) -> RunningAnswer:
    # A request that only ended is on its lane's card for a while, and not in `cancels`.
    cancels = (each for each in status.cancels if each.cancel_asked_at is not None or each.stands is Stands.REPLACED)
    return RunningAnswer(
        **dict(host_inventory(status.reading, status.web_addresses)),
        lanes=[lane_answer(judged) for judged in status.lanes],
        requests=status.requests,
        cancels=list[KeptRequest](cancels),
        record_error=status.record_error,
        cards=cards(status, "No lanes or requests are visible for your products." if product_scoped else NOTHING_ON_THE_HOST),
    )
