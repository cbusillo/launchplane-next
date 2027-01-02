from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from collections.abc import Mapping
from contextlib import ExitStack, closing
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Event
from typing import Literal, Protocol, cast, override

from aiohttp import web
from odoo import api, http
from odoo.exceptions import AccessError
from odoo.http import session
from odoo.http.session import SessionExpiredException
from odoo.orm.registry import Registry
from psycopg2 import OperationalError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from launchplane.docker_answers import ContainerHostError
from launchplane.instance import TEST_COPY_ONLY, is_test_copy
from launchplane.power import read_power
from launchplane.secret_boundary import JsonValue
from launchplane.slowness import read_slowness

log = logging.getLogger(__name__)
type Operation = Literal[
    "inventory",
    "placement",
    "backup_health",
    "history",
    "admission_masks",
    "cancel",
    "give_up",
    "sizing",
    "release_decision",
    "release_status",
    "hotfix",
    "rollback",
    "site_backups",
    "site_power",
    "site_slow",
    "house_assistant",
    "change",
    "open_changes",
]
SOCKET = Path("/run/launchplane-operations/reader.sock")
WORKER_OPERATIONS = ("site_backups", "change", "open_changes")
PRIVATE_SETTINGS_SOCKET = SOCKET.with_name("private-settings.sock")
DATABASE_ATTEMPTS = 3


class OperationsUnavailable(Exception):
    pass


class ApiKeys(Protocol):
    def _check_credentials(self, *, scope: str, key: str) -> int | None: ...


