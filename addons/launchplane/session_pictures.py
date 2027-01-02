from collections.abc import Callable
from datetime import timedelta
from http import HTTPStatus
from pathlib import PurePath
from typing import Any, Final

from markupsafe import Markup
from odoo import api, fields, http, models

from .controllers import bearer_file, current, json_response
from .people import has_only_a_key
from .requests import records
from .seat_files import LARGEST, ONLY_PICTURES, is_a_picture
from .seat_pictures import KEPT_FOR
from .seat_updates import OTHER, TIMER
from .session_line import FINISHED, Event, now, without_secrets
from .session_socket import line_of

ARRIVES_WITHIN: Final = timedelta(minutes=10)
LONGEST_FILE_NAME: Final = 120
LONGEST_CAPTION: Final = 2_000
# More than these stand by themselves, so no update grows without end.
MOST_IN_ONE_UPDATE: Final = 20
SENT = Markup('<div class="lp_sent" style="white-space: pre-wrap">%s</div>')


# The session names each file in the conversation, where it was sent. A picture itself follows by its own address, so one that
# never comes holds nothing up, and the chat says that it's missing.
class SessionPicture(models.Model):
    _name = "launchplane.session.picture"
    _description = "A file that a session sent the Director or that he pasted in its terminal"

    # It outlives its chat and its message, because the picture still has to go after thirty days.
    line_id = fields.Many2one("launchplane.session.line", ondelete="set null", index=True)
    session = fields.Char(required=True, help="The session that named it. A seat's next one has nothing to do with it.")
    message_id = fields.Many2one("mail.message", ondelete="set null", index=True, help="Empty until the turn it belongs to ends.")
    is_shown = fields.Boolean()
    name = fields.Char(help="The client's own name for it. Empty for a file that is no picture.")
    file_name = fields.Char(required=True)
    caption = fields.Text(help="Until it stands in the message.")
    attachment_id = fields.Many2one("ir.attachment", ondelete="set null")

    _one_for_each_name = models.UniqueIndex("(line_id, session, name)")

    @api.private
    def as_shown(self) -> dict[str, object]:
        stands = "here" if self["attachment_id"] else "missing" if self.name else "not_a_picture"
        return {"file": self.file_name, "stands": stands}

    @api.private
    def show_with(self, message: models.BaseModel) -> None:
        self.write({"message_id": message.ids[0], "is_shown": True})
        chat: Any = self["line_id"]["chat_id"]
        here = self["attachment_id"]
        here.write({"res_model": "discuss.channel", "res_id": chat.id})
        message.sudo().write({"attachment_ids": [fields.Command.link(number) for number in here.ids]})
        # An open page hears of it this way.
        chat._message_update_content(message, body=None, attachment_ids=message["attachment_ids"].ids, strict=False)

    @api.private
    def take(self, content: bytes) -> HTTPStatus:
        self.env.cr.execute("SELECT id FROM launchplane_session_picture WHERE id = %s FOR UPDATE", self.ids)  # pyright: ignore[reportUnknownMemberType]
        self.invalidate_recordset()
        if self["attachment_id"]:
            return HTTPStatus.OK
        if self["create_date"] < now() - ARRIVES_WITHIN:
            return HTTPStatus.NOT_FOUND
        if not is_a_picture(content):
            return HTTPStatus.UNSUPPORTED_MEDIA_TYPE
        self["attachment_id"] = self.env["ir.attachment"].create([{"name": self.file_name, "raw": content}])
        if message := self["message_id"]:
            self.show_with(message)
            self["line_id"]._tell_the_card()
        return HTTPStatus.OK

    @api.autovacuum
    def _delete_old_ones(self) -> None:
        old: Any = self.sudo().search([("create_date", "<", now() - KEPT_FOR)], limit=1_000)
        old.attachment_id.unlink()
        old.unlink()


