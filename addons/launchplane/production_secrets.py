from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fcntl import LOCK_EX, flock
from http import HTTPStatus
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event
from typing import Final, Literal
from uuid import uuid4

from aiohttp import web
from docker.errors import DockerException
from odoo import api, fields, http
from odoo.orm.registry import Registry
from odoo.tools.misc import format_date
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError

from launchplane.act import Stopped, private_check_failure
from launchplane.container_host import ContainerHostError, odoo_bundle_root, private_files
from launchplane.instance import BOT_SETTINGS_NAME, Verdict
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import Gate, RecordError, Refused, Stands, key_digest
from launchplane.secret_boundary import JsonValue
from launchplane.test_settings import SecretName

from .boundary import process_secrets
from .controllers import browser_problem, current, product_form_path
from .description import product_description
from .hosts import lane_host
from .moves import SLUG
from .operations import PRIVATE_SETTINGS_SOCKET, OperationsUnavailable, Reply, call_operation, operation_app
from .people import is_director
from .reports import Product
from .requests import MoveRequest, records
from .rollback import read_production, signed_in_director
from .store import RequestStore

log = logging.getLogger(__name__)
MAX_VALUE: Final = 4096
MAX_VERSION: Final = 64 * 1024
PRIVATE_NAME: Final = TypeAdapter(SecretName)
EDITS: Final = ".edits.json"
WAITING: Final = ".waiting.json"
IN_PROGRESS: Final = (Stands.WAITING, Stands.WORKING)
REMINDER_LEAD: Final = timedelta(days=30)
UNREAD_SETTINGS: Final = (RecordError, Stopped, ContainerHostError, DockerException, ProxyError, OSError)


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    product: str
    action: Literal["view", "pending", "save", "apply", "discard", "previous", "end_date"]
    expected: str = ""
    baseline: int = 0
    values: dict[SecretName, SecretStr] = Field(default_factory=dict, repr=False)
    end_dates: dict[SecretName, date | None] = Field(default_factory=dict)


class Edit(BaseModel):
    saved: datetime
    actor: int
    end_date: date | None = Field(default=None, exclude_if=lambda value: value is None)
    origin: str = Field(default="", exclude_if=lambda value: not value)


class Waiting(BaseModel):
    baseline: int
    version: str


EDIT_MAP: Final = TypeAdapter(dict[SecretName, Edit])


@dataclass(frozen=True)
class Version:
    values: dict[str, bytes] = field(default_factory=dict[str, bytes], repr=False)
    edits: dict[str, Edit] = field(default_factory=dict[str, Edit])


def declared_names(product: Product) -> frozenset[str]:
    odoo = RequestStore.description(product).odoo
    return odoo.production_key_names if odoo else frozenset()


def version_folder(root: Path, version: str) -> Path:
    folder = root / version
    if not re.fullmatch(BOT_SETTINGS_NAME, version) or folder.resolve() != folder:
        raise Refused("The worker could not confirm the private settings version.")
    return folder


def value_bytes(value: SecretStr) -> bytes:
    raw = value.get_secret_value()
    if "\r" in raw or "\n" in raw or "\x00" in raw:
        raise Refused("Enter each new value as one line of text.")
    data = raw.encode()
    if not 0 < len(data) <= MAX_VALUE:
        raise Refused(f"Each new value must contain between 1 and {MAX_VALUE} bytes of text.")
    return data


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def product_directory(product: str) -> Generator[Path]:
    root = odoo_bundle_root() / product
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(fd, LOCK_EX)
        yield root
    finally:
        os.close(fd)


def read_version(root: Path, version: str) -> Version:
    folder = version_folder(root, version)
    values: dict[str, bytes] = {}
    for path in folder.iterdir():
        if path.name == EDITS:
            continue
        name = PRIVATE_NAME.validate_python(path.name)
        if not path.is_file() or path.is_symlink():
            raise Refused("The worker could not confirm the saved private files.")
        values[name] = path.read_bytes()
    return Version(values, version_edits(root, version))


def version_folders(root: Path) -> Generator[Path]:
    for folder in sorted(root.iterdir()):
        if folder.is_dir() and re.fullmatch(BOT_SETTINGS_NAME, folder.name):
            yield version_folder(root, folder.name)


