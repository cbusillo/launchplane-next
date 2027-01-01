import argparse
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from odoo import api, fields, models
from odoo.cli import Command
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.service.server import load_server_wide_modules
from odoo.tools import config
from psycopg2 import Error as DatabaseError

from launchplane.instance import TEST_KEY

COPIES_LATER = (
    "Testing takes this test key after its next refresh. Ask for one now with POST /lanes/launchplane/testing/refresh. "
    "A preview that is already open takes it once it is deleted with its data and opens again.\n"
)


class SeatKeys(Protocol):
    def _generate(self, scope: str, name: str, expiration_date: None) -> str: ...
    def _remove(self) -> object: ...


def seat_parameters() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="odoo launchplane_seat", description="Manage one Launchplane Seat.")
    operations = parser.add_subparsers(dest="operation", required=True)
    create = operations.add_parser("create", help="Create a Seat with its own key and a test key.")
    create.add_argument("login")
    create.add_argument("name")
    holds = create.add_mutually_exclusive_group()
    holds.add_argument("--product", action="append", default=[])
    own = "One account for all sessions the Director starts himself. Its key can hold their conversations and nothing else."
    holds.add_argument("--own-sessions", action="store_true", help=own)
    replace = operations.add_parser("rotate", help="Replace a Seat's own key. Its test key keeps working.")
    replace.add_argument("login")
    test = operations.add_parser("test-key", help="Make or replace a Seat's test key, which only Testing and previews take.")
    test.add_argument("login")
    for operation in (create, replace, test):
        operation.add_argument("--key-file", type=Path, required=True, help="The test key goes beside it, ending in .test.")
    chat = operations.add_parser("chat", help="Let a Seat's session talk with the Director in Launchplane.")
    chat.add_argument("login")
    chat.add_argument("--off", action="store_true", help="Close the conversation to the session. What was said stays.")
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


# A file left behind after a failure would hold a key that never worked.
def write_keys(keys: list[tuple[Path, str]]) -> None:
    written: list[Path] = []
    try:
        for path, key in keys:
            write_key(path, key)
            written.append(path)
    except OSError, ValueError:
        for path in written:
            path.unlink()
        raise


def managed_seat(env: api.Environment, options: argparse.Namespace) -> models.BaseModel:
    if TYPE_CHECKING:
        from ..people import OWN_SESSIONS, SEAT
    else:
        from odoo.addons.launchplane.people import OWN_SESSIONS, SEAT

    users = env["res.users"].with_context({"active_test": False, "no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
    seat = users.search([("login", "=", options.login)], limit=1)
    group = env.ref(OWN_SESSIONS if options.operation == "create" and options.own_sessions else SEAT)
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
    if options.operation != "chat" and env.ref(OWN_SESSIONS) in groups:
        group = env.ref(OWN_SESSIONS)
    if group not in groups:
        raise ValueError("Choose a Seat account.")
    if options.operation != "disable" and (not seat["active"] or groups != group["all_implied_ids"]):
        raise ValueError("Replace keys for an active account with only the Seat role.")
    return seat


def manage_seat(env: api.Environment, options: argparse.Namespace) -> None:
    if TYPE_CHECKING:
        from ..people import SEAT_SCOPE
    else:
        from odoo.addons.launchplane.people import SEAT_SCOPE

    seat = managed_seat(env, options)
    if options.operation == "chat":
        lines = env["launchplane.session.line"]
        # noinspection PyProtectedMember
        lines._of_seat(seat.id).unlink() if options.off else lines._open_for(seat)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        return
    keys = env["res.users.apikeys"].search([("user_id", "=", seat.id)])
    if options.operation == "disable":
        seat.write({"active": False})
        # noinspection PyProtectedMember
        cast(SeatKeys, cast(object, keys))._remove()  # pyright: ignore[reportPrivateUsage]
        return
    live = (SEAT_SCOPE, "Launchplane Seat", options.key_file)
    test = (TEST_KEY, "Launchplane Seat on a copy", options.key_file.with_name(f"{options.key_file.name}.test"))
    made = {"create": (live, test), "rotate": (live,), "test-key": (test,)}[options.operation]
    issuer = cast(SeatKeys, cast(object, keys.with_user(seat).sudo()))
    # noinspection PyProtectedMember
    new = [(path, issuer._generate(scope, name, None)) for scope, name, path in made]  # pyright: ignore[reportPrivateUsage]
    write_keys(new)
    if test in made:
        sys.stdout.write(COPIES_LATER)
    kinds = {scope == TEST_KEY for scope, _, _ in made}
    replaced = keys.filtered(lambda key: (key["scope"] == TEST_KEY) in kinds)
    # noinspection PyProtectedMember
    cast(SeatKeys, cast(object, replaced))._remove()  # pyright: ignore[reportPrivateUsage]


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
