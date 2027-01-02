"""Takes the keys over from the files that held them, once. It goes with the files."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, cast

from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import Error as DatabaseError
from pydantic import BaseModel, TypeAdapter

from launchplane.container_host import odoo_bundle_root, private_files
from launchplane.instance import BOT_SETTINGS_NAME
from launchplane.product import ProductError
from launchplane.sealed import CannotOpen, lock, public_half

from .description import product_description
from .keys import OWN_KEYS, Key, KeySet, KeyValue, ProductKeys, may_open, open_values, ready_root_key, sets_of
from .moves import SLUG
from .reports import Product
from .requests import records

_logger = logging.getLogger(__name__)
EDITS: Final = ".edits.json"
WAITING: Final = ".waiting.json"


class Edit(BaseModel):
    saved: datetime
    actor: int
    end_date: date | None = None
    origin: str = ""


class Waiting(BaseModel):
    version: str
    baseline: int


def edits_of(folder: Path) -> dict[str, Edit]:
    path = folder / EDITS
    return TypeAdapter(dict[str, Edit]).validate_json(path.read_bytes()) if path.is_file() else {}


def folder_of(root: Path, version: str) -> Path:
    folder = root / version
    if not re.fullmatch(BOT_SETTINGS_NAME, version) or folder.resolve() != folder.absolute():
        reason = "A saved version of keys has an unexpected name or place."
        raise CannotOpen(reason)
    return folder


# An edit copied into a later version names the version it was made in, which keeps the details.
def edit_of(root: Path, version: str, name: str) -> Edit | None:
    edit = edits_of(root / version).get(name)
    return edits_of(folder_of(root, edit.origin)).get(name) if edit and edit.origin else edit


def files_in(folder: Path, names: Iterable[str]) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for name in sorted(names):
        path = folder / name
        if path.resolve() != path.absolute() or not path.is_file() or not (data := path.read_bytes().rstrip(b"\r\n")):
            reason = f"The key {name} is missing from its files."
            raise CannotOpen(reason)
        found[name] = data
    return found


class TakeOver:
    def __init__(self, env: api.Environment) -> None:
        self.env = env
        self.public = public_half(ready_root_key(env))

    def key(self, product: Product | None, field_name: str, **details: str) -> Key:
        keys = records(self.env, Key)
        number = product.id if product else False
        found = keys.search([("product_id", "=", number), ("field_name", "=", field_name)], limit=1)
        return found or keys.create({"name": field_name, "product_id": number, "field_name": field_name, **details})

    def value(self, key: Key, data: bytes, edit: Edit | None) -> KeyValue:
        saved = edit.saved.astimezone(UTC).replace(tzinfo=None) if edit else datetime.now(UTC).replace(tzinfo=None)
        for known in key["value_ids"]:
            if (edit is None or known["saved"] == saved) and open_values(known) == {str(key.field_name): data}:
                return known
        actor = self.env["res.users"].browse(edit.actor).exists() if edit else self.env["res.users"]
        sealed = {"key_id": key.id, "sealed": lock(data, self.public), "saved": saved, "saved_by_id": actor.id}
        return records(self.env, KeyValue).create(sealed)

    def version(self, product: Product, name: str, files: dict[str, bytes], root: Path | None, **more: object) -> None:
        values = records(self.env, KeyValue)
        for field_name, data in files.items():
            key, edit = self.key(product, field_name), edit_of(root, name, field_name) if root else None
            values |= self.value(key, data, edit)
            if edit:
                key["end_date"] = edit.end_date
        made = records(self.env, KeySet).create(
            {"product_id": product.id, "name": name, "value_ids": [fields.Command.set(values.ids)], **more}
        )
        if open_values(made["value_ids"]) != files:
            reason = f"The saved keys of {product.name} don't match their files."
            raise CannotOpen(reason)

    # Each set once. Oldest first, so the newest dates stand on the key.
    def product(self, product: Product) -> None:
        sets, root = sets_of(product), odoo_bundle_root() / str(product.name)
        for release in reversed(sets.releases()):
            name, description = str(sets.set_name(release)), product_description(release["accepted_description"] or {})
            if sets.named(name):
                continue
            # Saving the first change put the files it replaced into a folder of this name.
            if description.odoo_bundle or (root / name).is_dir():
                folder = folder_of(root, name)
                declared = description.private_names if description.odoo_bundle else frozenset[str]()
                self.version(product, name, files_in(folder, declared | set(names_in(folder))), root)
            elif names := description.operator_names:
                files = files_in(private_files("production") / str(product.name) / "production", names)
                self.version(product, name, files, None)
        self.waiting_change(product, root)

    def waiting_change(self, product: Product, root: Path) -> None:
        selection, sets = root / WAITING, sets_of(product)
        if not selection.is_file():
            return
        saved = Waiting.model_validate_json(selection.read_bytes())
        name, folder = saved.version, folder_of(root, saved.version)
        # A change saved for an earlier release had to be discarded, so it isn't brought along.
        if saved.baseline == sets.source().id and not sets.named(name):
            self.version(product, name, files_in(folder, names_in(folder)), root, pending=True, based_on_id=sets.live().id)

    # Each of Launchplane's own keys has a row, also before anyone has entered it.
    def own(self) -> None:
        for field_name, (file, name, purpose) in OWN_KEYS.items():
            key = self.key(None, field_name, name=name, purpose=purpose)
            data = b"" if key["value_ids"] or not file.is_file() else file.read_bytes().strip()
            if data and open_values(self.value(key, data, None)) != {field_name: data}:
                reason = f"The saved key for {name} doesn't match its file."
                raise CannotOpen(reason)


def names_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir() if not path.name.startswith("."))


# Each part in a transaction of its own, so a bad file of one site stops neither another nor Launchplane's own keys. The
# releases still read the files of a site that couldn't be taken over.
def take_over(registry: Registry, number: int | None) -> None:
    try:
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            if number is None:
                TakeOver(env).own()
                return
            product = records(env, Product).browse(number)
            cast(ProductKeys, product)._list_keys()  # pyright: ignore[reportPrivateUsage]
            if SLUG.fullmatch(str(product.name)):
                TakeOver(env).product(product)
    except (CannotOpen, ProductError, DatabaseError, OSError, ValueError) as error:
        # A badly formed file is named by its kind only, because the message could quote it.
        why = error if isinstance(error, CannotOpen) else type(error).__name__
        _logger.warning(
            "Could not take the keys of %s over from their files. %s", f"site {number}" if number else "Launchplane", why
        )


def take_over_keys(registry: Registry) -> None:
    if not may_open():
        return
    with registry.cursor() as cr:
        products = records(api.Environment(cr, SUPERUSER_ID, {"active_test": False}), Product).search([]).ids
    for number in (None, *products):
        take_over(registry, number)