def stored_edits(folder: Path) -> dict[str, Edit]:
    path = folder / EDITS
    if path.is_symlink():
        raise Refused("The worker could not confirm the saved key details.")
    return EDIT_MAP.validate_json(path.read_bytes()) if path.exists() else {}


def version_edits(root: Path, version: str) -> dict[str, Edit]:
    editions = {version: stored_edits(version_folder(root, version))}
    edits: dict[str, Edit] = {}
    for key, saved in editions[version].items():
        origin = saved.origin or version
        if origin not in editions:
            editions[origin] = stored_edits(version_folder(root, origin))
        detail = editions[origin].get(key)
        if detail is None or detail.origin:
            raise Refused("The worker could not confirm the saved key details.")
        edits[key] = detail.model_copy(update={"origin": origin})
    return edits


def copies_of_edit(root: Path, key: str, saved: Edit, value: bytes) -> list[tuple[Path, dict[str, Edit]]]:
    copies: list[tuple[Path, dict[str, Edit]]] = []
    for folder in version_folders(root):
        if folder.name == saved.origin:
            continue
        edits = stored_edits(folder)
        copy = edits.get(key)
        path = folder / key
        if (
            copy
            and (copy.saved, copy.actor) == (saved.saved, saved.actor)
            and path.is_file()
            and not path.is_symlink()
            and path.read_bytes() == value
        ):
            copies.append((folder, edits))
    return sorted(copies, key=lambda item: not item[1][key].origin)


def write_version(root: Path, name: str, version: Version) -> None:
    if sum(map(len, version.values.values())) > MAX_VERSION:
        raise Refused("The saved private files exceed the maximum size.")
    with TemporaryDirectory(dir=root, prefix=".") as staging:
        stage = Path(staging)
        editions = {
            key: edit.model_copy(update={"end_date": None})
            if edit.origin and edit.origin != name
            else edit.model_copy(update={"origin": ""})
            for key, edit in version.edits.items()
        }
        for key, content in [*version.values.items(), (EDITS, EDIT_MAP.dump_json(editions))]:
            fd = os.open(stage / key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        sync_directory(stage)
        stage.rename(version_folder(root, name))
        sync_directory(root)


def set_waiting(root: Path, waiting: Waiting | None) -> None:
    selection = root / WAITING
    if waiting is None:
        selection.unlink(missing_ok=True)
    else:
        replace_metadata(selection, waiting.model_dump_json().encode())
    sync_directory(root)


def replace_metadata(path: Path, content: bytes, *, staging: Path | None = None) -> None:
    with NamedTemporaryFile(dir=staging or path.parent, prefix=".", delete_on_close=False) as stage:
        stage.write(content)
        stage.flush()
        os.fsync(stage.fileno())
        Path(stage.name).replace(path)
    sync_directory(path.parent)


def read_waiting(root: Path) -> Waiting | None:
    path = root / WAITING
    return Waiting.model_validate_json(path.read_bytes()) if path.exists() else None


def release_rows(product: Product) -> list[tuple[MoveRequest, str | None]]:
    rows = records(product.env, MoveRequest).search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", "production"),
            ("release_verdict", "=", Verdict.COMMITTED),
            "|",
            ("stands", "=", Stands.DONE),
            "&",
            "&",
            ("stands", "=", Stands.FAILED),
            ("release_switch_sent", "=", True),
            ("release_rollback_verified", "=", False),
        ],
        order="id desc",
    )
    return [(row, row["accepted_description"].get("odoo_bundle") if row["accepted_description"] else None) for row in rows]


def jobs_files(row: MoveRequest) -> frozenset[str]:
    if not row or not row["accepted_description"]:
        return frozenset()
    description = product_description(row["accepted_description"])
    jobs = description.odoo.production_jobs if description.odoo else None
    return frozenset[str](jobs.settings.values()) if jobs else frozenset[str]()


def jobs_baseline(product: Product, names: frozenset[str]) -> Version:
    folder = private_files("production") / str(product.name) / "production"
    files: dict[str, bytes] = {}
    for name in names:
        path = folder / name
        if path.parent != folder or path.resolve() != path:
            raise Refused("The worker could not confirm the existing production settings files.")
        if path.is_file() and (data := path.read_bytes().rstrip(b"\r\n")):
            files[name] = data
    return Version(files)


