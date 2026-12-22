import argparse
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from odoo import api, fields, models
from odoo.cli import Command
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.service.server import load_server_wide_modules
from odoo.tools import config
from psycopg2 import Error as DatabaseError


class SeatKeys(Protocol):
    def _generate(self, scope: str, name: str, expiration_date: datetime) -> str: ...
    def _remove(self) -> object: ...


def seat_parameters() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="odoo launchplane_seat", description="Manage one Launchplane Seat.")
    operations = parser.add_subparsers(dest="operation", required=True)
    create = operations.add_parser("create", help="Create a Seat with an initial key.")
    create.add_argument("login")
    create.add_argument("name")
    create.add_argument("--product", action="append", default=[])
    replace = operations.add_parser("rotate", help="Replace all keys for a Seat.")
    replace.add_argument("login")
    for operation in (create, replace):
        operation.add_argument("--key-file", type=Path, required=True)
    disable = operations.add_parser("disable", help="Deactivate a Seat and revoke its keys.")
    disable.add_argument("login")
    return parser


def write_key(path: Path, key: str) -> None:
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Use a private key directory owned by this process and readable only by its owner.")
        descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(key + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


def managed_seat(env: api.Environment, options: argparse.Namespace) -> models.BaseModel:
    if TYPE_CHECKING:
        from ..people import SEAT
    else:
        from odoo.addons.launchplane.people import SEAT

    users = env["res.users"].with_context({"active_test": False, "no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
    seat = users.search([("login", "=", options.login)], limit=1)
    group = env.ref(SEAT)
    if options.operation == "create":
        if seat:
            raise ValueError("That login is already in use.")
        names = set(options.product)
        products = env["launchplane.product"].search([("name", "in", sorted(names))])
        if set(products.mapped("name")) != names:
            raise ValueError("Choose registered products for the Seat.")
        return users.create(
            {
                "name": options.name,
                "login": options.login,
                "group_ids": [fields.Command.set(group.ids)],
                "launchplane_seat_product_ids": [fields.Command.set(products.ids)],
            }
        )
    if not seat:
        raise ValueError("No Seat has that login.")
    env.cr.execute("SELECT id FROM res_users WHERE id = %s FOR UPDATE", [seat.id])  # pyright: ignore[reportUnknownMemberType]
    seat.invalidate_recordset(["all_group_ids", "active"])
    groups = seat["all_group_ids"]
    if group not in groups:
        raise ValueError("Choose a Seat account.")
    if options.operation == "rotate" and (not seat["active"] or groups != group["all_implied_ids"]):
        raise ValueError("Replace keys for an active account with only the Seat role.")
    return seat


def manage_seat(env: api.Environment, options: argparse.Namespace) -> None:
    if TYPE_CHECKING:
        from ..people import SEAT_SCOPE
    else:
        from odoo.addons.launchplane.people import SEAT_SCOPE

    seat = managed_seat(env, options)
    keys = env["res.users.apikeys"].search([("user_id", "=", seat.id)])
    if options.operation == "disable":
        seat.write({"active": False})
    else:
        issuer = cast(SeatKeys, cast(object, keys.with_user(seat).sudo()))
        # noinspection PyProtectedMember
        key = issuer._generate(SEAT_SCOPE, "Launchplane Seat", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=90))  # pyright: ignore[reportPrivateUsage]
        write_key(options.key_file, key)
    # noinspection PyProtectedMember
    cast(SeatKeys, cast(object, keys))._remove()  # pyright: ignore[reportPrivateUsage]


class LaunchplaneSeat(Command):
    name = "launchplane_seat"

    @staticmethod
    def run(args: list[str]) -> None:
        parser = seat_parameters()
        options, remaining = parser.parse_known_args(args)
        config.parse_config(remaining, setup_logging=True)
        # noinspection PyUnnecessaryCast
        databases = cast(list[str], config["db_name"])
        if len(databases) != 1:
            parser.error("Choose one Launchplane database.")
        load_server_wide_modules()
        try:
            # noinspection PyUnnecessaryCast
            registry = cast(Registry, Registry(databases[0]))
            with registry.cursor() as cursor:
                manage_seat(api.Environment(cursor, SUPERUSER_ID, {}), options)
        except (OSError, ValueError) as error:
            raise SystemExit(str(error)) from None
        except DatabaseError:
            message = "Odoo could not confirm the Seat update."
            if options.operation != "disable":
                message += " Treat any new key file as unconfirmed. Check the account before using the file."
            raise SystemExit(message) from None
        print("Launchplane Seat updated.")  # noqa: T201
