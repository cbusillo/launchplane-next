import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urlsplit

from docker.errors import DockerException
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.tools import config
from psycopg2 import OperationalError
from pydantic import TypeAdapter

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBinding
from launchplane.host_secrets import HostSecrets
from launchplane.instance import PREVIEW, TEST_COPY_ONLY, is_test_copy
from launchplane.sealed import CannotOpen

from .people import visible_products
from .reports import product_named

GUEST_CREDENTIALS = Path("/run/launchplane/guest-access")
HOST_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Host:
    id: int | None
    name: str
    address: str
    credentials: Path
    storage_root: str = ""
    guest: GuestBinding | None = None

    @classmethod
    def prepared(cls, name: str, number: int | None = None) -> Self:
        if not HOST_NAME.fullmatch(name):
            raise ValueError("Enter the name of the prepared host.")
        root = Path(os.environ["LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS"]) / "hosts" / name
        address = (root / "address").read_text().strip()
        endpoint = urlsplit(address)
        if endpoint.scheme != "tcp" or not endpoint.hostname or not endpoint.port or endpoint.username or endpoint.path:
            raise ValueError("The prepared host needs a private Docker address.")
        storage = root / "storage"
        guest = root / "guest.json"
        return cls(
            number,
            name,
            address,
            root / "current",
            storage.read_text().strip() if storage.is_file() else "",
            GuestBinding.model_validate_json(guest.read_text()) if guest.is_file() else None,
        )

    @property
    def guest_token_file(self) -> Path:
        return GUEST_CREDENTIALS / self.name / "proxmox.token"

    @property
    def credential_files(self) -> tuple[Path, ...]:
        files = (self.credentials, self.credentials / "ca.pem", self.credentials.parent / "guest.json")
        if self.guest is None:
            return files
        return (*files, self.credentials.parent / "proxmox-ca.pem", self.guest_token_file)

    def guest_backup(self, host: ContainerHost) -> GuestBackup | None:
        binding = self.guest
        if binding is None:
            return None
        docker = TypeAdapter(dict[str, object]).validate_python(host.system_information())
        if docker.get("Name") != binding.hostname:
            raise ContainerHostError("Docker reports a different hostname from the prepared LXC binding.")
        token = self.guest_token_file
        try:
            if token.resolve() != token:
                raise ContainerHostError(f"The Proxmox token for {self.name} must be a file in the executor guest credentials.")
            backup = GuestBackup.connect(
                binding.origin, binding.node, binding.storage, binding.vmid, token, self.credentials.parent / "proxmox-ca.pem"
            )
        except (OSError, UnicodeError) as error:
            raise ContainerHostError(f"The executor could not read the Proxmox token for {self.name}.") from error
        try:
            backup.check_guest(binding.hostname)
        except GuestBackupError:
            backup.session.close()
            raise
        return backup

    @property
    def is_default(self) -> bool:
        return self.name == os.getenv("LAUNCHPLANE_DEFAULT_HOST")

    def connect(self, secrets: HostSecrets, *, reading: bool = False) -> ContainerHost:
        try:
            role = "executor" if os.getenv("LAUNCHPLANE_EXECUTOR_CREDENTIALS") else "web"
            if role == "executor" and reading:
                role = "inventory"
            host = ContainerHost.connect(self.address, self.credentials, secrets=secrets, storage_root=self.storage_root, role=role)
            if role == "executor":
                host.saved_keys = saved_keys
            if role == "executor" and self.guest is not None:
                host.connect_guest_backup = lambda: self.guest_backup(host)
            return host
        except (DockerException, GuestBackupError, OSError) as error:
            raise ContainerHostError(f"Opening Docker on {self.name} failed. Check its mounted credential.") from error


def saved_keys(product: str, name: str) -> dict[str, bytes] | None:
    from .keys import open_set

    # noinspection PyUnnecessaryCast
    [database] = cast(list[str], config["db_name"])
    try:
        return open_set(database, product, name)
    except CannotOpen as error:
        raise ContainerHostRefused(f"The keys of {product} could not be opened. {error}") from error