def dates(product: Product, version: Version, names: frozenset[str]) -> list[JsonValue]:
    result: list[JsonValue] = []
    today = fields.Date.context_today(product)
    for name in sorted(names):
        edit = version.edits.get(name)
        actor = product.env["res.users"].sudo().browse(edit.actor).exists() if edit else None
        result.append(
            {
                "name": name,
                "set": name in version.values,
                "date": format_date(product.env, edit.saved, date_format="MMM d, yyyy") if edit else None,
                "actor": actor["name"] if actor else None,
                "end_date": edit.end_date.isoformat() if edit and edit.end_date else None,
                "end_label": format_date(product.env, edit.end_date, date_format="MMM d, yyyy") if edit and edit.end_date else None,
                "expired": bool(edit and edit.end_date and edit.end_date < today),
                "dated": edit is not None,
            }
        )
    return result


def different(live: Version, selected: Version, names: frozenset[str]) -> frozenset[str]:
    return frozenset(name for name in names if live.values.get(name) != selected.values.get(name))


def replacements(entry: Entry, saved: Version, live: Version) -> dict[str, bytes]:
    supplied = {key: value_bytes(value) for key, value in entry.values.items()}
    changed = {key: value for key, value in supplied.items() if value != saved.values.get(key)}
    for key in entry.end_dates:
        if key in changed and changed[key] != live.values.get(key):
            continue
        if key in saved.edits and key not in changed:
            raise Refused(f"Use Change end date to edit the date on the saved {key} key.")
        raise Refused(f"Enter a new value to set an end date for {key}.")
    if not changed:
        raise Refused("The entered values already match the saved values.")
    return changed


