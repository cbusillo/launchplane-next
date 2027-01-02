from datetime import timedelta
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.tests import HttpCase

from .. import session_line, session_pictures
from ..requests import records
from ..session_line import SessionLine, words_typed_in
from ..session_pictures import SessionPicture
from .test_decisions import invented_token
from .test_own_sessions import begun, hello
from .test_seat_files import PNG, SVG
from .test_seats import api_key
from .test_session_line import SessionLineCase, director, person


class PictureCase(SessionLineCase):
    def _names(self, name: str | None = "p-1", file: str = "/tmp/trial/door.png", caption: str = "The new door", **more: Any) -> Any:  # noqa: ANN401, S108
        self._hears("picture", picture=name, file_name=file, message=caption, **more)
        return records(self.env, SessionPicture).sudo().search([("line_id", "=", self.line.id)], order="id desc", limit=1)

    def _newest(self) -> Any:  # noqa: ANN401
        return self.line.chat_id.message_ids[0]

    def _he_asks(self) -> None:
        self._hears("user_message", message="Show me the door", typed_by="human")

    def _update_begins(self) -> None:
        self._hears("user_message", message="A job is done", typed_by="other")


class TestPicturesFromASession(PictureCase):
    def test_a_picture_shows_where_it_was_sent_and_says_that_it_is_missing_until_it_came(self) -> None:
        self._he_asks()
        picture = self._names()
        message = self._newest()
        self.assertEqual((words_typed_in(message.body), message.author_id), ("The new door", self.seat["partner_id"]))
        self.assertEqual(message._session_pictures(), [{"file": "door.png", "caption": "", "stands": "missing"}])
        self._hears("turn_complete", assistant_message="There it is.")
        self.assertEqual(picture.take(PNG), 200)
        self.assertEqual((bytes(message.attachment_ids.raw), message.attachment_ids.name), (PNG, "door.png"))
        self.assertEqual(message._session_pictures()[0]["stands"], "here")
        self.assertEqual(picture.take(PNG + b"again"), 200)
        self.assertEqual((len(message.attachment_ids), bytes(message.attachment_ids.raw)), (1, PNG))

    def test_in_an_update_it_belongs_to_what_ends_that_turn(self) -> None:
        self._hears("user_message", message="Go", typed_by="human")
        self._hears("turn_complete", assistant_message="I start.")
        self._update_begins()
        self._hears("turn_complete", assistant_message="First news, as promised.")
        self._update_begins()
        before = self._newest()
        early, late = self._names("early"), self._names("late", caption="From behind")
        self.assertEqual((early.take(PNG), self._newest()), (200, before))
        self._hears("turn_complete", assistant_message="**The door is painted.**")
        update = self._newest()
        self.assertIn("lp_update", update.body)
        self.assertEqual([each["stands"] for each in update._session_pictures()], ["here", "missing"])
        self.assertEqual(late.take(PNG), 200)
        self.assertEqual(len(update.attachment_ids), 2)
        chat: Any = self.line.chat_id.with_user(self.director)
        with patch.object(type(chat), "_seat_for_the_director", return_value=self.line):
            shown = chat.read_seat_update(update.id)
        for part in ("The door is painted.", "The new door", "From behind", f"/web/image/{early.attachment_id.id}"):
            self.assertIn(part, shown)

    def test_what_no_turn_ends_with_words_still_shows(self) -> None:
        for ends in ("turn_complete", "session_end"):
            with self.subTest(ends):
                self._update_begins()
                picture = self._names(ends)
                self._hears(ends)
                self.assertEqual(picture.message_id, self._newest())
                self.assertEqual(words_typed_in(self._newest().body), "The new door")

    def test_what_he_pasted_stands_at_his_own_line_which_stays_as_he_typed_it(self) -> None:
        self._hears("user_message", message="Look at [Image #1]", typed_by="human")
        line = self._newest()
        body = line.body
        picture = self._names("paste", "Image #1", "", typed_by="human")
        self.assertEqual((self._newest(), picture.message_id), (line, line))
        picture.take(PNG)
        self.assertEqual((line.body, len(line.attachment_ids)), (body, 1))

    def test_only_a_picture_is_taken_and_only_while_it_is_new(self) -> None:
        self._he_asks()
        picture = self._names()
        for content in (SVG, b"<html><script>alert(1)</script></html>", b"%PDF-1.7 invented", b""):
            with self.subTest(content[:5]):
                self.assertEqual(picture.take(content), 415)
        self.env.cr.execute("UPDATE launchplane_session_picture SET create_date = create_date - interval '11 minutes'")  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(picture.take(PNG), 404)
        self.assertEqual(self._newest()._session_pictures()[0]["stands"], "missing")

    def test_a_file_that_is_no_picture_shows_its_name_only(self) -> None:
        self._he_asks()
        self._names(None, "/Users/someone/plans/report.pdf", "")
        self.assertEqual(words_typed_in(self._newest().body), "report.pdf")
        self.assertEqual(self._newest()._session_pictures(), [{"file": "report.pdf", "caption": "", "stands": "not_a_picture"}])
        self.assertNotIn("/Users/someone", str(self._newest().body))

    def test_a_secret_in_the_words_is_left_out_and_a_repeat_shows_nothing_twice(self) -> None:
        self._he_asks()
        self._names(caption=f"Authorization: Bearer {invented_token(42)}")
        self.assertNotIn("Bearer", str(self._newest().body))
        count = len(self.line.chat_id.message_ids)
        self._names()
        self.assertEqual(len(self.line.chat_id.message_ids), count)

    def test_a_session_an_agent_started_shows_none(self) -> None:
        self.line["is_an_agents_trial"] = True
        self.assertFalse(self._names())

    def test_after_thirty_days_the_picture_goes_and_its_words_stay(self) -> None:
        self._he_asks()
        picture = self._names()
        picture.take(PNG)
        message, file = self._newest(), picture.attachment_id
        picture._delete_old_ones()
        self.assertTrue(file.exists())
        self.env.cr.execute("UPDATE launchplane_session_picture SET create_date = create_date - interval '31 days'")  # pyright: ignore[reportUnknownMemberType]
        self.env.invalidate_all()
        picture._delete_old_ones()
        self.assertFalse(file.exists() or picture.exists())
        self.assertIn("The new door", message.body)


