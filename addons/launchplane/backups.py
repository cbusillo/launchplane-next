from dataclasses import dataclass
from datetime import UTC, datetime

from odoo import fields, models

from launchplane.backup import Snapshot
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
    _replica = models.Constraint("unique(product_id, snapshot, guid)", "This replica is already recorded.")


def receipt(product: int, snapshot: Snapshot) -> dict[str, object]:
    return {
        "product_id": product,
        "snapshot": snapshot.name,
        "guid": snapshot.guid,
        "facts": snapshot.facts.model_dump(mode="json"),
        "captured_at": snapshot.created.replace(tzinfo=None),
        "received_at": datetime.now(UTC).replace(tzinfo=None),
    }
