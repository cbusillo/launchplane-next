import logging
import os
from contextlib import closing
from http import HTTPStatus
from typing import cast

from docker.errors import DockerException
from odoo import http, models
from odoo.http import request
from werkzeug.exceptions import HTTPException, ServiceUnavailable
from werkzeug.wrappers import Request

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.host_secrets import HostSecrets
from launchplane.secret_boundary import clean_logs, cleaned_body

process_secrets = HostSecrets()
log = logging.getLogger(__name__)


def container_host() -> ContainerHost:
    return ContainerHost.from_environment(secrets=process_secrets)


def read_secrets() -> None:
    if os.environ.get("LAUNCHPLANE_CONTAINER_HOST"):
        host = container_host()
        with closing(host.client):
            host.read_secrets()


def install() -> None:
    process_secrets.note(os.environ.get(name, "") for name in ("PGPASSWORD", "LAUNCHPLANE_REGISTRY_PASSWORD"))
    clean_logs(process_secrets)
    try:
        read_secrets()
    except ContainerHostError, DockerException, OSError:
        log.warning("Lane secrets could not be read during startup. Launchplane will check scratch again before serving lane data.")


def launchplane_model() -> str | None:
    params = cast(dict[str, object], request.params)  # pyright: ignore[reportUnknownMemberType]
    name = (params or {}).get("model")
    return name if isinstance(name, str) and name.startswith("launchplane.") else None


def clean_rpc_response(response: http.Response) -> None:
    media_type = response.headers.get("Content-Type", "")  # pyright: ignore[reportUnknownMemberType]
    secrets = process_secrets.secrets_seen()
    if media_type.startswith("application/json") and secrets:
        response.set_data(cleaned_body(response.get_data(), media_type, secrets))  # pyright: ignore[reportUnknownMemberType]


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    @classmethod
    def _post_dispatch(cls, response: http.Response) -> None:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        super()._post_dispatch(response)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        model = launchplane_model()
        if model in {"launchplane.request", "launchplane.attempt", "launchplane.event"}:
            try:
                read_secrets()
            except ContainerHostError, DockerException, OSError:
                raise ServiceUnavailable("Launchplane cannot safely read request history. Try again when scratch answers.") from None
        if model:
            clean_rpc_response(response)

    @classmethod
    def _handle_error(cls, exception: Exception) -> http.Response | HTTPException:
        # noinspection PyUnnecessaryCast
        incoming = cast(Request, request.httprequest)  # pyright: ignore[reportUnknownMemberType]
        if incoming.path.lstrip("/").partition("/")[0] in {"lanes", "launchplane", "requests", "running"}:
            status = getattr(exception, "code", None) or getattr(exception, "http_status", HTTPStatus.INTERNAL_SERVER_ERROR)
            return request.make_json_response(  # pyright: ignore[reportUnknownMemberType]
                {"error": "Launchplane could not complete this request."}, status=status, headers=[("Cache-Control", "no-store")]
            )
        # noinspection PyProtectedMember,PyUnresolvedReferences
        response = super()._handle_error(exception)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(response, http.Response) and launchplane_model():
            clean_rpc_response(response)
        return response  # pyright: ignore[reportUnknownVariableType]
