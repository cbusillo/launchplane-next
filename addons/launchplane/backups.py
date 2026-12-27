from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from odoo import api, fields, models
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from launchplane.adoption import Adoption
from launchplane.backup import BackupFacts, Snapshot
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import OldSite, Unread
from launchplane.product import Product
from launchplane.public_check import lane_public_host
from launchplane.secret_boundary import JsonValue

if TYPE_CHECKING:
    from .inventory import Snapshot as InventorySnapshot


@dataclass(frozen=True)
class InvitationBackup:
    registration: int
    product: str
    build: str
    data_set: str
    snapshot: Snapshot | None
    invited_at: datetime


@dataclass(frozen=True)
class WebsiteInvitation:
    registration: int
    product: str
    build: str
    invited_at: datetime


@dataclass(frozen=True)
class FirstProductionInvitation:
    registration: int
    product: str
    build: str
    invited_at: datetime


# The first release of a plain website whose old container already serves its address.
@dataclass(frozen=True)
class TakeoverInvitation(WebsiteInvitation):
    old_site: OldSite


@dataclass(frozen=True)
class AdoptionInvitation:
    registration: int
    product: str
    build: str
    invited_at: datetime
    adoption: Adoption


@dataclass(frozen=True)
class RollbackProof:
    registration: int
    product: str
    build: str
    invited_at: datetime


type ReleaseInvitation = InvitationBackup | WebsiteInvitation | FirstProductionInvitation | AdoptionInvitation | RollbackProof


class ReleaseAddresses(BaseModel, frozen=True):
    url: str | None
    previous_host: str | None
    alias: str | None = Field(default=None, exclude_if=lambda value: value is None)
    previous_alias: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def host(self) -> str | None:
        return lane_public_host(self.url)

    @property
    def changed(self) -> bool:
        return (self.host, self.alias) != (self.previous_host, self.previous_alias)


@dataclass(frozen=True)
class AcceptedRelease:
    invitation: ReleaseInvitation
    description: Product
    baseline: str
    retry: bool
    review_id: int = 0
    baseline_generation: str | None = None
    first_live_release: bool = False
    prelaunch: bool = False
    settings_change: bool = False
    public_address: str | None = None
    temporary_hotfix: bool = False
    addresses: ReleaseAddresses | None = None
    switch_recorded: bool = False
    owns_closed_site: bool = False

    @property
    def rollback(self) -> bool:
        return isinstance(self.invitation, RollbackProof)

    @property
    def old_site(self) -> OldSite | None:
        return self.invitation.old_site if isinstance(self.invitation, TakeoverInvitation) else None

    @property
    def first_production(self) -> bool:
        return not self.baseline and isinstance(self.invitation, FirstProductionInvitation | TakeoverInvitation)


@dataclass(frozen=True)
class VerifiedBackup:
    snapshot: Snapshot
    receipt_id: int
    received_at: datetime | None
    testing: tuple[str, str] | None


class Backup(models.Model):
    _name = "launchplane.backup"
    _description = "Product backup"
    _order = "captured_at desc, id desc"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="restrict", index=True)
    snapshot = fields.Char(required=True)
    guid = fields.Char(required=True)
    facts = fields.Json(required=True)
    captured_at = fields.Datetime(required=True)
    received_at = fields.Datetime(required=True)
    checked_at = fields.Datetime()
    testing_build = fields.Char()
    testing_data_set = fields.Char()
    replica_problem = fields.Char()
    restore_failed = fields.Boolean()
    _replica = models.Constraint("unique(product_id, snapshot, guid)", "This replica is already recorded.")


def verified_backups(rows: Backup, found: list[Snapshot]) -> list[VerifiedBackup]:
    live = {(copy.name, copy.guid): copy for copy in found if copy.received}
    verified: list[VerifiedBackup] = []
    for row in rows:
        copy = live.get((str(row.snapshot), str(row.guid)))
        if (
            copy
            and not row.replica_problem
            and copy.facts.registration == row["product_id"].id
            and copy.created.replace(tzinfo=None) == row.captured_at
            and BackupFacts.model_validate(row["facts"]) == copy.facts
        ):
            testing = (str(row.testing_build), str(row.testing_data_set)) if row.testing_build and row.testing_data_set else None
            received = row.received_at
            verified.append(VerifiedBackup(copy, row["id"], received if isinstance(received, datetime) else None, testing))
    return verified