@dataclass(frozen=True)
class Settings:
    product: Product
    root: Path
    names: frozenset[str]
    source: MoveRequest
    live: Version
    waiting: Waiting | None
    recent: MoveRequest
    prior: str | None
    last_used: datetime | None

    @classmethod
    def read(cls, product: Product, root: Path, names: frozenset[str], waiting: Waiting | None) -> Settings:
        history = release_rows(product)
        model = records(product.env, MoveRequest)
        if not history:
            return cls(product, root, names, model.browse(), Version(), waiting, model.browse(), None, None)
        reading = read_production(product.env, product)
        description = RequestStore.released_description(product.env, reading.active, product.ids[0])
        source = model.search([("generation", "=", reading.active.generation)], limit=1)
        live = description.odoo_bundle
        earlier = [(row, name) for row, name in history if row.ids[0] < source.ids[0]]
        prior, last_used = previous_release(root, source, live, earlier)
        if waiting and (live == waiting.version or any(name == waiting.version for _, name in history)):
            set_waiting(root, None)
            waiting = None
        recent = model.search(
            [("product_id", "=", product.id), ("settings_source_id", "!=", False), ("stands", "in", IN_PROGRESS)],
            order="id desc",
            limit=1,
        ) or model.search([("settings_source_id", "=", source.id)], order="id desc", limit=1)
        return cls(
            product,
            root,
            names,
            source,
            read_version(root, live) if live else jobs_baseline(product, jobs_files(source)),
            waiting,
            recent,
            prior,
            last_used,
        )

    def pending_version(self) -> Version:
        return read_version(self.root, self.waiting.version) if self.waiting else Version()

    def saved_edits(self) -> dict[str, Edit]:
        if not self.waiting or not self.source or self.waiting.baseline != self.source.id:
            return self.live.edits
        selected = self.pending_version()
        changed = different(self.live, selected, self.names)
        return self.live.edits | {key: saved for key, saved in selected.edits.items() if key in changed}

    def previous_version(self) -> Version:
        return read_version(self.root, self.prior) if self.prior else Version()

    def view(self) -> dict[str, JsonValue]:
        selected = self.pending_version()
        changed = different(self.live, selected, self.names) if self.waiting else frozenset[str]()
        earlier = self.previous_version()
        older = different(self.live, earlier, self.names) if self.can_use(earlier) else frozenset[str]()
        busy = bool(self.recent and self.recent.stands in IN_PROGRESS)
        return {
            "rows": dates(self.product, self.live, self.names),
            "changes": dates(self.product, selected, changed),
            "previous": dates(self.product, earlier, older),
            "can_apply": bool(changed and self.can_use(selected) and self.waiting and self.waiting.baseline == self.source.id),
            "applicable": bool(self.source),
            "busy": busy,
            "stale": bool(self.waiting and self.waiting.baseline != self.source.id),
            "last_used": format_date(self.product.env, self.last_used, date_format="MMM d, yyyy") if self.last_used else None,
            "missing": list[JsonValue](sorted(self.names - self.live.values.keys())),
            "waiting": self.waiting.version if self.waiting else "",
            "baseline": self.source.ids[0] if self.source else 0,
            "failed_key": self.failed_key(),
            "request": self.recent.ids[0] if self.recent else None,
        }

    def failed_key(self) -> str | None:
        if self.recent.stands != Stands.FAILED:
            return None
        if self.recent.release_switch_sent and not self.recent.release_rollback_verified:
            return None
        error = str(self.recent["saved_error"] or "")
        return next((name for name in self.names if private_check_failure(name) in error), None)

    def can_use(self, version: Version) -> bool:
        return bool(self.source and self.names <= version.values.keys())

    def save(self, entry: Entry, actor: int) -> None:
        if entry.end_dates.keys() - entry.values.keys():
            raise Refused("Enter a replacement value for each end date.")
        if not entry.values or entry.values.keys() - self.names:
            raise Refused("Enter one or more values for the secrets declared by this product.")
        if self.waiting and self.waiting.baseline != (self.source.id or 0):
            raise Refused("Discard the earlier save before replacing values for this production release.")
        source = self.pending_version() if self.waiting else self.live
        changed = replacements(entry, source, self.live)
        now = datetime.now(UTC)
        name = uuid4().hex[:30]
        edits = source.edits | {key: Edit(saved=now, actor=actor, end_date=entry.end_dates.get(key)) for key in changed}
        for key, value in changed.items():
            if value == self.live.values.get(key):
                edits.pop(key)
                if key in self.live.edits:
                    edits[key] = self.live.edits[key]
        replacement = Version(self.baseline_files() | source.values | changed, edits)
        if different(self.live, replacement, self.names):
            write_version(self.root, name, replacement)
            set_waiting(self.root, Waiting(baseline=self.source.ids[0] if self.source else 0, version=name))
        else:
            set_waiting(self.root, None)

    def baseline_files(self) -> dict[str, bytes]:
        historical = self.live.values
        if self.source and not product_description(self.source["accepted_description"]).odoo_bundle:
            names = frozenset(name for row, version in release_rows(self.product) if version is None for name in jobs_files(row))
            historical = jobs_baseline(self.product, names).values | historical
            baseline = legacy_version(self.source)
            if historical and not version_folder(self.root, baseline).exists():
                write_version(self.root, baseline, Version(historical))
        return historical

    def change(self, entry: Entry, actor: int) -> None:
        if self.recent and self.recent.stands in IN_PROGRESS:
            raise Refused("Production has a settings request in progress. Wait for it to finish.")
        if entry.expected != (self.waiting.version if self.waiting else "") or entry.baseline != (self.source.id or 0):
            raise Refused("Production secrets changed while this page was open. Review the current values and try again.")
        if entry.action == "save":
            if not self.source:
                raise Refused("The first production release must finish before you can replace its secrets here.")
            self.save(entry, actor)
        elif entry.action == "end_date":
            self.change_end_date(entry.end_dates)
        elif entry.action == "discard":
            set_waiting(self.root, None)
        else:
            self.apply(entry.action == "previous", actor)

    def change_end_date(self, end_dates: dict[str, date | None]) -> None:
        if len(end_dates) != 1 or end_dates.keys() - self.names:
            raise Refused("Choose one saved secret to change its end date.")
        if self.waiting and self.waiting.baseline != (self.source.id or 0):
            raise Refused("Discard the earlier save before changing an end date.")
        ((key, end_date),) = end_dates.items()
        saved = self.saved_edits().get(key)
        if saved is None or not saved.origin:
            raise Refused("Save this key before changing its end date.")
        value = read_version(self.root, saved.origin).values.get(key)
        if value is None:
            raise Refused("The worker could not confirm the saved key.")
        for copy, aliases in copies_of_edit(self.root, key, saved, value):
            if aliases[key].origin != saved.origin:
                aliases[key] = saved.model_copy(update={"end_date": None})
                replace_metadata(copy / EDITS, EDIT_MAP.dump_json(aliases), staging=self.root)
        folder = version_folder(self.root, saved.origin)
        edits = stored_edits(folder)
        edits[key] = saved.model_copy(update={"end_date": end_date, "origin": ""})
        replace_metadata(folder / EDITS, EDIT_MAP.dump_json(edits), staging=self.root)

    def apply(self, previous: bool, actor: int) -> None:
        selected = self.prior if previous else self.waiting.version if self.waiting else None
        version = self.previous_version() if previous else self.pending_version()
        if not self.source or not selected or not self.can_use(version):
            raise Refused("Set all the required secrets before asking Launchplane to apply the change.")
        if not previous and self.waiting and self.waiting.baseline != self.source.id:
            raise Refused("Production changed after this save. Replace the affected values again for the current release.")
        name = str(self.product.name)
        host = lane_host(self.product.env, name, "production")
        if host is None:
            raise Refused("Production has no attached host.")
        store = RequestStore(self.product.env.registry, Gate(process_secrets), host_id=host.id, default=host.is_default)
        store.admit_private_settings(
            name,
            self.source.ids[0],
            selected,
            key_digest(uuid4().hex) or "",
            actor,
            key="odoo_bundle",
        )