class Call(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Operation
    user: int
    context: dict[str, JsonValue]
    arguments: dict[str, JsonValue] = Field(repr=False)
    bearer: str = Field(default="", repr=False)
    session_id: str = Field(default="", repr=False)


class Reply(BaseModel):
    status: int
    body: JsonValue
    location: str | None = None


class SocketConnection(HTTPConnection):
    def __init__(self, seconds: float, path: Path = SOCKET) -> None:
        super().__init__("localhost", timeout=seconds)
        self.path = path

    @override
    def connect(self) -> None:
        stream = socket.socket(socket.AF_UNIX)
        try:
            stream.settimeout(self.timeout)
            stream.connect(str(self.path))
        except OSError:
            stream.close()
            raise
        self.sock = stream


def is_reader() -> bool:
    return os.getenv("LAUNCHPLANE_HOST_OPERATIONS") == "1"


def call_operation(env: api.Environment, operation: Operation, arguments: dict[str, JsonValue], *, seconds: float) -> Reply:
    if is_test_copy():
        return Reply(status=HTTPStatus.FORBIDDEN, body={"error": TEST_COPY_ONLY})
    settings = cast(Mapping[str, JsonValue], env.context)  # pyright: ignore[reportUnknownMemberType]
    context = {key: settings[key] for key in ("lang", "tz", "allowed_company_ids") if key in settings}
    bearer, session_id = authentication()
    if not (bearer or session_id):
        raise OperationsUnavailable("The operation needs the caller's Launchplane authentication.")
    call = Call(operation=operation, user=env.uid, context=context, arguments=arguments, bearer=bearer, session_id=session_id)
    connection = SocketConnection(seconds, PRIVATE_SETTINGS_SOCKET) if operation in WORKER_OPERATIONS else SocketConnection(seconds)
    try:
        with closing(connection):
            connection.request("POST", "/", call.model_dump_json().encode(), {"Content-Type": "application/json"})
            with connection.getresponse() as answer:
                if answer.status != HTTPStatus.OK:
                    raise OperationsUnavailable("The control host reader refused the operation.")
                return Reply.model_validate_json(answer.read())
    except (OSError, HTTPException, ValidationError) as error:
        raise OperationsUnavailable("The control host reader did not answer.") from error


def forward_operation(env: api.Environment, operation: Operation, arguments: dict[str, JsonValue]) -> http.Response:
    from .controllers import json_response

    try:
        answer = call_operation(env, operation, arguments, seconds=125)
    except OperationsUnavailable:
        return json_response(
            {"error": "Could not confirm the operation. Read the request and retry."}, HTTPStatus.SERVICE_UNAVAILABLE
        )
    response = json_response(answer.body, HTTPStatus(answer.status))
    if answer.location:
        response.headers["Location"] = answer.location  # pyright: ignore[reportUnknownMemberType]
    return response


def authentication() -> tuple[str, str]:
    from .controllers import current

    if not http.request:
        return "", ""
    authorization = current.httprequest.headers.get("Authorization", "").split(maxsplit=1)
    if len(authorization) == 2 and authorization[0].lower() == "bearer":
        return authorization[1], ""
    return "", current.session.sid


def authenticated(env: api.Environment, call: Call) -> bool:
    if call.user != env.uid:
        return False
    if call.bearer:
        keys = cast(ApiKeys, cast(object, env["res.users.apikeys"]))
        # noinspection PyProtectedMember
        uid = keys._check_credentials(scope="launchplane", key=call.bearer)  # pyright: ignore[reportPrivateUsage]
        if uid != env.uid and call.operation == "history":
            uid = keys._check_credentials(scope="rpc", key=call.bearer)  # pyright: ignore[reportPrivateUsage]
        return uid == env.uid
    if not call.session_id:
        return False
    stored = session.session_store().get(call.session_id)
    if stored.get("uid") != env.uid or stored.get("db") != env.cr.dbname:  # pyright: ignore[reportUnknownMemberType]
        return False
    try:
        session.check(stored, env)
    except SessionExpiredException:
        return False
    return True


def director_operation(env: api.Environment, call: Call) -> Reply:
    if call.bearer or not call.session_id:
        return Reply(status=403, body={"error": "A signed-in Director session is required."})
    if call.operation == "site_backups":
        from .sites import site_backups  # noqa: PLC0415, RUF100 - the site form is an operations client

        return site_backups(env, call.arguments["product"])
    if call.operation in ("site_power", "site_slow"):
        from .site_power import read_serving_web

        return read_serving_web(env, call.arguments["product"], read_power if call.operation == "site_power" else read_slowness)
    if call.operation == "hotfix":
        from .hotfix import hotfix_from_session

        return hotfix_from_session(env, call.arguments)
    from .rollback import rollback_from_session

    return rollback_from_session(env, call.arguments)


def gate_operation(env: api.Environment, call: Call) -> Reply:
    if call.operation == "house_assistant":
        from .assistant_answers import house_assistant

        return house_assistant(env, call.arguments)
    if call.operation == "release_decision":
        from .release_reviews import decide_from_session

        if call.bearer:
            return Reply(status=403, body={"error": "A signed-in Client session is required."})
        return decide_from_session(env, call.arguments)
    if call.operation in ("change", "open_changes"):
        from .merges import change_operation
        from .site_changes import read_open_changes

        if call.bearer:
            return Reply(status=403, body={"error": "A signed-in administrator session is required."})
        return (change_operation if call.operation == "change" else read_open_changes)(env, call.arguments)
    if call.operation in ("hotfix", "rollback", "site_power", "site_slow", *WORKER_OPERATIONS):
        return director_operation(env, call)
    return request_operation(env, call)


def request_operation(env: api.Environment, call: Call) -> Reply:
    from .moves import give_up_operation

    number = call.arguments["number"]
    if type(number) is not int:
        raise ValueError("The operation needs a request number.")
    if call.operation == "release_status":
        from .release_reviews import review_status

        if call.arguments.get("request") is True:
            return review_status(env, number, from_request=True)
        if call.bearer:
            return Reply(status=403, body={"error": "A signed-in Client session is required."})
        return review_status(env, number)
    response = cancel_operation(env, number, call) if call.operation == "cancel" else give_up_operation(env, number)
    return Reply(
        status=response.status_code,  # pyright: ignore[reportUnknownMemberType]
        body=json.loads(response.get_data()),  # pyright: ignore[reportUnknownMemberType]
        location=response.headers.get("Location"),  # pyright: ignore[reportUnknownMemberType]
    )


def cancel_operation(env: api.Environment, number: int, call: Call) -> http.Response:
    from .moves import cancel_request, retry_committed_release, retry_rollback

    director_session = bool(call.session_id and not call.bearer)
    if call.arguments.get("retry_rollback") is True:
        return retry_rollback(env, number, director_session=director_session)
    if call.arguments.get("retry_adoption") is True:
        return retry_committed_release(env, number, director_session=director_session)
    unless_started = call.arguments.get("unless_started") is True
    return cancel_request(env, number, director_session=director_session, unless_started=unless_started)


def perform(registry: Registry, call: Call) -> Reply:
    from .inventory import InventoryUnavailable

    try:
        connection, env = connect_database(registry, call)
        with connection:
            if not env.user["active"]:
                return Reply(status=403, body={"error": "An active Launchplane account is required."})
            return perform_for_actor(env, call)
    except OperationsUnavailable, OperationalError:
        return Reply(status=503, body={"error": "The control host reader could not reach the Launchplane database."})
    except AccessError:
        return Reply(status=403, body={"error": "This account cannot read the requested host or request."})
    except InventoryUnavailable as error:
        return Reply(status=503, body={"error": str(error)})
    except ContainerHostError:
        return Reply(status=503, body={"error": "Launchplane could not read the assigned host."})
    except ValueError, KeyError:
        return Reply(status=400, body={"error": "Launchplane could not read this operation."})


def connect_database(registry: Registry, call: Call) -> tuple[ExitStack, api.Environment]:
    for _ in range(DATABASE_ATTEMPTS):
        try:
            with ExitStack() as connection:
                cursor = connection.enter_context(registry.cursor())
                if call.operation in ("placement", "store_odoo_secrets"):
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")  # pyright: ignore[reportUnknownMemberType]
                env = api.Environment(cursor, call.user, call.context)
                return connection.pop_all(), env
        except OperationalError:
            continue
    raise OperationsUnavailable("The control host reader could not reach the Launchplane database.")


def perform_for_actor(env: api.Environment, call: Call) -> Reply:
    from .backups import backup_health_for_actor
    from .boundary import history_masks_for, masks_for_admission
    from .inventory import read_for_actor
    from .people import can_operate

    if not authenticated(env, call):
        return Reply(status=401, body={"error": "The operation needs the caller's Launchplane authentication."})
    if call.operation == "placement":
        from .placement import placement

        return placement(env, call.arguments)
    if call.operation == "inventory":
        return Reply(status=200, body=read_for_actor(env, call.arguments["host"]))
    if call.operation == "backup_health":
        return Reply(status=200, body=backup_health_for_actor(env, call.arguments["host"], call.arguments["data_sets"]))
    if call.operation == "history":
        return Reply(status=200, body=history_masks_for(env, call.arguments))
    if call.operation == "sizing":
        from .sizing_status import read_sizing

        number = call.arguments["product"]
        if type(number) is not int:
            raise ValueError("The operation needs a product number.")
        return Reply(status=200, body=read_sizing(env, number))
    if call.operation == "admission_masks":
        if not can_operate(env):
            return Reply(status=403, body={"error": "An operator is required to check an admission."})
        return Reply(status=200, body=masks_for_admission(env, call.arguments))
    return gate_operation(env, call)


def operation_app(registry: Registry, *, private_settings: bool = False) -> web.Application:
    async def handle(incoming: web.Request) -> web.Response:
        try:
            call = Call.model_validate_json(await incoming.read())
        except ValidationError:
            return web.Response(status=400)
        if private_settings != (call.operation in WORKER_OPERATIONS):
            return web.Response(status=403)
        answer = await asyncio.to_thread(perform, registry, call)
        return web.Response(body=answer.model_dump_json(), content_type="application/json")

    async def health(_incoming: web.Request) -> web.Response:
        return web.Response(text="ready")

    application = web.Application()
    application.router.add_post("/", handle)
    application.router.add_get("/health", health)
    return application


def serve_operations(registry: Registry) -> None:
    os.umask(0o077)
    SOCKET.unlink(missing_ok=True)
    web.run_app(operation_app(registry), path=str(SOCKET), access_log=None, print=None)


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
            log.warning("The worker could not start its private socket. Retrying.")
            stopped.wait(15)
