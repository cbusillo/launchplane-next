from datetime import datetime

from pydantic import BaseModel

from launchplane.act import Status
from launchplane.instance import (
    DataSet,
    HostNetwork,
    InstanceState,
    Reading,
    RunningBackgroundService,
    RunningInstance,
)
from launchplane.judge import Condition, Finding, Judgement, Kind, Shown, Standing, WebAddressJudged, Work
from launchplane.plan import left_for_a_move
from launchplane.record import Kept
from launchplane.record import Request as KeptRequest


class InstanceAnswer(RunningInstance, frozen=True):
    receives_visitors_for: str | None


class LaneAnswer(BaseModel):
    product: str
    lane: str
    condition: Condition
    work: Work | None
    a_move_is_at_work: bool
    in_maintenance: bool
    in_maintenance_since: datetime | None
    findings: list[Finding]
    problems: list[str]
    release_under_way: list[str]
    left_unfinished: list[str]
    unfit: list[str] = []
    parts: dict[str, Standing]
    # Containers whose own storage was just found. A stopped one gives no finding when its storage could not be read.
    storage_found: list[str] = []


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


def unfit_to_serve(judged: Judgement) -> list[str]:
    serving = judged.lane.active
    if serving is None:
        return []
    set_aside = {instance.container for instance in judged.lane.instances if instance.state is InstanceState.STOPPED}
    return [
        finding.sentence
        for finding in left_for_a_move(judged, serving)
        if finding.kind is not Kind.PAGE_NOT_CHECKED and finding.subject not in set_aside - {serving.container}
    ]


def lane_answer(judged: Judgement) -> LaneAnswer:
    return LaneAnswer(
        product=judged.lane.product,
        lane=judged.lane.lane,
        condition=judged.condition,
        work=judged.work,
        a_move_is_at_work=judged.work is not None,
        in_maintenance=judged.lane.in_maintenance,
        in_maintenance_since=judged.lane.maintenance_since,
        findings=list(judged.findings),
        problems=[
            finding.sentence
            for finding in judged.findings
            if finding.shown in (Shown.CONFLICTING, Shown.WRONG, Shown.UNREAD) and finding.kind is not Kind.PAGE_NOT_CHECKED
        ],
        release_under_way=judged.shown_as(Shown.UNDER_WAY),
        left_unfinished=judged.shown_as(Shown.LEFT_UNFINISHED),
        unfit=unfit_to_serve(judged),
        parts=dict(judged.parts),
        storage_found=[
            part.container
            for part in judged.lane.instances
            if (data := judged.lane.data_set(part.data_set)) and data.storage_ready and not data.storage_error
        ],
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


def running_answer(status: Status) -> RunningAnswer:
    return RunningAnswer(
        **dict(host_inventory(status.reading, status.web_addresses)),
        lanes=[lane_answer(judged) for judged in status.lanes],
        requests=status.requests,
        cancels=status.cancels,
    )