def legacy_version(row: MoveRequest) -> str:
    return f"original-{row.ids[0]}"


def previous_release(
    root: Path,
    source: MoveRequest,
    live: str | None,
    earlier: list[tuple[MoveRequest, str | None]],
) -> tuple[str | None, datetime | None]:
    if live is None:
        return None, None
    last = source
    for row, name in earlier:
        if name != live:
            selected = name or legacy_version(row)
            if version_folder(root, selected).is_dir():
                return selected, last.ended_at if isinstance(last.ended_at, datetime) else None
            break
        last = row
    return None, None


def reminder_end(edit: Edit, today: date) -> date | None:
    if edit.end_date is not None and edit.end_date <= today + REMINDER_LEAD:
        return edit.end_date
    return None


def product_reminders(product: Product, root: Path) -> list[JsonValue]:
    today = fields.Date.context_today(product)
    if not any(reminder_end(edit, today) for folder in version_folders(root) for edit in stored_edits(folder).values()):
        return []
    names = declared_names(product)
    settings = Settings.read(product, root, names, read_waiting(root))
    result: list[JsonValue] = []
    for key, edit in sorted(settings.saved_edits().items()):
        if key in names and (end_date := reminder_end(edit, today)) is not None:
            result.append(
                {
                    "key": key,
                    "product": product.display_name,
                    "end": format_date(product.env, end_date, date_format="MMM d, yyyy"),
                    "expired": end_date < today,
                    "url": f"/products/{product.ids[0]}/production-secrets#lp-key-{key}",
                }
            )
    return result


def key_reminders(env: api.Environment) -> dict[str, JsonValue]:
    base = odoo_bundle_root()
    names = [folder.name for folder in base.iterdir() if folder.is_dir() and SLUG.fullmatch(folder.name)] if base.is_dir() else []
    products = records(env, Product).search([("name", "in", names)])
    reminders: list[JsonValue] = []
    unavailable = False
    for product in products:
        try:
            with product_directory(str(product.name)) as root:
                reminders.extend(product_reminders(product, root))
        except (*UNREAD_SETTINGS, Refused, ProductError, ValidationError, UnicodeError):
            unavailable = True
    return {"reminders": reminders, "unavailable": unavailable}


def save_from_session(env: api.Environment, arguments: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "A signed-in Director session is required."})
    try:
        if arguments == {"action": "reminders"}:
            return Reply(status=200, body=key_reminders(env(su=True)))
        entry = Entry.model_validate(arguments)
        if not SLUG.fullmatch(entry.product):
            raise Refused("Choose a registered Odoo product.")
        product = RequestStore.registration(env(su=True), entry.product)
        names = declared_names(product)
        if not names:
            raise Refused("This product has no declared production secrets.")
        with product_directory(entry.product) as root:
            waiting = read_waiting(root)
            if entry.action == "pending":
                return Reply(
                    status=200,
                    body={"pending": bool(waiting and all(name != waiting.version for _, name in release_rows(product)))},
                )
            settings = Settings.read(product, root, names, waiting)
            if entry.action == "view":
                return Reply(status=200, body=settings.view())
            settings.change(entry, env.uid)
            return Reply(status=200, body={})
    except ValidationError, UnicodeError:
        return Reply(status=422, body={"error": "The worker could not read the private settings. Review the declared keys."})
    except (Refused, ProductError) as error:
        return Reply(status=409, body={"error": str(error)})
    except RecordError, Stopped, ContainerHostError, DockerException, ProxyError, OSError:
        return Reply(
            status=503, body={"error": "The worker could not confirm the production secrets. Check again before continuing."}
        )


