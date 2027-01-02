"""Takes the keys over from the files that held them, once. It goes with the files."""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, cast

from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from pydantic import BaseModel, TypeAdapter

from launchplane.container_host import odoo_bundle_root, private_files
from launchplane.instance import BOT_SETTINGS_NAME, is_test_copy
from launchplane.sealed import CannotOpen, lock, public_half

from .description import product_description
from .keys import OWN_KEYS, Key, KeySet, KeyValue, ProductKeys, open_values, ready_root_key, sets_of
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


def edits_of(folder: Path) -> dict[str, Edit]:
    path = folder / EDITS
    return TypeAdapter(dict[str, Edit]).validate_json(path.read_bytes()) if path.is_file() else {}


# An edit copied into a later version names the version it was made in, which keeps the details.
def edit_of(root: Path, version: str, name: str) -> Edit | None:
    edit = edits_of(root / version).get(name)
    return edits_of(root / edit.origin).get(name) if edit and edit.origin else edit


def files_in(folder: Path, names: frozenset[str] | None = None) -> dict[str, bytes]:
    paths = [folder / name for name in sorted(names)] if names is not None else sorted(folder.iterdir())
    return {path.name: data for path in paths if path.is_file() and not path.name.startswith(".") and (data := path.read_bytes())}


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

    def version(self, product: Product, name: str, files: dict[str, bytes], root: Path | None) -> None:
        sets = records(self.env, KeySet)
        if not files or sets.search_count([("product_id", "=", product.id), ("name", "=", name)], limit=1):
            return
        values = records(self.env, KeyValue)
        for field_name, data in files.items():
            key, edit = self.key(product, field_name), edit_of(root, name, field_name) if root else None
            values |= self.value(key, data, edit)
            if edit:
                key["end_date"] = edit.end_date
        made = sets.create({"product_id": product.id, "name": name, "value_ids": [fields.Command.set(values.ids)]})
        if open_values(made["value_ids"]) != files:
            reason = f"The saved keys of {product.name} don't match their files."
            raise CannotOpen(reason)

    def product(self, product: Product) -> None:
        sets, root = sets_of(product), odoo_bundle_root() / str(product.name)
        # Oldest first, so the newest dates stand on the key. A change that was discarded has a folder and no release.
        for release in reversed(sets.releases()):
            name = str(sets.set_name(release))
            if re.fullmatch(BOT_SETTINGS_NAME, name) and (root / name).is_dir():
                self.version(product, name, files_in(root / name), root)
            elif name.startswith("original-"):
                names = product_description(release["accepted_description"] or {}).operator_names
                self.version(product, name, files_in(private_files("production") / str(product.name) / "production", names), None)
        waiting = root / WAITING
        if waiting.is_file():
            name = Waiting.model_validate_json(waiting.read_bytes()).version
            live = sets.live()
            if name not in {sets.set_name(release) for release in sets.releases()} and (root / name).is_dir():
                self.version(product, name, files_in(root / name), root)
                sets.named(name)["based_on_id"] = live

    # Each of Launchplane's own keys has a row, also before anyone has entered it.
    def own(self) -> None:
        for field_name, (file, name, purpose) in OWN_KEYS.items():
            key = self.key(None, field_name, name=name, purpose=purpose)
            data = b"" if key["value_ids"] or not file.is_file() else file.read_bytes().strip()
            if data and open_values(self.value(key, data, None)) != {field_name: data}:
                reason = f"The saved key for {name} doesn't match its file."
                raise CannotOpen(reason)


def take_over_keys(registry: Registry) -> None:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        moving = TakeOver(env)
        moving.own()
        for product in records(env, Product).search([]):
            cast(ProductKeys, product)._list_keys()  # pyright: ignore[reportPrivateUsage]
            if SLUG.fullmatch(str(product.name)):
                with cr.savepoint():
                    moving.product(product)


# A test copy must never open what the live site saved.
def take_over_or_say_why(registry: Registry) -> None:
    if is_test_copy():
        return
    try:
        take_over_keys(registry)
    except (CannotOpen, OSError, ValueError) as error:
        # The releases still read the files, so nothing stops for it. A badly formed file is named by its kind only.
        why = type(error).__name__ if isinstance(error, ValueError) else error
        _logger.warning("Could not take the keys over from their files. %s", why)
