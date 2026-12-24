import asyncio
import logging
import os
import re
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Final

from aiohttp import web
from docker.errors import DockerException
from odoo import api, http
from odoo.orm.registry import Registry
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError

from launchplane.act import Stopped
from launchplane.container_host import ContainerHostError, odoo_bundle_root
from launchplane.instance import BOT_SETTINGS_NAME, Verdict
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import Refused
from launchplane.secret_boundary import JsonValue
from launchplane.test_settings import SecretName

from .controllers import browser_problem, current, product_form_path
from .moves import SLUG
from .operations import PRIVATE_SETTINGS_SOCKET, OperationsUnavailable, Reply, call_operation, operation_app
from .people import is_director
from .reports import Product
from .requests import MoveRequest, records
from .rollback import read_production, signed_in_director
from .store import RequestStore

log = logging.getLogger(__name__)
MAX_VALUE: Final = 4096
MAX_BUNDLE: Final = 64 * 1024
PRIVATE_NAME: Final = TypeAdapter(SecretName)


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    product: str
    bundle: str = Field(pattern=f"^{BOT_SETTINGS_NAME}$")
    previous: str | None = Field(default=None, pattern=f"^{BOT_SETTINGS_NAME}$")
    values: dict[str, SecretStr] = Field(repr=False)


def declared_names(product: Product) -> frozenset[str]:
    odoo = RequestStore.description(product).odoo
    return frozenset(odoo.production_secrets) if odoo else frozenset()


def bundle_folder(root: Path, bundle: str) -> Path:
    folder = root / bundle
    if not re.fullmatch(BOT_SETTINGS_NAME, bundle) or folder.resolve() != folder:
        raise Refused("Choose a plain private bundle name.")
    return folder


def bundle_value(previous: Path | None, name: str, supplied: SecretStr | None) -> bytes:
    if supplied is not None:
        raw = supplied.get_secret_value()
        if "\r" in raw or "\n" in raw:
            raise Refused("Enter each private value on one line.")
        value = raw.encode()
    elif previous is not None and (source := previous / name).is_file() and not source.is_symlink():
        with source.open("rb") as stream:
            value = stream.read(MAX_VALUE + 1)
    else:
        raise Refused("Enter every declared value or name the previous bundle for the blank fields.")
    if not value or len(value) > MAX_VALUE or b"\x00" in value:
        raise Refused(f"Each private value must contain between 1 and {MAX_VALUE} bytes of text.")
    return value


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def replacement_values(root: Path, entry: Entry, names: frozenset[str], serving: str | None) -> dict[str, bytes]:
    previous = bundle_folder(root, entry.previous) if entry.previous else None
    if previous is not None and not previous.is_dir():
        raise Refused("Choose an existing private bundle for the previous values.")
    values = {name: bundle_value(previous, name, entry.values.get(name)) for name in names}
    selected = bundle_folder(root, serving) if serving else None
    for historical in dict.fromkeys(path for path in (previous, selected) if path is not None):
        try:
            for file in historical.iterdir():
                name = PRIVATE_NAME.validate_python(file.name)
                if name not in values:
                    values[name] = bundle_value(historical, name, None)
        except ValidationError:
            raise Refused("A previous bundle includes an invalid private file name.") from None
    return values


