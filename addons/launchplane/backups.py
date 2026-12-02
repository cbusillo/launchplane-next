from dataclasses import dataclass
from datetime import UTC, datetime

from odoo import fields, models

from launchplane.backup import BackupFacts, Snapshot
from launchplane.product import Product


@dataclass(frozen=True)
class InvitationBackup:
    registration: int
    product: str
    build: str
    data_set: str
    snapshot: Snapshot
    invited_at: datetime


@dataclass(frozen=True)
class AcceptedRelease:
    invitation: InvitationBackup
    description: Product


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


def receipt(product: int, snapshot: Snapshot) -> dict[str, object]:
    return {
        "product_id": product,
        "snapshot": snapshot.name,
        "guid": snapshot.guid,
        "facts": snapshot.facts.model_dump(mode="json"),
        "captured_at": snapshot.created.replace(tzinfo=None),
        "received_at": datetime.now(UTC).replace(tzinfo=None),
    }