class TestThePicturesAddress(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.own = person(self.env, "own", "launchplane.group_own_sessions")
        self.seat = person(self.env, "seat", "launchplane.group_agent")
        self.mine, self.other = (begun(self.own, name) for name in ("mine", "other"))
        lines: Any = records(self.env, SessionLine)
        self.seats = lines._open_for(self.seat)
        self.seats._begin(hello("seats"), "now")
        for line, session in ((self.mine, "mine"), (self.other, "other"), (self.seats, "seats")):
            here: dict[str, Any] = {"session_id": session, "session_epoch": "one"}
            line._hear(session_line.Event(type="user_message", message="Show me", typed_by="human", **here), "now")
            line._hear(session_line.Event(type="picture", picture=f"of-{session}", file_name="a.png", **here), "now")
        self.keys = {user["login"]: f"Bearer {api_key(user)}" for user in (self.own, self.seat)}

    def _hands_over(self, address: str, user: models.BaseModel | None, content: bytes = PNG) -> int:
        self.env.flush_all()
        headers = {"Authorization": self.keys[user["login"]]} if user else {}
        return self.url_open(f"/session-pictures/{address}", data=content, headers=headers).status_code  # pyright: ignore[reportUnknownMemberType]

    def test_a_key_adds_only_what_its_own_chat_has_just_announced(self) -> None:
        for address, user, status in (
            ("mine/of-mine", None, 401),
            ("mine/of-mine", self.seat, 404),
            ("seats/of-seats", self.own, 404),
            ("mine/of-other", self.own, 404),
            ("mine/made-up", self.own, 404),
            ("gone/of-mine", self.own, 404),
            ("mine/of-mine", self.own, 200),
            ("seats/of-seats", self.seat, 200),
        ):
            with self.subTest(address=address, user=user and user["login"]):
                self.assertEqual(self._hands_over(address, user), status)
        self.env.invalidate_all()
        for line, count in ((self.mine, 1), (self.other, 0), (self.seats, 1)):
            self.assertEqual(len(line.chat_id.message_ids.attachment_ids), count)

    def test_it_takes_no_more_than_the_largest_picture_and_nothing_once_the_session_is_gone(self) -> None:
        self.assertEqual(self._hands_over("mine/of-mine", self.own, PNG + b"0" * session_pictures.LARGEST), 413)
        self.assertEqual(self._hands_over("mine/of-mine", self.own, SVG), 415)
        self.mine["heard_at"] = session_line.now() - session_line.AWAY_AFTER - timedelta(seconds=1)
        self.assertEqual(self._hands_over("mine/of-mine", self.own), 404)

    def test_nobody_but_the_director_can_open_it(self) -> None:
        self.assertEqual(self._hands_over("mine/of-mine", self.own), 200)
        self.env.invalidate_all()
        file = self.mine.chat_id.message_ids.attachment_ids
        self.assertEqual(len(file), 1)
        other = person(self.env, "guest", "base.group_user")
        self.assertTrue(file.with_user(self.director).has_access("read"))
        self.assertFalse(file.with_user(other).has_access("read"))
        self.assertEqual(self.url_open(f"/web/image/{file.id}").headers["Content-Type"], "image/png")  # pyright: ignore[reportUnknownMemberType]
        self.assertNotEqual(self.url_open(f"/web/image/{file.id}").content, PNG)  # pyright: ignore[reportUnknownMemberType]
        with TestCase.assertRaises(self, Exception):
            self.env["launchplane.session.picture"].with_user(other).search([])
