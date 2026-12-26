from __future__ import annotations

from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from launchplane.act import NeedsOperator, RefreshWaiting
from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.copying import stopped_release_source
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import BACK_SOON, DataSet, InstanceState, LaneReading, RunningInstance, Verdict
from launchplane.judge import is_loaded_as_written
from launchplane.proxy import TraefikProxy
from launchplane.record import Stands
from launchplane.steps import Outcome, Stop
from launchplane.telling import PREVIOUS_RESTART_EXHAUSTED, PREVIOUS_RESTART_FAILED
from launchplane.updating import FAILED_TO_REOPEN

from .description import product_description
from .requests import MoveRequest, records

if TYPE_CHECKING:
    from .hosts import Host, HostRecord
    from .reports import Product
    from .store import RequestStore


def production_backup_host(product: Product) -> HostRecord:
    from .store import RequestStore

    registration = product.env["launchplane.lane.registration"].search(
        [("product_id", "=", product.id), ("name", "=", "production")], limit=1
    )
    shared = not registration and RequestStore.is_bot(product)
    return product["host_id"] if shared else registration["host_id"]


@dataclass(frozen=True)
class ProductionStorage:
    attached: Host

    @property
    def address(self) -> str:
        return self.attached.address

    @classmethod
    def for_product(cls, store: RequestStore, product: str) -> ProductionStorage | None:
        with store.transaction() as env:
            return cls.for_registration(store.registration(env, product))

    @classmethod
    def for_registration(cls, product: Product) -> ProductionStorage | None:
        from .hosts import host_connection

        assigned = production_backup_host(product)
        return cls(host_connection(assigned)) if assigned else None

    @contextmanager
    def open(self, target: ContainerHost, *, reading: bool = False) -> Generator[ContainerHost]:
        if self.address == target.address:
            yield target
            return
        with closing(self.attached.connect(target.secrets, reading=reading)) as host:
            yield host

    def proxy(self, host: ContainerHost) -> TraefikProxy:
        address = urlsplit(self.address).hostname
        if address is None:
            raise ContainerHostRefused("The production backup source has no host name.")
        return TraefikProxy(host, direct_origin=urlunsplit(("https", address, "", "", "")))


def current_production(lane: LaneReading) -> RunningInstance:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or not serving.build or serving.other_image:
        raise RefreshWaiting("Launchplane can't tell which version is live.", "Production operator")
    return serving


REOPEN_FAILURES = (
    FAILED_TO_REOPEN,
    "The earlier build could not serve the current data. The Director decides how to recover.",
)
RESTART_FAILURES = (
    PREVIOUS_RESTART_FAILED,
    PREVIOUS_RESTART_EXHAUSTED,
    "The previous version couldn't restart. Cancel rollback to try it once more.",
)


def database_recovery(row: MoveRequest) -> bool:
    return bool(
        row
        and row.lane == "production"
        and row.product != CONTROL_PRODUCT
        and (row["rollback_to_id"] or row["release_review_id"])
        and product_description(row["accepted_description"]).database is not None
    )


def failed_to_reopen(row: MoveRequest, *, reason: str | None = None) -> bool:
    return bool(row and (reason if reason is not None else row.error) in REOPEN_FAILURES and database_recovery(row))


# The gate's own answer outranks the mark that a switch was asked for. A hotfix asks the gate again before it takes over.
def never_switched(row: MoveRequest) -> bool:
    if row.release_verdict in (Verdict.NONE, Verdict.ABANDONED):
        return True
    return not row.release_switch_sent and row.release_verdict != Verdict.COMMITTED


def can_hand_over_closed_release(row: MoveRequest) -> bool:
    returned_to_original = bool(
        database_recovery(row)
        and row.release_original
        and (row.release_rollback_verified or never_switched(row))
        and (
            row.stands in (Stands.FAILED, Stands.CANCELLED)
            or (row.stands == Stands.WORKING and row.needs_operator and failed_to_reopen(row))
        )
    )
    return bool((returned_to_original or holds_current_data(row)) and row["attempt_ids"][-1:].ended_at)


def rollback_can_retry(row: MoveRequest) -> bool:
    if not row["rollback_to_id"] or row.lane != "production" or row.stands != Stands.WORKING or not row.needs_operator:
        return False
    if failed_to_reopen(row):
        return row.waiting_for == "Director" or bool(row.retry_at)
    return not row.cancel_asked_at and row.error in RESTART_FAILURES


