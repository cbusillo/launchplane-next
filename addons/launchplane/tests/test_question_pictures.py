from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import TestCase

from odoo import models
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase

from ..decisions import Decision, Question, Turn
from ..question_pictures import PICTURE
from ..requests import records
from ..seat_files import KEPT_FOR
from ..session_line import SessionLine
from .test_decisions import TestDecisions
from .test_seat_files import PNG, SVG, uploaded
from .test_session_line import SessionLineCase, director, person


class TestQuestionPictures(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = director(self.env)
        self.seat, self.other = (person(self.env, name, "launchplane.group_agent") for name in ("asks", "reads"))
        values = TestDecisions._question_values()  # pyright: ignore[reportPrivateUsage]
        self.question: Any = records(self.env, Question).with_user(self.seat).create(values)

    def _presses(self, action: str, *args: object) -> None:
        reviewed = self.question.with_user(self.director)
        reviewed.invalidate_recordset()
        seen = {"current_id": reviewed.current_id.id, "reading_id": reviewed.reading_id.id}
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            getattr(reviewed.with_context(**seen), action)(*args)

    def _sends(self, words: str, *pictures: Any) -> models.BaseModel:  # noqa: ANN401
        self._presses("action_write_back", words, [each.id for each in pictures])
        return self.question.sudo().message_ids[0]

    def _name(self, picture: Any) -> str:  # noqa: ANN401
        return f"question-{self.question.id}-{picture.id}"

    def _asks_for(self, name: str, seat: models.BaseModel | None = None) -> Any:  # noqa: ANN401
        keys: Any = self.env["res.users.apikeys"].with_user(seat or self.seat)
        key = keys._generate("launchplane", "invented", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1))
        self.env.flush_all()
        return self.url_open(f"/seat-files/{name}", headers={"Authorization": f"Bearer {key}"})  # pyright: ignore[reportUnknownMemberType]

    def _last_line(self) -> dict[str, Any]:
        self.question.invalidate_recordset()
        return self.question.with_user(self.seat).lines[-1]

    def test_a_picture_stands_on_the_question_and_its_seat_gets_it_by_name(self) -> None:
        line: Any = records(self.env, SessionLine)._open_for(self.seat)  # pyright: ignore[reportPrivateUsage]
        one, two = uploaded(self.director), uploaded(self.director)
        message = self._sends("This corner", one, two)
        self.assertEqual(message["attachment_ids"], one | two)
        named = [PICTURE.format(self._name(each)) for each in message["attachment_ids"]]
        told = "\n\n".join(["This corner", "\n".join(named)])
        self.assertEqual(self._last_line()["text"], told)
        waiting = self.env["launchplane.session.message"].sudo().search([("line_id", "=", line.id)])
        self.assertEqual(waiting["text"], f"Q{self.question.id}, not an answer yet: {told}")
        shown = str(self.question.with_user(self.director).conversation)
        self.assertTrue(all(f'src="/web/image/{each.id}/' in shown for each in (one, two)))
        found = self._asks_for(self._name(one))
        self.assertEqual((found.status_code, found.content, found.headers["Content-Type"]), (200, PNG, "image/png"))

    def test_a_picture_alone_is_enough_and_nothing_at_all_is_not(self) -> None:
        picture = uploaded(self.director)
        message = self._sends("", picture)
        self.assertIn(self._name(picture), self._last_line()["text"])
        self.assertTrue(records(self.env, Turn).sudo().search([("entry", "=", str(message.ids[0]))]).text)
        with TestCase.assertRaises(self, UserError):
            self._sends(" ")

    def test_only_the_directors_own_fresh_pictures_are_taken(self) -> None:
        used = uploaded(self.director)
        self._sends("Once", used)
        for file in (uploaded(self.director, SVG, "picture.svg"), uploaded(self.director, b"%PDF-1.7"), uploaded(self.seat), used):
            with self.subTest(file=file.name), TestCase.assertRaises(self, UserError):
                self._sends("Look", file)
        with TestCase.assertRaises(self, AccessError), TestDecisions._session(self.seat.ids[0]):  # pyright: ignore[reportPrivateUsage]
            self.question.message_post(body="Look", message_type="comment", attachment_ids=uploaded(self.seat).ids)

    def test_no_picture_from_elsewhere_can_be_asked_for(self) -> None:
        picture, loose = uploaded(self.director), uploaded(self.director)
        self._sends("This corner", picture)
        missing = self._asks_for("question-999999999-1").content
        beside = (f"question-{self.question.id + 1}-{picture.id}", f"chat-{picture.id}", "question-1", "question-")
        self.assertTrue(records(self.env, Question).with_user(self.other).search([("id", "=", self.question.id)]))
        refused = self._asks_for(self._name(picture), self.other)
        self.assertEqual((refused.status_code, refused.content), (404, missing), "Only the seat that asked gets it.")
        for name in (self._name(loose), *beside):
            with self.subTest(name=name):
                found = self._asks_for(name)
                self.assertEqual((found.status_code, found.content), (404, missing))

    def test_taking_an_answer_back_takes_its_picture_back_and_no_other(self) -> None:
        kept, answer = uploaded(self.director), uploaded(self.director)
        self._sends("Only a remark", kept)
        message = self._sends("Use this one", answer)
        words = records(self.env, Turn).sudo().search([("entry", "=", str(message.ids[0]))])
        proposal = {"question_id": self.question.id, "reading": "Use the one in the picture.", "turn_id": words.id}
        records(self.env, Decision).with_user(self.seat).create(proposal)
        self._presses("action_confirm_reading")
        self.assertEqual(self._asks_for(self._name(answer)).status_code, 200)
        self._presses("action_retract")
        self.assertEqual((kept | answer).exists(), kept)
        self.assertIn("went with the retracted answer", str(self.question.with_user(self.director).conversation))
        self.assertEqual(self._asks_for(self._name(answer)).status_code, 404)
        self.assertEqual(self._asks_for(self._name(kept)).status_code, 200)

    def test_a_picture_goes_after_thirty_days_and_the_question_says_so(self) -> None:
        old, alone, new = (uploaded(self.director) for _ in range(3))
        for words, picture in (("Long ago", old), ("", alone)):
            self._sends(words, picture)["date"] -= KEPT_FOR + timedelta(hours=1)
        self._sends("Just now", new)
        self.assertEqual(self._asks_for(self._name(old)).status_code, 404)
        records(self.env, SessionLine)._delete_old_pictures()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertEqual((old | alone | new).exists(), new)
        self.question.invalidate_recordset()
        said = [line["text"] for line in self.question.with_user(self.seat).lines]
        gone = "The picture that was here is gone after 30 days."
        self.assertEqual(said[:2], [f"Long ago\n\n{gone}", f"(A picture, without words)\n\n{gone}"])
        shown = str(self.question.with_user(self.director).conversation)
        self.assertEqual((shown.count(gone), shown.count("<img")), (2, 1))
        self.assertIn("Long ago", shown)
        self.assertEqual(self._asks_for(self._name(new)).status_code, 200)


class TestAPictureIsNoWord(SessionLineCase):
    def test_a_seat_can_not_close_a_question_with_a_picture_that_had_no_words(self) -> None:
        values = TestDecisions._question_values()  # pyright: ignore[reportPrivateUsage]
        question: Any = records(self.env, Question).with_user(self.seat).create(values)
        with TestDecisions._session(self.director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.with_user(self.director).action_write_back("", uploaded(self.director).ids)
        for words in ("(A picture, without words)", "picture"):
            with self.subTest(words=words), TestCase.assertRaises(self, UserError):
                closes = {"question_id": question.id, "reading": "Use it.", "words": words}
                records(self.env, Decision).with_user(self.seat).create([closes])
        self.assertFalse(question.current_id)