def store_bundle(root: Path, entry: Entry, names: frozenset[str], *, serving: str | None = None) -> None:
    if not names or entry.values.keys() - names:
        raise Refused("Enter only the values declared for this product.")
    if not entry.values:
        raise Refused("Enter at least one new private value.")
    if root.resolve() != root:
        raise Refused("The worker could not confirm the product's private directory.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = bundle_folder(root, entry.bundle)
    values = replacement_values(root, entry, names, serving)
    if sum(map(len, values.values())) > MAX_BUNDLE:
        raise Refused("The private bundle is too large.")
    with TemporaryDirectory(dir=root, prefix=".") as staging:
        for name, value in values.items():
            descriptor = os.open(Path(staging) / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
        sync_directory(Path(staging))
        try:
            Path(staging).rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            raise Refused("That bundle name already exists. Choose a new name to keep the earlier values.") from None
        sync_directory(root)


def serving_bundle(env: api.Environment, product: Product) -> str | None:
    if not records(env, MoveRequest).search_count(
        [("product_id", "=", product.id), ("lane", "=", "production"), ("release_verdict", "=", Verdict.COMMITTED)], limit=1
    ):
        return None
    try:
        instance = read_production(env, product).active
        released = RequestStore.released_description(env, instance, product.ids[0])
        settings = RequestStore.production_lane_settings(env, product.ids[0])
        selected = RequestStore.serving_private_settings(released, settings).get("odoo_bundle")
        return selected if isinstance(selected, str) else None
    except Refused, Stopped, ContainerHostError, DockerException, ProxyError, OSError:
        raise Refused("Name the previous bundle to keep its private values while production cannot be confirmed.") from None


def save_from_session(env: api.Environment, arguments: dict[str, JsonValue]) -> Reply:
    if not is_director(env):
        return Reply(status=403, body={"error": "A signed-in Director session is required."})
    try:
        entry = Entry.model_validate(arguments)
        if not SLUG.fullmatch(entry.product):
            raise Refused("Choose a registered Odoo product.")
        product = RequestStore.registration(env, entry.product)
        store_bundle(
            odoo_bundle_root() / entry.product,
            entry,
            declared_names(product),
            serving=serving_bundle(env, product) if entry.previous is None else None,
        )
    except ValidationError:
        return Reply(status=422, body={"error": "Enter a bundle name and the product's declared private values."})
    except (Refused, ProductError) as error:
        return Reply(status=409, body={"error": str(error)})
    except OSError:
        return Reply(
            status=503, body={"error": "The worker could not confirm the private bundle. A retry preserves any saved copy."}
        )
    return Reply(status=201, body={"bundle": entry.bundle})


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
    def form(self, number: int, bundle: str = "", previous: str = "", **fields: str) -> http.Response:
        env = current.env
        if not signed_in_director():
            return browser_problem("Production secrets", "Only the signed-in Director can enter values.", HTTPStatus.FORBIDDEN)
        product = records(env, Product).browse(number).exists()
        try:
            names = declared_names(product) if product else frozenset[str]()
        except ProductError as error:
            return browser_problem("Production secrets", str(error), HTTPStatus.CONFLICT)
        if not names:
            return browser_problem("Production secrets", "This product has no declared Odoo secrets.", HTTPStatus.NOT_FOUND)
        path = product_form_path(env, number)
        context: dict[str, object] = {
            "product": product.display_name,
            "names": sorted(names),
            "back": path,
            "action": f"/products/{number}/production-secrets",
            "limit": MAX_VALUE,
            "notice": "",
            "saved": False,
        }
        status = HTTPStatus.OK
        if current.httprequest.method == "POST":
            status, notice, saved = self.save(str(product.name), bundle, previous, fields)
            context.update(notice=notice, saved=saved)
        response = http.request.render("launchplane.production_secrets", context, status=status.value)  # pyright: ignore[reportUnknownMemberType]
        response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def save(product: str, bundle: str, previous: str, fields: dict[str, str]) -> tuple[HTTPStatus, str, bool]:
        if any(not key.startswith("value_") for key in fields):
            return HTTPStatus.UNPROCESSABLE_CONTENT, "Enter the product's declared private values.", False
        values = dict[str, JsonValue]((key.removeprefix("value_"), value) for key, value in fields.items() if value)
        try:
            answer = call_operation(
                current.env,
                "store_odoo_secrets",
                {"product": product, "bundle": bundle, "previous": previous or None, "values": values},
                seconds=15,
            )
        except OperationsUnavailable:
            return HTTPStatus.SERVICE_UNAVAILABLE, "The worker did not confirm the save. Check it before continuing.", False
        if answer.status == HTTPStatus.CREATED:
            return HTTPStatus.OK, "Private bundle saved.", True
        error = answer.body.get("error") if isinstance(answer.body, dict) else None
        return HTTPStatus(answer.status), str(error or "The worker could not save the bundle."), False