class HostRecord(models.Model):
    _name = "launchplane.host"
    _description = "Launchplane Host"
    _order = "name"

    name = fields.Char(required=True, readonly=False)
    address = fields.Char(required=True, readonly=True, groups="base.group_system")
    attached_by_id = fields.Many2one("res.users", readonly=True, ondelete="restrict", groups="base.group_system")
    product_names = fields.Char(compute="_compute_card", depends_context=("uid",))
    condition = fields.Char(compute="_compute_card", depends_context=("uid",))
    checked = fields.Char(compute="_compute_card", depends_context=("uid",))
    expiry = fields.Char(compute="_compute_card", depends_context=("uid",))
    issuer_expiry = fields.Char(string="Issuer expires", compute="_compute_card", depends_context=("uid",))
    problem = fields.Text(compute="_compute_card", depends_context=("uid",))
    proxy = fields.Char(compute="_compute_card", depends_context=("uid",))
    _unique_name = models.Constraint("unique(name)", "A host can be attached only once.")
    _unique_address = models.Constraint("unique(address)", "A Docker endpoint can be attached only once.")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if not self.env.is_admin():
            # noinspection PyProtectedMember
            raise AccessError(self.env._("An administrator is required to attach a host."))  # pyright: ignore[reportUnknownMemberType]
        if len(vals_list) == 1 and (existing := self.search([("name", "=", vals_list[0].get("name"))], limit=1)):
            return existing
        prepared: list[dict[str, Any]] = []
        for values in vals_list:
            try:
                host = Host.prepared(values.get("name") or "")
                if not host.credentials.is_symlink():
                    raise ValueError("The host does not have a prepared credential.")
            except (OSError, KeyError, TypeError, ValueError) as error:
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Prepare the host before attaching it.")) from error  # pyright: ignore[reportUnknownMemberType]
            prepared.append({"name": host.name, "address": host.address, "attached_by_id": self.env.uid})
        # noinspection PyTypeChecker
        return super().create(prepared)

    @api.model
    def _access_domain(self, operation: str) -> fields.Domain:
        domain = super()._access_domain(operation)
        if operation != "read" or domain.is_false():
            return domain
        products = visible_products(self.env)
        if products is None:
            return domain
        return domain & fields.Domain("id", "in", hosts_of_products(self.env, products).ids)

    def _compute_card(self) -> None:
        from .inventory import describe_host

        for row in self:
            card = describe_host(self.env, row)
            row.product_names = card.products
            row.condition = card.condition
            row.checked = card.checked
            row.expiry = card.expiry
            row.issuer_expiry = card.issuer_expiry
            row.problem = card.problem
            row.proxy = card.proxy


def host_connection(host: HostRecord) -> Host:
    host.ensure_one()
    if is_test_copy():
        raise ContainerHostError(TEST_COPY_ONLY)
    row = host.sudo()
    failure = f"The private configuration for {row.name} no longer matches the attached host."
    try:
        prepared = Host.prepared(str(row.name), row.ids[0])
    except (OSError, KeyError, ValueError) as error:
        raise ContainerHostError(failure) from error
    if prepared.address != row.address:
        raise ContainerHostError(failure)
    return prepared


def hosts_of_products(env: api.Environment, products: set[int]) -> HostRecord:
    registrations = env["launchplane.lane.registration"].sudo().search([("product_id", "in", sorted(products))])
    # noinspection PyUnnecessaryCast
    assigned = cast(HostRecord, registrations["host_id"])
    if any(not registration["host_id"] for registration in registrations):
        assigned |= default_host_record(env)
    return assigned


def default_host_record(env: api.Environment) -> HostRecord:
    model = cast(HostRecord, env["launchplane.host"].sudo())
    if name := os.getenv("LAUNCHPLANE_DEFAULT_HOST"):
        return model.search(fields.Domain("name", "=", name), limit=1)
    return model.browse()


def default_host(env: api.Environment) -> Host | None:
    row = default_host_record(env)
    return host_connection(row) if row else None


def attached_hosts(env: api.Environment, products: set[int] | None = None) -> list[HostRecord]:
    if products is None:
        return list(cast(HostRecord, env["launchplane.host"].sudo()).search([]))
    return list(hosts_of_products(env, products))


def discover_hosts(registry: Registry, started: set[int | None], warned: set[int]) -> list[Host]:
    try:
        with registry.cursor() as cursor:
            return waiting_hosts(api.Environment(cursor, SUPERUSER_ID, {}), started, warned)
    except OperationalError:
        return []


def waiting_hosts(env: api.Environment, started: set[int | None], warned: set[int]) -> list[Host]:
    pending: list[Host] = []
    for row in attached_hosts(env):
        number = row.ids[0]
        if number in started:
            continue
        try:
            pending.append(host_connection(row))
        except ContainerHostError as error:
            if number not in warned:
                log.warning("%s", error)
                warned.add(number)
    return pending


def assigned_host(product: models.BaseModel, lane: str) -> HostRecord:
    product = product.sudo()
    registrations = product.env["launchplane.lane.registration"].search([("product_id", "=", product.id)])
    own = registrations.filtered(lambda row: row["name"] == lane)
    if not PREVIEW.fullmatch(lane):
        return own["host_id"] if own else product["host_id"]
    default = default_host_record(product.env)
    placed = own + registrations.filtered(lambda row: row["name"] == "testing")
    return next((row["host_id"] or default for row in placed if row["host_id"] or default), product["host_id"])


def lane_host(env: api.Environment, product: str, lane: str) -> Host | None:
    registered = product_named(env(su=True), product)
    host = assigned_host(registered, lane)
    return host_connection(host) if host else default_host(env)
