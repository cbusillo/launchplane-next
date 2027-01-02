from collections.abc import Callable
from datetime import timedelta
from http import HTTPStatus
from typing import Any, Final, cast

from odoo import api, http
from odoo.exceptions import UserError
from odoo.tools.mimetypes import guess_mimetype

from .controllers import RoutedRequest, bearer_get, json_response
from .people import has_only_a_key

LARGEST: Final = 10 * 1024 * 1024
# A screenshot can show a secret, and nothing here can check a picture for one. A seat fetches it within minutes.
KEPT_FOR: Final = timedelta(days=30)
# An SVG can carry a script, so it's no picture here.
PICTURES: Final = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
ONLY_PICTURES: Final = "Only pictures can reach the session: PNG, JPEG, WebP or GIF, up to 10 MB."

# Each source gets the seat's environment and what its name says after the first dash. It gives the bytes, or nothing when the
# seat may not have them or they don't exist. Reading one byte past LARGEST is enough.
type Source = Callable[[api.Environment, str], bytes | None]
SOURCES: Final[dict[str, Source]] = {}


def source_of_seat_files(kind: str) -> Callable[[Source], Source]:
    def register(source: Source) -> Source:
        SOURCES[kind] = source
        return source

    return register


def is_a_picture(content: bytes) -> bool:
    return len(content) <= LARGEST and guess_mimetype(content) in PICTURES


# What the Director has just uploaded himself for one message, so nothing that also stands elsewhere.
def just_uploaded(env: api.Environment, numbers: object) -> list[int]:
    sent = cast(list[int], numbers or [])
    found: Any = env["ir.attachment"].sudo().browse(sent).exists()
    are_his = all(
        each.create_uid.id == env.uid and not each.res_id and each.file_size <= LARGEST and is_a_picture(bytes(each.raw))
        for each in found
    )
    if len(found) != len(sent) or not are_his:
        # noinspection PyProtectedMember
        raise UserError(env._(ONLY_PICTURES))  # pyright: ignore[reportUnknownMemberType]
    return found.ids


class SeatFiles(http.Controller):
    @bearer_get("/seat-files/<name>")
    def seat_file(self, name: str) -> http.Response:
        env = cast(RoutedRequest, cast(object, http.request)).env
        kind, _dash, rest = name.partition("-")
        source = SOURCES.get(kind)
        content = source(env, rest) if source and rest and has_only_a_key(env) else None
        if not content:
            return json_response({"error": "There is no such file for this seat."}, HTTPStatus.NOT_FOUND)
        if not is_a_picture(content):
            return json_response({"error": ONLY_PICTURES}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        kept_as = guess_mimetype(content)
        headers = [
            ("Content-Disposition", f'attachment; filename="{name}.{PICTURES[kept_as]}"'),
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "no-store"),
        ]
        return http.Response(content, content_type=kept_as, headers=headers)
