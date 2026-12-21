import logging
from contextlib import closing
from datetime import UTC
from threading import Event
from typing import NamedTuple

from docker.errors import DockerException
from odoo import api
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.docker_answers import ContainerHostError
from launchplane.guest_backup import GuestBackupError, ReleaseWindow
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.record import ENDED, Refused, Stands

from .boundary import process_secrets
from .hosts import Host, host_connection
from .requests import MoveRequest, records
from .store import RequestStore

_logger = logging.getLogger(__name__)


def older_releases(current: MoveRequest, history: MoveRequest) -> dict[str, ReleaseWindow]:
    RequestStore.checked_data(current)
    baseline: MoveRequest = current["release_review_id"]["baseline_id"]
    for row in history:
        accepted = row["rollback_to_id"] or row
        if RequestStore.production_switch(row, Stands.DONE) and accepted["release_review_id"].decision == "accept":
            RequestStore.checked_data(row)
            history -= accepted
            if baseline and baseline.ids[0] < row.ids[0]:
                history -= RequestStore.checked_acceptance(baseline)
            break
    return {
        str(row.generation): ReleaseWindow(
            str(row.build),
            int(row["create_date"].replace(tzinfo=UTC).timestamp()),
            int(row.ended_at.replace(tzinfo=UTC).timestamp()),
        )
        for row in history
        if row.ended_at and row.build == row.accepted_build
    }


class Cleanup(NamedTuple):
    target: Host
    product: str
    registration: int
    current: str
    older: dict[str, ReleaseWindow]
    capture: str | None


def pending_snapshots(registry: Registry, finished: dict[int, str]) -> list[Cleanup]:
    pending: list[Cleanup] = []
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        releases = records(env, MoveRequest).search(
            [
                ("lane", "=", "production"),
                ("work", "=", Work.MOVE),
                "|",
                ("release_review_id", "!=", False),
                ("rollback_to_id", "!=", False),
            ],
            order="id desc",
        )
        for product, history in releases.grouped("product_id").items():
            current = history[0]
            generation = str(current.generation)
            host = current["lane_id"]["host_id"]
            if (
                not host
                or finished.get(product.id) == generation
                or current.stands != Stands.DONE
                or current.release_verdict != Verdict.COMMITTED
                or current["release_review_id"].decision != "accept"
                or any(row.stands not in ENDED for row in history)
            ):
                continue
            try:
                older = older_releases(current, history[1:])
                if older:
                    target = host_connection(host)
                    if target.guest is not None:
                        capture = str(current.release_backup_capture) if current.release_backup_capture else None
                        pending.append(Cleanup(target, str(product.name), product.ids[0], generation, older, capture))
                else:
                    finished[product.ids[0]] = generation
            except ContainerHostError, Refused, ValueError:
                _logger.warning("Could not identify release snapshots for %s. The worker will retry.", product.name)
    return pending


def prune_snapshots(registry: Registry, stopped: Event, finished: dict[int, str]) -> None:
    for target, product, registration, current, older, capture in pending_snapshots(registry, finished):
        if stopped.is_set():
            return
        try:
            host = target.connect(process_secrets)
            with closing(host.client):
                guest = host.open_guest_backup()
                if guest is None:
                    continue
                with closing(guest.session):
                    if guest.prune_snapshots(product, registration, current, older, capture=capture):
                        finished[registration] = current
        except ContainerHostError, DockerException, GuestBackupError, OSError, ValueError:
            _logger.warning("Could not remove old release snapshots for %s. The worker will retry.", product)