def worker_settings(env: api.Environment, product: str, action: str, **arguments: JsonValue) -> Reply:
    try:
        return call_operation(env, "store_odoo_secrets", {"product": product, "action": action, **arguments}, seconds=20)
    except OperationsUnavailable:
        return Reply(status=503, body={"error": "The worker did not answer. Check again before continuing."})


async def private_server(registry: Registry, stopped: Event) -> None:
    PRIVATE_SETTINGS_SOCKET.unlink(missing_ok=True)
    runner = web.AppRunner(operation_app(registry, private_settings=True), access_log=None)
    await runner.setup()
    try:
        await web.UnixSite(runner, str(PRIVATE_SETTINGS_SOCKET)).start()
        PRIVATE_SETTINGS_SOCKET.chmod(0o600)
        await asyncio.to_thread(stopped.wait)
    finally:
        await runner.cleanup()
        PRIVATE_SETTINGS_SOCKET.unlink(missing_ok=True)


def serve_private_settings(registry: Registry, stopped: Event) -> None:
    while not stopped.is_set() and PRIVATE_SETTINGS_SOCKET.parent.is_dir():
        try:
            asyncio.run(private_server(registry, stopped))
        except OSError, RuntimeError:
            log.warning("The production secrets form could not start its private socket. Retrying.")
            stopped.wait(15)


class ProductionSecrets(http.Controller):
    @http.route("/products/<int:number>/production-secrets", type="http", auth="user", methods=["GET", "POST"], csrf=True)
    def form(self, number: int, action: str = "", expected: str = "", baseline: str = "0", **fields: str) -> http.Response:
        env = current.env
        if not signed_in_director():
            return browser_problem("Production secrets", "Only the signed-in Director can open this page.", HTTPStatus.FORBIDDEN)
        product = records(env, Product).browse(number).exists()
        try:
            names = declared_names(product) if product else frozenset[str]()
        except ProductError as error:
            return browser_problem("Production secrets", str(error), HTTPStatus.CONFLICT)
        if not names:
            return browser_problem("Production secrets", "This product has no declared production secrets.", HTTPStatus.NOT_FOUND)
        path = f"/products/{number}/production-secrets"
        notice = None
        status = 200
        if current.httprequest.method == "POST":
            answer = self.change(str(product.name), action, expected, baseline, fields)
            if answer.status == 200:
                return http.Response(status=303, headers={"Location": path, "Cache-Control": "no-store"})
            status, notice = answer.status, secret_error(answer)
        view = worker_settings(env, str(product.name), "view")
        state = view.body if view.status == 200 and isinstance(view.body, dict) else {}
        context: dict[str, object] = {
            "product": product.display_name,
            "back": product_form_path(env, number),
            "path": path,
            "limit": MAX_VALUE,
            "notice": notice or (secret_error(view) if not state else None),
            "state": state,
        }
        response = http.request.render("launchplane.production_secrets", context, status=max(status, view.status))  # pyright: ignore[reportUnknownMemberType]
        response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def change(product: str, action: str, expected: str, baseline: str, fields: dict[str, str]) -> Reply:
        if (
            action not in {"save", "apply", "discard", "previous", "end_date"}
            or not re.fullmatch(r"[0-9]{1,10}", baseline)
            or any(not key.startswith(("value_", "end_")) for key in fields)
        ):
            return Reply(status=422, body={"error": "Review the declared keys and try again."})
        values = dict[str, JsonValue](
            (key.removeprefix("value_"), value) for key, value in fields.items() if key.startswith("value_") and value
        )
        end_dates = dict[str, JsonValue](
            (key.removeprefix("end_"), value or None)
            for key, value in fields.items()
            if key.startswith("end_") and (value or action == "end_date")
        )
        return worker_settings(
            current.env,
            product,
            action,
            expected=expected,
            baseline=int(baseline),
            values=values,
            end_dates=end_dates,
        )


def secret_error(answer: Reply) -> JsonValue:
    return answer.body.get("error") if isinstance(answer.body, dict) else "The worker could not confirm the production secrets."
