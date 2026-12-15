from datetime import datetime

from pydantic import BaseModel

from launchplane.act import Status
from launchplane.instance import (
    BOT_STATE,
    DataSet,
    HostNetwork,
    Reading,
    RunningBackgroundService,
    RunningInstance,
    rehearsal_volume,
)
from launchplane.judge import Condition, Finding, Judgement, Kind, Shown, Standing, WebAddressJudged, Work, paused_by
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


def running_answer(status: Status) -> RunningAnswer:
    return RunningAnswer(
        **dict(host_inventory(status.reading, status.web_addresses)),
        lanes=[lane_answer(judged) for judged in status.lanes],
        requests=status.requests,
        cancels=status.cancels,
    )


def mark_paused_bots(answer: RunningAnswer, owners: dict[tuple[str, str], int | None]) -> None:
    bots = [
        part
        for part in answer.instances
        if part.receives_visitors_for
        and any(mount.path == BOT_STATE and mount.source == rehearsal_volume(part.product) for mount in part.mounts)
    ]
    routed = {(bot.product, bot.lane): bot for bot in bots}
    for row in answer.lanes:
        key = (row.product, row.lane)
        inactive = routed.get(key)
        owner = owners.get(key)
        if not inactive or not owner or row.work:
            continue
        writer = paused_by(inactive, answer.instances, row.findings)
        if writer and writer.lane and writer in bots and owners.get((row.product, writer.lane)) == owner:
            row.condition = Condition.PAUSED
