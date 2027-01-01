from base64 import b64decode
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.exceptions import UserError
from odoo.tests import HttpCase

from .. import seat_files, seat_pictures, session_line
from ..requests import records
from ..session_line import SessionLine
from .test_decisions import TestDecisions
from .test_session_line import SessionLineCase, director, person

PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def uploaded(user: models.BaseModel, content: bytes = PNG, name: str = "picture.png") -> Any:  # noqa: ANN401
    values = {"name": name, "raw": content, "res_model": "mail.compose.message", "res_id": 0}
    return user.env["ir.attachment"].with_user(user).sudo().create([values])


def sends(line: Any, user: models.BaseModel, body: str, *files: Any) -> models.BaseModel:  # noqa: ANN401
    with TestDecisions._session(user.ids[0]):  # pyright: ignore[reportPrivateUsage]
        return line.chat_id.with_user(user).message_post(
            body=body, message_type="comment", attachment_ids=[each.id for each in files]
        )


class TestPicturesInTheChat(SessionLineCase):
    def test_a_picture_shows_in_the_chat_and_the_session_hears_where_to_fetch_it(self) -> None:
        one, two = uploaded(self.director), uploaded(self.director)
        message = sends(self.line, self.director, "Look at the corner", one, two)
        self.assertEqual(message["attachment_ids"], one | two)
        told = "\n\n".join(["Look at the corner", *(session_line.PICTURE.format(each.id) for each in (one, two))])
        self.assertEqual(self._next(), told)
        self._answers()
        sends(self.line, self.director, "", uploaded(self.director))
        self.assertTrue(str(self._next()).startswith("[A picture in Launchplane's chat: chat-"))

    def test_what_is_no_picture_too_large_or_somebody_elses_is_refused(self) -> None:
        with patch.object(seat_files, "LARGEST", len(PNG)), patch.object(session_line, "LARGEST", len(PNG)):
            for file in (
                uploaded(self.director, SVG, "picture.svg"),
                uploaded(self.director, SVG),
                uploaded(self.director, b"%PDF-1.7 invented"),
                uploaded(self.director, PNG + b"more"),
                uploaded(self.seat),
            ):
                with self.subTest(size=file.file_size), TestCase.assertRaises(self, UserError):
                    sends(self.line, self.director, "Look", file)
        self.assertIsNone(self._next())

    def _ago(self, message: Any) -> None:  # noqa: ANN401
        message["date"] = session_line.now() - seat_pictures.KEPT_FOR - timedelta(hours=1)

    def test_old_pictures_go_and_their_words_stay_also_once_the_chat_is_off(self) -> None:
        old, new, shared = (uploaded(self.director) for _ in range(3))
        self._ago(sends(self.line, self.director, "Long ago", old))
        self._ago(sends(self.line, self.director, "Also long ago", shared))
        sends(self.line, self.director, "Just now", new)["attachment_ids"] |= shared
        chat, lines = self.line.chat_id, records(self.env, SessionLine)
        self.line.unlink()
        lines._delete_old_pictures()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertEqual((old | new | shared).exists(), new | shared)
        self.assertIn("Long ago", str([message.body for message in chat.message_ids]))

    def test_files_that_never_went_to_a_seat_are_never_deleted(self) -> None:
        chat = self.line.chat_id
        self.line.unlink()
        file = uploaded(self.director, b"%PDF-1.7 invented", "paper.pdf")
        self._ago(chat.with_user(self.director).message_post(body="Before", message_type="comment", attachment_ids=file.ids))
        self.line = records(self.env, SessionLine)._open_for(self.seat)  # pyright: ignore[reportPrivateUsage]
        self.line._delete_old_pictures()
        self.assertTrue(file.exists())
        with TestCase.assertRaises(self, UserError):
            sends(self.line, self.director, "Again", file)


class TestSeatFiles(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.seats = [person(self.env, name, "launchplane.group_agent") for name in ("one", "two")]
        self.lines: list[Any] = [records(self.env, SessionLine)._open_for(seat) for seat in self.seats]  # pyright: ignore[reportPrivateUsage]
        until = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        keys: Any = self.env["res.users.apikeys"]
        self.keys = [keys.with_user(seat)._generate("launchplane", "invented", until) for seat in self.seats]

    def _asks(self, name: str, key: int = 0) -> Any:  # noqa: ANN401
        self.env.flush_all()
        return self.url_open(f"/seat-files/{name}", headers={"Authorization": f"Bearer {self.keys[key]}"})  # pyright: ignore[reportUnknownMemberType]

    def test_a_seat_fetches_a_picture_sent_to_it_and_no_other_seat_does(self) -> None:
        picture = uploaded(self.director)
        sends(self.lines[0], self.director, "Look", picture)
        found = self._asks(f"chat-{picture.id}")
        self.assertEqual((found.status_code, found.content, found.headers["Content-Type"]), (200, PNG, "image/png"))
        self.assertTrue(found.headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual((found.headers["X-Content-Type-Options"], found.headers["Cache-Control"]), ("nosniff", "no-store"))
        sent = self.lines[0].chat_id.message_ids[0]
        sent["date"] -= seat_pictures.KEPT_FOR + timedelta(hours=1)
        self.assertEqual(self._asks(f"chat-{picture.id}").status_code, 404)
        sent["date"] += seat_pictures.KEPT_FOR + timedelta(hours=1)
        refused, missing = self._asks(f"chat-{picture.id}", key=1), self._asks("chat-999999999")
        self.assertEqual((refused.status_code, refused.content), (404, missing.content))

    def test_nothing_but_a_picture_of_that_chat_is_served(self) -> None:
        loose = uploaded(self.director)
        mine: Any = self.env["discuss.channel"].with_user(self.director)
        elsewhere = uploaded(self.director)
        mine._get_or_create_chat([person(self.env, "friend", "base.group_user")["partner_id"].id]).message_post(
            body="Private", message_type="comment", attachment_ids=elsewhere.ids
        )
        for name in (
            f"chat-{loose.id}",
            f"chat-{elsewhere.id}",
            "chat-",
            "chat",
            "chat-1e3",
            "chat--1",
            "chat-9999999999999",
            "other-1",
        ):
            with self.subTest(name=name):
                self.assertEqual(self._asks(name).status_code, 404)
        sent = uploaded(self.director)
        sends(self.lines[0], self.director, "Look", sent)
        sent.raw = SVG
        self.assertEqual(self._asks(f"chat-{sent.id}").status_code, 415)
        self.assertEqual(self.url_open(f"/seat-files/chat-{sent.id}").status_code, 401)  # pyright: ignore[reportUnknownMemberType]