def tested_backup(verified: list[VerifiedBackup], build: str, data_set: str, at: datetime) -> Snapshot | None:
    return next(
        (backup.snapshot for backup in verified if backup.testing == (build, data_set) and not backup.snapshot.needs_refresh_at(at)),
        None,
    )


def passed_backup(rows: Backup, product: int, build: str, data_set: object) -> Snapshot | None:
    row = rows.search(
        [
            ("product_id", "=", product),
            ("testing_build", "=", build),
            ("testing_data_set", "=", data_set),
            ("replica_problem", "=", False),
        ],
        limit=1,
    )
    captured = row.captured_at
    if not isinstance(captured, datetime):
        return None
    return Snapshot(str(row.snapshot), str(row.guid), captured.replace(tzinfo=UTC), BackupFacts.model_validate(row["facts"]))


def receipt(product: int, snapshot: Snapshot) -> dict[str, object]:
    return {
        "product_id": product,
        "snapshot": snapshot.name,
        "guid": snapshot.guid,
        "facts": snapshot.facts.model_dump(mode="json"),
        "captured_at": snapshot.created.replace(tzinfo=None),
        "received_at": datetime.now(UTC).replace(tzinfo=None),
    }


class BackupReading(BaseModel):
    receipt_id: int
    captured_at: datetime
    received_at: datetime | None


class BackupHealth(BaseModel):
    verified: list[BackupReading]
    testing_replica_missing: bool


BACKUP_HEALTH = TypeAdapter(dict[int, BackupHealth | None])


def live_backups(backups: Backup, observed: InventorySnapshot) -> dict[int, BackupHealth | None]:
    from .hosts import lane_host
    from .operations import OperationsUnavailable, call_operation, is_reader

    result: dict[int, BackupHealth | None] = {}
    by_host: dict[int, dict[str, JsonValue]] = {}
    for product in backups.grouped("product_id"):
        result[product.id] = None
        try:
            target = lane_host(backups.env, product.name, "testing")
        except ContainerHostError:
            continue
        observation = observed.testing.get(target.id) if target is not None and target.id is not None else None
        if observation is None or not observation.proxy_runs or target is None or target.id is None:
            continue
        data_set = observation.data_sets.get(product.name)
        if isinstance(data_set, Unread) or (data_set is not None and observation.owners.get(product.name) != product.id):
            continue
        by_host.setdefault(target.id, {})[str(product.id)] = data_set
    for host, data_sets in by_host.items():
        try:
            if is_reader():
                body = backup_health_for_actor(backups.env, host, data_sets)
            else:
                reply = call_operation(backups.env, "backup_health", {"host": host, "data_sets": data_sets}, seconds=20)
                if reply.status != 200:
                    continue
                body = reply.body
            result.update(BACKUP_HEALTH.validate_python(body))
        except ContainerHostError, OperationsUnavailable, ValidationError:
            continue
    return result


def backup_health_for_actor(env: api.Environment, host_id: JsonValue, requested: JsonValue) -> JsonValue:
    from .boundary import process_secrets
    from .hosts import lane_host
    from .requests import records

    if not isinstance(requested, dict):
        raise ValueError("The backup check needs product registrations.")
    by_product = TypeAdapter(dict[int, str | None]).validate_python(requested)
    receipts = records(env, Backup).search([("product_id", "in", list(by_product))])
    result: dict[str, JsonValue] = {}
    storage = None
    with ExitStack() as connections:
        for product, rows in receipts.grouped("product_id").items():
            target = lane_host(env, product.name, "testing")
            if target is None or target.id != host_id:
                continue
            if storage is None:
                host = target.connect(process_secrets, reading=True)
                connections.callback(host.client.close)
                storage = host.lane_storage()
            data_set = by_product[product.id]
            try:
                origin = storage.restored_snapshot(data_set) if data_set is not None else None
                verified = verified_backups(rows, [origin] if origin is not None else [])
                result[str(product.id)] = BackupHealth(
                    verified=[
                        BackupReading(
                            receipt_id=backup.receipt_id, captured_at=backup.snapshot.created, received_at=backup.received_at
                        )
                        for backup in verified
                    ],
                    testing_replica_missing=data_set is not None and not verified,
                ).model_dump(mode="json")
            except ContainerHostError, KeyError, OSError, ValidationError:
                result[str(product.id)] = None
    return result