def committed_release(row: MoveRequest) -> bool:
    return bool(
        row.lane == "production"
        and row.release_switch_sent
        and row.release_verdict == Verdict.COMMITTED
        and (row["release_review_id"] or row["rollback_to_id"] or row["settings_source_id"])
        and not row.release_rollback_verified
    )


def holds_current_data(row: MoveRequest) -> bool:
    waits_for_director = row.stands == Stands.WORKING and row.needs_operator and row.waiting_for == "Director"
    return bool(
        committed_release(row)
        and row.product != CONTROL_PRODUCT
        and (waits_for_director or row.stands == Stands.REPLACED)
        and product_description(row["accepted_description"]).database is not None
    )


def can_replace_with(closed: MoveRequest, build: str) -> bool:
    previous = closed["rollback_of_id"] or closed["release_review_id"]["baseline_id"]
    return (build != closed.build or never_switched(closed)) and (build != previous.build or holds_current_data(closed))


def release_can_retry(row: MoveRequest) -> bool:
    if not committed_release(row):
        return False
    if row.stands == Stands.FAILED:
        answer: dict[str, object] = row["answer"] or {}
        return answer.get("outcome") == Outcome.BACKGROUND_SERVICE_FAILED
    return row.stands == Stands.WORKING and row.needs_operator and row.waiting_for == "Director"


def closed_release(product: Product, lane: LaneReading) -> tuple[MoveRequest, RunningInstance]:

    generation = lane.route.installed_by.partition(" ")[0]
    row = records(product.env, MoveRequest).search(
        [("product_id", "=", product.id), ("lane", "=", "production"), ("generation", "=", generation)],
        limit=1,
    )
    if not can_hand_over_closed_release(row):
        raise NeedsOperator("Launchplane could not verify the failed release and its production data. Open its request.")
    current = holds_current_data(row)
    original = stopped_winner(lane, row) if current else stopped_release_source(lane, str(row.release_original))
    if isinstance(original, Stop):
        raise NeedsOperator(original.reason)
    if any(not data.overlay_offline for data in lane.data_sets):
        raise NeedsOperator("Production storage has an unfinished copy. Open the failed release request.")
    if current:
        return row, original
    baseline = records(product.env, MoveRequest).search(
        [("product_id", "=", product.id), ("lane", "=", "production"), ("generation", "=", original.generation)],
        limit=1,
    )
    expected = row["rollback_of_id"] or row["release_review_id"]["baseline_id"]
    if (
        not baseline
        or baseline != expected
        or baseline.build != original.build
        or not serves_data_of(baseline, lane.data_set(original.data_set))
    ):
        raise NeedsOperator("The earlier release could not be matched to today's production data.")
    return row, original


def took_writes_of(row: MoveRequest, pair: DataSet | None) -> bool:
    database = str(row.release_write_position or "").partition(" ")[0]
    return bool(database and pair and [each.container for each in pair.databases] == [database])


# The instance that took production writes waits stopped behind Back soon. Its database server may still run.
def stopped_winner(lane: LaneReading, row: MoveRequest) -> RunningInstance | Stop:
    route = lane.route
    winners = [part for part in lane.instances if part.generation == row.generation]
    pair = lane.data_set(winners[0].data_set) if len(winners) == 1 else None
    if (
        not is_loaded_as_written(route)
        or route.sends_visitors_to != BACK_SOON
        or pair is None
        or not took_writes_of(row, pair)
        or any(part.is_update or part.data_set != pair.data_set for part in lane.instances)
        or any(part.state != InstanceState.STOPPED for part in (*lane.instances, *lane.background_services))
    ):
        return Stop("Launchplane could not identify the stopped site and the database that took production writes.")
    return winners[0]


def serves_data_of(baseline: MoveRequest, pair: DataSet | None) -> bool:
    from .store import RequestStore

    if RequestStore.production_switch(baseline, Stands.REPLACED):
        return took_writes_of(baseline, pair)
    return pair is not None and RequestStore.checked_data(baseline) == pair.data_set


def clear_unpublished_copy(host: ContainerHost, lane: LaneReading, original: str, generation: str) -> None:
    serving = lane.active
    if not is_loaded_as_written(lane.route) or serving is None or serving.container != original or not serving.data_set:
        raise NeedsOperator("Confirm the original production instance is serving before clearing the unused release copy.")
    copies = [pair for pair in lane.data_sets if pair.generation == generation]
    if any(not pair.release_copy or pair.copy_of != serving.data_set or pair.data_set == serving.data_set for pair in copies):
        raise NeedsOperator("Could not identify the unused release copy on production.")
    for pair in copies:
        host.delete_data_set(pair, automatic=True)