class SessionWithPictures(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    def _pictures(self, *also: tuple[str, str, object]) -> Any:  # noqa: ANN401
        return records(self.env, SessionPicture).sudo().search([("line_id", "=", self.ids[0]), *also], order="id")

    def _waiting(self) -> Any:  # noqa: ANN401
        return self._pictures(("is_shown", "=", False))

    # What a session left behind when it vanished shows before the next one begins.
    def _begin(self, hello: Event, connection: str) -> bool:
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins and (left := self._pictures(("is_shown", "=", False), ("session", "!=", hello.session_id))):
            self._show_by_themselves(left)
        return begins

    def _brings_pictures(self) -> bool:
        return bool(self._waiting())

    def _copy(self, event: Event) -> None:
        if event.type == "picture":
            if event.file_name and not self["is_an_agents_trial"]:
                self._take_note_of(event, event.file_name)
            return
        before = self["chat_id"]["message_ids"][:1].id or 0
        parent: Any = super()
        parent._copy(event)
        if event.type == "turn_complete":
            self._show_what_waited(before)

    def _hear(self, event: Event, connection: str) -> bool:
        parent: Any = super()
        heard = bool(parent._hear(event, connection))
        if heard and event.type == "session_end" and not self["session"] and (left := self._waiting()):
            self._show_by_themselves(left)
        return heard

    def _take_note_of(self, event: Event, path: str) -> None:
        here: Any = self
        here._wait_for_a_turn()
        if event.picture and self._pictures(("session", "=", event.session_id), ("name", "=", event.picture)):
            return
        file_name = without_secrets(PurePath(path).name)[:LONGEST_FILE_NAME]
        caption = without_secrets(event.message or "")
        caption = caption if len(caption) <= LONGEST_CAPTION else f"{caption[:LONGEST_CAPTION]}…"
        new = {"line_id": self.ids[0], "session": event.session_id, "name": event.picture, "file_name": file_name}
        pictures = records(self.env, SessionPicture).sudo()
        if event.typed_by == "human":
            pictures.create([new]).show_with(self._line_just_typed() or self._say(caption or file_name, here._director()))
        elif here._who_started_it() in (OTHER, TIMER) and len(self._waiting()) < MOST_IN_ONE_UPDATE:
            # It belongs to the update that ends this turn.
            pictures.create([new | {"caption": caption}])
        else:
            pictures.create([new]).show_with(self._say(caption or file_name, self["seat_id"]))

    # Only when nothing stands below it. Otherwise he pasted a picture without a word, and his last line is an older one.
    def _line_just_typed(self) -> models.BaseModel:
        newest = self["chat_id"]["message_ids"][:1]
        return newest if str(newest["body"]).startswith('<span class="lp_typed"') else newest.browse()

    def _say(self, text: str, who: models.BaseModel) -> models.BaseModel:
        return self["chat_id"]._post_from_session(who, SENT % text, is_new=who == self["seat_id"])

    def _show_by_themselves(self, left: Any) -> None:  # noqa: ANN401
        words = "\n".join(str(picture.caption or picture.file_name) for picture in left)
        left.show_with(self._say(words, self["seat_id"]))

    def _show_what_waited(self, before: int) -> None:
        here: Any = self
        here._wait_for_a_turn()
        if not (waiting := self._waiting()):
            return
        finished: Any = [*here._in_the_chat(self["seat_id"]), ("id", ">", before), ("body", "=like", f"{FINISHED}%")]
        if not (message := self.env["mail.message"].sudo().search(finished, order="id desc", limit=1)):
            self._show_by_themselves(waiting)
            return
        captions = [SENT % picture.caption for picture in waiting if picture.caption]
        message["body"] = Markup("").join([message["body"], *captions])
        waiting.show_with(message)


class MessageWithPictures(models.Model):
    _inherit = "mail.message"

    def _session_pictures(self) -> list[dict[str, object]]:
        found: Any = records(self.env, SessionPicture).sudo().search([("message_id", "in", self.ids)], order="id")
        return [picture.as_shown() for picture in found]

    def _store_message_fields(self, res: Any, **kwargs: object) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_message_fields(res, **kwargs)
        found: Any = records(self.env, SessionPicture).sudo().search([("message_id", "in", self.ids)])
        with_pictures = set(found.message_id.ids)

        def has_some(message: Any) -> bool:  # noqa: ANN401
            return message.id in with_pictures

        def pictures_of(message: Any) -> list[dict[str, object]]:  # noqa: ANN401
            return message._session_pictures()

        res.attr("session_pictures", pictures_of, predicate=has_some)


class ChatWithPictures(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _store_message_update_extra_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_message_update_extra_fields(res)
        if self._line():  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            pictures: Callable[[Any], Any] = lambda message: message._session_pictures()  # noqa: E731
            res.attr("session_pictures", pictures)

    # The card shows an update without Odoo's own list of attachments.
    def read_seat_update(self, message: int) -> str:
        parent: Any = super()
        body = str(parent.read_seat_update(message))
        found: Any = records(self.env, SessionPicture).sudo().search([("message_id", "=", message)], order="id") if body else []
        return body + "".join(str(_drawn(picture)) for picture in found)


def _drawn(picture: Any) -> Markup:  # noqa: ANN401
    if picture.attachment_id:
        image = Markup('<img class="d-block img-fluid rounded mt-2" loading="lazy" src="/web/image/%s" alt="%s"/>')
        return image % (picture.attachment_id.id, picture.file_name)
    return Markup('<div class="mt-2 small text-muted">%s</div>') % f"{picture.file_name} isn't here. Open it in the terminal."


class SessionPictures(http.Controller):
    @bearer_file("/session-pictures/<session>/<name>", max_content_length=LARGEST)  # pyright: ignore[reportCallIssue, reportUntypedFunctionDecorator]
    def take(self, session: str, name: str) -> http.Response:
        env = current.env
        line: Any = line_of(env, session) if has_only_a_key(env) else None
        picture = (
            line._pictures(("session", "=", session), ("name", "=", name)) if line and line._session_here() == session else None
        )
        status = picture.take(current.httprequest.get_data()) if picture else HTTPStatus.NOT_FOUND
        if status == HTTPStatus.OK:
            return json_response({"shown": True})
        refused = ONLY_PICTURES if status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE else "This conversation waits for no such picture."
        return json_response({"error": refused}, status)
