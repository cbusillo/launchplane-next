import json
import re
import sys
from ast import literal_eval
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from random import SystemRandom
from runpy import run_path
from secrets import choice, token_hex
from shutil import rmtree
from string import ascii_letters, digits
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from typing import Any, LiteralString, cast
from unittest import TestCase
from unittest.mock import patch

from freezegun import freeze_time  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from lxml import etree
from markupsafe import Markup
from odoo import api, fields, models, sql_db
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import HttpCase, TransactionCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import SQL
from psycopg2 import errorcodes, errors
from werkzeug.datastructures import Headers

from launchplane.odoo import CURRENT_SCHEMA, DATABASE_SCAN, MODEL_CREDENTIALS, SCRUB_URLS, Odoo
from launchplane.record import CarriesASecret
from launchplane.secret_scan import CONFIG, GITLEAKS, LineCounter, SecretScanUnavailable, scan_fields

from .. import decisions
from ..brief import LIMITS, TEXTS
from ..requests import records

CHOICES: list[dict[str, str | bool]] = [
    {"label": "Use the short name", "outcome": "The bucket is renamed on Friday.", "recommended": True, "reason": "Testers use it."},
    {"label": "Keep both", "outcome": "Both names stay."},
]


def invented_token(length: int) -> str:
    return "".join(choice(ascii_letters + digits) for _ in range(length))


def invented_generic_key() -> str:
    random = SystemRandom()
    return "".join(
        digit + letter for _ in range(4) for digit, letter in zip(random.sample(digits, 6), random.sample("abcdef", 6), strict=True)
    )


def credential_samples() -> dict[str, tuple[str, str | None]]:
    host = "relay.westline-logistics.net"
    return {
        "integration.api_key": (f'api_key = "{invented_generic_key()}"', "generic-api-key"),
        "shopify_binding.access_token": ("shpat_" + token_hex(16), "shopify-access-token"),
        "ir_attachment.authorization": (f"Authorization: Bearer {invented_token(42)}", "http-bearer-token"),
        "external_source.connection": (
            f"postgres://stock_reader:{invented_token(34)}@sql.northline-logistics.net:5432/orders",
            "url-userinfo-password",
        ),
        "ir_actions_server.webhook_url": (f"https://{host}/webhooks/{invented_token(36)}", "webhook-secret-path"),
        "external_source.password_query": (f"https://{host}/session?password={invented_generic_key()}", "generic-api-key"),
        "external_source.token_query": (f"https://{host}/callback?access_token={invented_generic_key()}", "generic-api-key"),
        "website.slide_google_app_key": ("AI" + "za" + invented_token(35), "gcp-api-key"),
        "payment_provider.stripe_access_token": ("sk_" + "live_" + invented_token(32), "stripe-access-token"),
        "external_source.public_url": (f"https://{host}/status?limit=90&mode=compact", None),
    }


def plain(value: object) -> str:
    return " ".join(str(etree.HTML(str(value)).xpath("string()")).split())


def copy_sample(value: str, stream: LineCounter) -> None:
    stream.write((value + "\n").encode())


class TestDecisions(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = self._user("director", "base.group_user", "launchplane.group_director")
        self.agent = self._user("agent", "launchplane.group_agent")
        self.questions = records(self.env, decisions.Question).with_user(self.agent)
        self.decisions = records(self.env, decisions.Decision).with_user(self.agent)
        self.question = self.questions.create(self._question_values())

    @staticmethod
    def _question_values(**values: object) -> dict[str, object]:
        return {
            "subject": "Use the short name for the bucket?",
            "why": "Two names confuse the testers.",
            "choices": CHOICES,
            "senior": "Rename it, but keep the old name as an alias for a week so links still work.",
            "step": "41",
        } | values

    def _device(self, name: str = "ipad") -> models.BaseModel:
        parameters: Any = self.env["ir.config_parameter"].sudo()
        parameters.set_int("launchplane.production_admin", self.director.ids[0])
        device = {"partner_id": self.director["partner_id"].id, "endpoint": f"https://alerts.example/{name}", "keys": "{}"}
        return self.env["mail.push.device"].create([device])

    def _rings(self) -> list[dict[str, Any]]:
        return [json.loads(row["payload"]) for row in self.env["mail.push"].search([], order="id")]

    def test_a_question_is_withdrawn_only_once_the_seat_replied_to_what_the_director_wrote(self) -> None:
        self._press(self.question, "action_write_back", "Wait, which alias?")
        self.question.invalidate_recordset()
        with TestCase.assertRaises(self, UserError) as refused:
            self.question.withdraw("No longer needed.")
        self.assertIn("Reply to that", str(refused.exception))
        self._write(self.question, "The old name.", self.agent)
        self.question.withdraw("No longer needed.")
        self.assertEqual(self._waiting_on(self.question), "withdrawn")

    def _data(self, question: models.BaseModel) -> list[dict[str, Any]]:
        self.env.invalidate_all()
        [row] = question.with_user(self.agent).read(["lines"])
        return row["lines"]

    def test_a_seat_reads_a_questions_conversation_as_data(self) -> None:
        question = self.question
        self._write(question, "Here is <more>.", self.agent)
        self._write(question, "The short one,\nplease")
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", question.id)])
        reading = self.decisions.create({"question_id": question.id, "reading": "Use the short name.", "turn_id": words.id})
        self._press(question, "action_confirm_reading")
        question.invalidate_recordset()
        self._press(question, "action_choose", 1, changing=True)
        newest = question.with_user(self.director)["current_id"]
        lines = self._data(question)
        self.assertEqual(
            [(line["from"], line["kind"]) for line in lines],
            [
                ("seat", "message"),
                ("director", "message"),
                ("launchplane", "reading"),
                ("launchplane", "answer"),
                ("launchplane", "answer"),
            ],
        )
        self.assertEqual([line["text"] for line in lines[:2]], ["Here is <more>.", "The short one,\nplease"])
        self.assertEqual([line["id"] for line in lines], sorted(line["id"] for line in lines))
        self.assertEqual([(line["decision_id"], line["stands"]) for line in lines[3:]], [(reading.id, False), (newest.id, True)])
        self._press_seen(question, "action_retract")
        *_earlier, last = self._data(question)
        self.assertEqual(last["kind"], "retraction")
        self.assertFalse(any(line.get("stands") for line in self._data(question)))
        question.sudo()._log("Something new that Launchplane says.")  # pyright: ignore[reportPrivateUsage]
        question.withdraw("No longer needed.")
        self.assertEqual([line["kind"] for line in self._data(question)[-2:]], ["note", "withdrawal"])

    def test_an_answer_that_another_question_replaced_no_longer_stands_in_the_data(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        self.assertTrue(self._data(self.question)[-1]["stands"])
        self._press_seen(newer, "action_choose", 0)
        self.assertEqual([self._data(each)[-1]["stands"] for each in (self.question, newer)], [False, True])

    def test_the_conversations_of_many_questions_cost_no_more_queries_than_those_of_two(self) -> None:
        asked = self.questions.create([self._question_values() for _ in range(12)])
        for question in asked:
            self._write(question, "More on this.", self.agent)
            self._press(question, "action_choose", 0)

        def queries(questions: models.BaseModel) -> int:
            self.env.flush_all()
            self.env.invalidate_all()
            before = self.env.cr.sql_log_count
            questions.with_user(self.agent).read(["lines"])
            return self.env.cr.sql_log_count - before

        queries(asked)
        self.assertLessEqual(queries(asked), queries(asked[:2]))

    def test_the_newest_question_stands_first_until_another_order_is_asked_for(self) -> None:
        older, newer = (self.questions.create(self._question_values(subject=subject)) for subject in ("A?", "B?"))
        mine: Any = [("id", "in", (older | newer).ids)]
        self.assertEqual(self.questions.search(mine).ids, [*newer.ids, *older.ids])
        self.assertEqual(self.questions.search(mine, order="subject").ids, [*older.ids, *newer.ids])

    def test_a_filed_question_rings_once_on_each_device_and_opens_itself(self) -> None:
        self._device()
        self._device("phone")
        asked = self.questions.create([self._question_values(), self._question_values(subject="Second?")])
        rings = self._rings()
        self.assertEqual(
            [ring["options"]["data"] for ring in rings],
            [{"model": "launchplane.question", "res_id": asked.ids[0], "waiting": 3}] * 2,
        )
        self.assertEqual(rings[0]["title"], "decisions-test-agent asks")
        self.assertEqual(rings[0]["options"]["body"], asked[0]["subject"])

    def test_a_device_is_registered_only_for_the_person_it_rings(self) -> None:
        endpoint = self._device()["endpoint"]
        devices: Any = self.env["mail.push.device"]
        self.assertTrue(devices.with_user(self.director).is_registered(endpoint))
        self.assertFalse(devices.with_user(self.agent).is_registered(endpoint))
        self.assertFalse(devices.with_user(self.director).is_registered(f"{endpoint}-new"))

    def test_a_question_launchplane_files_itself_rings_in_its_own_name(self) -> None:
        self._device()
        self.questions.with_user(api.SUPERUSER_ID).create([self._question_values()])
        self.assertEqual([ring["title"] for ring in self._rings()], ["Launchplane asks"])

    def test_questions_within_a_minute_ring_once_and_a_later_one_rings_again(self) -> None:
        self._device()
        first = self.questions.create(self._question_values())
        self.questions.create(self._question_values())
        self.assertEqual(len(self._rings()), 1)
        first.sudo().write({"rang_at": fields.Datetime.now() - timedelta(seconds=61)})  # pyright: ignore[reportUnknownMemberType]
        self.questions.create(self._question_values())
        self.assertEqual(len(self._rings()), 2)

    def test_a_seat_rings_only_when_a_question_comes_back_to_the_director(self) -> None:
        self._device()
        says: Any = self.question
        says.message_post(body="Here is more.", message_type="comment")
        self.assertEqual(self._rings(), [])
        self._press(self.question, "action_write_back", "Where would it appear?")
        self.assertEqual(self._rings(), [])
        says.message_post(body="On your phone.", message_type="comment")
        says.message_post(body="And on the iPad.", message_type="comment")
        self.assertEqual([ring["title"] for ring in self._rings()], ["decisions-test-agent wrote back"])
        self._press(self.question, "action_choose", 0)
        says.sudo().write({"rang_at": False})
        says.message_post(body="Done.", message_type="comment")
        self.assertEqual(len(self._rings()), 1)

    def _morning(self, at: str) -> list[dict[str, Any]]:
        self.env["mail.push"].search([]).unlink()
        job: Any = self.env.ref("launchplane.morning_alert")
        with freeze_time(at):
            job.ir_actions_server_id.run()
        return self._rings()

    def test_the_directors_own_morning_rings_once_for_what_is_due_that_day(self) -> None:
        self._device()
        self.director["tz"] = "America/New_York"
        contact: Any = self.director["partner_id"]
        winter, summer = date(2027, 1, 31), date(2027, 7, 31)
        for day in (winter, summer):
            contact.activity_schedule("mail.mail_activity_data_todo", day, "Send the invoice", user_id=self.director.id)
        for at, rings in (
            ("2027-01-31 12:30", 0),
            ("2027-01-31 13:00", 1),
            ("2027-01-31 14:00", 0),
            ("2027-02-01 13:00", 0),
            ("2027-07-31 12:00", 1),
        ):
            with self.subTest(at=at):
                self.assertEqual(len(self._morning(at)), rings)
        (alert,) = self._rings()
        self.assertEqual(
            (alert["title"], alert["options"]["body"], alert["options"]["silent"]), ("Due today", "Send the invoice", True)
        )
        self.assertEqual(alert["options"]["data"]["res_id"], contact.id)

    def test_a_morning_with_several_things_rings_once_and_a_question_is_not_one_of_them(self) -> None:
        self._device()
        self.director["tz"] = "UTC"
        self.questions.create([self._question_values()])
        self.assertTrue(self._on_the_clock())
        self.assertEqual(self._morning(f"{datetime.now(UTC).date()} 08:00"), [], "A question already rang when it was asked.")
        contact: Any = self.director["partner_id"]
        for words in ("Send the invoice", "Send the invoice", "Call back"):
            contact.activity_schedule("mail.mail_activity_data_todo", date(2027, 1, 31), words, user_id=self.director.id)
        contact.activity_schedule("mail.mail_activity_data_todo", date(2027, 1, 31), "Not the Director's", user_id=self.agent.id)
        (alert,) = self._morning("2027-01-31 08:00")
        self.assertEqual((alert["title"], alert["options"]["body"]), ("3 things are due today", "Send the invoice, Call back"))

    def _on_the_clock(self) -> list[int]:
        director: Any = self.director.with_user(self.director)
        # noinspection PyProtectedMember
        groups = [group for group in director._get_activity_groups() if group["model"] == "launchplane.question"]
        activities: Any = self.env["mail.activity"].browse([row for group in groups for row in group["activity_ids"]])
        self.assertEqual(sum(group["total_count"] for group in groups), len(activities))
        return sorted(activities.mapped("res_id"))

    def test_the_directors_clock_counts_exactly_the_questions_that_wait_for_him(self) -> None:
        self._device()
        answered, withdrawn, talked = self.questions.create([self._question_values() for _ in range(3)])
        first = self.question.ids[0]
        self.assertEqual(self._on_the_clock(), [first, *answered.ids, *withdrawn.ids, *talked.ids])
        self._press(answered, "action_choose", 0)
        self.assertEqual(self._on_the_clock(), [first, *withdrawn.ids, *talked.ids])
        withdrawn.withdraw("It settled itself.")
        self._write(talked, "What does it cost?")
        self.assertEqual(self._on_the_clock(), [first])
        self._write(talked, "Nothing.", self.agent)
        self.assertEqual(self._on_the_clock(), [first, *talked.ids])
        self.assertEqual(self.env["mail.mail"].search_count([("model", "=", "launchplane.question")]), 0)

    def test_an_answer_that_replaces_another_ones_decision_takes_that_question_off_the_clock(self) -> None:
        self._device()
        self._press(self.question, "action_choose", 0)
        older = self.question["current_id"]
        turn, _known = self._capture("Take the long one.")
        self.decisions.create([{"question_id": self.question.ids[0], "reading": "The long one.", "turn_id": turn.id}])
        self.assertEqual(self._on_the_clock(), self.question.ids)
        newer = self._newer(older)
        self._press_seen(newer, "action_choose", 0)
        self.assertEqual(self._on_the_clock(), [])

    def test_a_question_counts_at_once_though_it_is_already_tomorrow_for_the_seat(self) -> None:
        self._device()
        self.agent.write({"tz": "Etc/GMT-14"})
        self.director.write({"tz": "Etc/GMT+12"})
        ahead: Any = self.questions.with_context({"tz": "Etc/GMT-14"})  # pyright: ignore[reportUnknownMemberType]
        asked = ahead.create(self._question_values())
        self.assertIn(asked.ids[0], self._on_the_clock())

    def _user(self, role: str, *groups: str) -> models.BaseModel:
        login = f"decisions-test-{role}"
        group_ids = [group_id for name in groups for group_id in self.env.ref(name).ids]
        users = self.env["res.users"].with_context({"no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
        return users.create({"name": login, "login": login, "group_ids": [fields.Command.set(group_ids)]})

    @staticmethod
    def _session(uid: int, authorization: str | None = None) -> AbstractContextManager[object]:
        headers = Headers([("Authorization", authorization)] if authorization is not None else [])
        request = SimpleNamespace(session=SimpleNamespace(uid=uid), httprequest=SimpleNamespace(headers=headers))
        # noinspection PyUnresolvedReferences
        return patch.object(decisions, "http", SimpleNamespace(request=request))

    def _capture(self, text: str, **source: object) -> tuple[decisions.Turn, bool]:
        # noinspection PyProtectedMember
        return (
            records(self.env, decisions.Turn)
            .sudo()
            ._capture(  # pyright: ignore[reportPrivateUsage]
                {
                    "harness": "claude_code",
                    "session": "sample-session",
                    "entry": "answer-entry",
                    "text": text,
                    "said_at": "2026-12-03T17:00:00Z",
                    "path": "/fixture/conversation.jsonl",
                    "line": 1,
                    "line_sha256": sha256(b"fixture source line").hexdigest(),
                    "answered_entry": "prompt-entry",
                    "answered_text": "Which name should we use?",
                }
                | source
            )
        )

    def test_another_answered_message_conflicts_with_the_immutable_receipt(self) -> None:
        text = "Same reply with exact whitespace. "
        turn, replayed = self._capture(text)
        self.assertFalse(replayed)
        self.assertEqual(self._capture(text, path="/fixture/alias.jsonl", line=5), (turn, True))
        for source in ({"answered_entry": "another-message"}, {"answered_text": "Different context for the same ID"}):
            with self.subTest(source=source), TestCase.assertRaises(self, decisions.ChangedTurn):
                self._capture(text, **source)
        self.assertEqual(self._capture(text), (turn, True))

    def test_capture_refuses_a_credential_in_either_message_before_saving_a_turn(self) -> None:
        text = f"Authorization: Bearer {invented_token(42)}"
        turns = records(self.env, decisions.Turn).sudo()
        for message, source in ((text, {}), ("Agree.", {"answered_text": text}), ("%PDF-1.7\n" + text, {})):
            with TestCase.assertRaises(self, CarriesASecret):
                self._capture(message, **source)
        self.assertFalse(turns.search([("session", "=", "sample-session")]))
        turn, _replayed = self._capture(" Agree. ")
        self.assertEqual(turn.text, " Agree. ")

    def test_shared_rules_report_the_field_in_each_credential_shape(self) -> None:
        samples = credential_samples()
        sources = [(field, value) for field, (value, _) in samples.items()]
        found = scan_fields(sources, copy_sample, binary=GITLEAKS, config=CONFIG, timeout=10)
        self.assertEqual({finding.field for finding in found}, {field for field, (_, rule) in samples.items() if rule})

    def test_stored_field_scan_refuses_with_rule_and_field_only(self) -> None:
        self.env.cr.execute("CREATE TEMP TABLE launchplane_scan_probe (notes text, callback text, body bytea)")  # pyright: ignore[reportUnknownMemberType]
        bearer = ("A benign preceding line.\n" * 90000) + f"Authorization: Bearer {invented_token(40)}"
        webhook = f"https://relay.westline-logistics.net/webhooks/{invented_token(36)}"
        stripe = ("sk_" + "live_" + invented_token(32)).encode()
        approved_key = "launchplane.scan_fixture.approved_api_key"
        approved = f"Authorization: Bearer {invented_token(42)}"
        parameters = self.env["ir.config_parameter"].sudo()
        parameters.create(
            [
                {"key": approved_key, "value": approved},
                {"key": "launchplane.scan_fixture.unapproved_api_key", "value": invented_generic_key()},
            ]
        )
        database_secret = parameters.search([("key", "=", "database.secret")], limit=1)
        self.assertTrue(database_secret)
        database_secret.write({"value": f"Authorization: Bearer {invented_token(42)}"})
        self.env.cr.execute("INSERT INTO launchplane_scan_probe VALUES (%s, %s, %s)", (bearer, webhook, stripe))  # pyright: ignore[reportUnknownMemberType]
        module = SimpleNamespace(
            COPY_CONFIG=CONFIG, COPY_SCANNER=GITLEAKS, SecretScanUnavailable=SecretScanUnavailable, scan_fields=scan_fields
        )
        columns = [
            ("launchplane_scan_probe", "notes", "text"),
            ("launchplane_scan_probe", "callback", "text"),
            ("launchplane_scan_probe", "body", "bytea"),
            ("ir_config_parameter", "value", "text"),
        ]
        output = StringIO()
        with TemporaryDirectory() as folder:
            script = Path(folder) / "scan.py"
            script.write_text(DATABASE_SCAN)
            with (
                patch.dict(sys.modules, {"launchplane_secret_scan": module}),
                patch.object(sys, "path", list(sys.path)),
                redirect_stdout(output),
                TestCase.assertRaises(self, SystemExit),
            ):
                run_path(
                    str(script),
                    init_globals={
                        "env": self.env,
                        "re": re,
                        "SQL": SQL,
                        "values": {approved_key: approved},
                        "stored_columns": lambda: columns,
                        "scannable_kinds": ("text", "bytea"),
                        "scan_deadline": monotonic() + 10,
                    },
                )
        self.assertCountEqual(
            [field for line in output.getvalue().splitlines() for _rule, field in (line.split("\t"),)],
            [
                "launchplane_scan_probe.notes",
                "launchplane_scan_probe.callback",
                "launchplane_scan_probe.body",
                "ir_config_parameter.value",
            ],
        )

    def _run_check_script(self, script: str) -> None:
        with TemporaryDirectory() as folder:
            saved = Path(folder) / "check.py"
            saved.write_text(script)
            run_path(str(saved), init_globals={"env": self.env})

    def test_the_data_check_refuses_files_that_are_not_the_databases_and_passes_a_copy_with_one_in_ten_lost(self) -> None:
        odoo = Odoo(
            repository="owner/site",
            workflow=".github/workflows/build.yml",
            image="ghcr.io/owner/site",
            addons_path=["/odoo/addons"],
            modules=["base"],
        )
        script = odoo.check[2].split("<<'CHECK'\n")[1].removesuffix("CHECK\n")
        attachments = self.env["ir.attachment"]
        with TemporaryDirectory() as folder, patch.object(type(attachments), "_filestore", return_value=f"{folder}/own") as store:
            own, volume = Path(folder) / "own", Path(folder) / "volume"
            files = attachments.create(
                [{"name": f"Fixture {number}", "raw": f"fixture file {number}".encode()} for number in range(20)]
            )
            self.env.flush_all()
            self.env.cr.execute("UPDATE ir_attachment SET store_fname = NULL WHERE id NOT IN %s", [tuple(files.ids)])  # pyright: ignore[reportUnknownMemberType]
            names = sorted(str(name) for name in files.mapped("store_fname"))
            store.return_value = str(volume)
            with TestCase.assertRaisesRegex(self, SystemExit, "holds 0 of them"):
                self._run_check_script(script)
            cases: tuple[tuple[str, list[str], list[str], str | None], ...] = (
                ("its own files", names, [], None),
                ("two of twenty files lost long ago", names[2:], [], None),
                ("one damaged file", names, names[:1], None),
                ("an empty volume", [], [], "holds 0 of them"),
                ("the volume of a site that shares its build's files", names[:16], [], "holds 16 of them"),
                ("three of twenty files lost", names[3:], [], "holds 17 of them"),
                ("a damaged file at each end of the volume", names, [names[0], names[18]], "2 could not be read or do not match"),
            )
            for label, kept, damaged, refusal in cases:
                rmtree(volume, ignore_errors=True)
                volume.mkdir()
                for name in kept:
                    (volume / name).parent.mkdir(exist_ok=True)
                    (volume / name).write_bytes(b"other bytes" if name in damaged else (own / name).read_bytes())
                with self.subTest(label):
                    if refusal is None:
                        self._run_check_script(script)
                    else:
                        with TestCase.assertRaisesRegex(self, SystemExit, refusal):
                            self._run_check_script(script)

    def test_a_build_check_refuses_data_with_a_module_or_column_the_build_cannot_load(self) -> None:
        def check() -> None:
            self._run_check_script(CURRENT_SCHEMA)

        check()
        changes: tuple[tuple[LiteralString, str], ...] = (
            ("ALTER TABLE res_partner DROP COLUMN comment", "res_partner.comment"),
            ("ALTER TABLE res_partner ALTER COLUMN comment TYPE varchar", "res_partner.comment"),
            ("DROP TABLE res_partner_res_partner_category_rel", "res_partner.category_id"),
            ("ALTER TABLE res_partner_res_partner_category_rel RENAME COLUMN partner_id TO contact_id", "res_partner.category_id"),
        )
        for change, field in changes:
            with self.subTest(change=change), self.env.cr.savepoint(flush=False) as changed:
                self.env.cr.execute(change)  # pyright: ignore[reportUnknownMemberType]
                with TestCase.assertRaisesRegex(self, SystemExit, field):
                    check()
                changed.rollback()
        self.env["ir.module.module"].create({"name": "launchplane_newer_build_fixture", "state": "installed"})
        with TestCase.assertRaisesRegex(self, SystemExit, "launchplane_newer_build_fixture"):
            check()

    def test_scrub_preserves_media_markup_and_removes_the_copied_access_values(self) -> None:
        self.env.cr.execute("CREATE TEMP TABLE launchplane_media_probe (body text, embedding jsonb)")  # pyright: ignore[reportUnknownMemberType]
        image = "https://lh7-rt.googleusercontent.com/docsz/invented-photo"
        public_link = "https://relay.westline-logistics.net/media?key=public-gallery"
        markup = (
            f'<img src="{image}?key={invented_token(40)}&size=800">'
            f'<img src="{image}?size=800&amp;key={invented_token(40)}">'
            f'<a href="{public_link}">Gallery</a>'
        )
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "INSERT INTO launchplane_media_probe VALUES (%s, jsonb_build_object('access_token', %s::text, 'kind', 'image'))",
            (markup, invented_token(42)),
        )
        columns = [("launchplane_media_probe", "body", "text"), ("launchplane_media_probe", "embedding", "jsonb")]
        with TemporaryDirectory() as folder:
            script = Path(folder) / "scrub.py"
            script.write_text(MODEL_CREDENTIALS + SCRUB_URLS + "scrub_credential_urls(columns)\n")
            run_path(str(script), init_globals={"env": self.env, "columns": columns})

        self.env.cr.execute("SELECT body, embedding FROM launchplane_media_probe")  # pyright: ignore[reportUnknownMemberType]
        expected = f'<img src="{image}?key=&size=800"><img src="{image}?size=800&amp;key="><a href="{public_link}">Gallery</a>'
        self.assertEqual(self.env.cr.fetchone(), (expected, {"access_token": "", "kind": "image"}))  # pyright: ignore[reportUnknownMemberType]

    def _write(self, question: decisions.Question, body: str, user: models.BaseModel | None = None) -> models.BaseModel:
        author = user or self.director
        with self._session(author.ids[0]):
            return question.with_user(author).message_post(body=body, message_type="comment", subtype_xmlid="mail.mt_comment")

    def _press(self, question: models.BaseModel, action: str, *args: object, **context: object) -> None:
        reviewed = question.with_user(self.director)
        reviewed.invalidate_recordset()
        values: dict[str, object] = {"current_id": reviewed["current_id"].id, "reading_id": reviewed["reading_id"].id} | context
        with self._session(self.director.ids[0]):
            getattr(reviewed.with_context(values), action)(*args)  # pyright: ignore[reportUnknownMemberType]

    def _waiting_on(self, question: models.BaseModel) -> str:
        question.invalidate_recordset()
        state = str(question.with_user(self.agent)["waiting_on"])
        self.assertEqual(self.questions.search([("waiting_on", "=", state)]) & question, question)
        return state

    def _newer(self, older: models.BaseModel, **values: object) -> decisions.Question:
        choices = [CHOICES[0], CHOICES[1] | {"keeps": True}]
        about = {
            "subject": "Use the long name after all?",
            "choices": choices,
            "replaces_id": older.id,
            "replaces_why": "Clients ask.",
        }
        return self.questions.create(self._question_values(**(about | values)))

    def _in_force(self) -> set[int]:
        self.env.invalidate_all()
        # noinspection PyProtectedMember
        return set(records(self.env, decisions.Decision).sudo()._in_force().ids)  # pyright: ignore[reportPrivateUsage]

    def _press_seen(self, question: models.BaseModel, action: str, *args: object, **context: object) -> None:
        self.env.invalidate_all()
        self._press(question, action, *args, older_id=question.with_user(self.director)["older_id"].id, **context)

    def test_only_an_answer_that_replaces_takes_the_older_decision_out_of_force_and_changing_it_back_restores_it(self) -> None:
        self._press(self.question, "action_choose", 0)
        older = self.question["current_id"]
        newer = self._newer(older)
        self.assertEqual(self._in_force(), {older.id})
        self._press_seen(newer, "action_choose", 1)
        self.assertEqual(self._in_force(), {older.id})
        self._press_seen(newer, "action_choose", 0, changing=True)
        replacing = newer["current_id"]
        self.assertEqual(self._in_force(), {replacing.id})
        # noinspection PyProtectedMember
        told = cast(dict[str, object], replacing.sudo()._describe()["replaced"])
        self.assertEqual(
            (told["question"], told["answer"], told["why"]), (self.question["subject"], older["reading"], "Clients ask.")
        )
        with TestCase.assertRaises(self, UserError) as refused:
            self._press_seen(self.question, "action_choose", 1, changing=True)
        self.assertIn("replaced this one", str(refused.exception))
        self._press_seen(newer, "action_choose", 1, changing=True)
        self.assertEqual(self._in_force(), {older.id})
        self._press_seen(self.question, "action_choose", 1, changing=True)
        self.assertEqual(self._in_force(), {self.question["current_id"].id})

    def test_a_question_follows_the_older_answer_to_the_one_now_in_force(self) -> None:
        self._press(self.question, "action_choose", 0)
        first = self.question["current_id"]
        slow, quick = self._newer(first), self._newer(first)
        self._press_seen(self.question, "action_choose", 1, changing=True)
        self.env.invalidate_all()
        self.assertEqual(slow["older_id"], self.question["current_id"])
        seen = slow["older_id"].id
        self._press_seen(quick, "action_choose", 0)
        with TestCase.assertRaises(self, UserError):
            self._press(slow, "action_choose", 0, older_id=seen)
        self.assertEqual(self._in_force(), {quick["current_id"].id})
        self._press_seen(slow, "action_choose", 0)
        self.assertEqual(self._in_force(), {slow["current_id"].id})
        self.assertEqual(quick.with_user(self.director)["replaced_by_id"], slow["current_id"])

    def test_one_decision_stands_when_a_question_in_the_middle_goes_back_to_keeping_the_first(self) -> None:
        self._press(self.question, "action_choose", 0)
        first = self.question["current_id"]
        middle = self._newer(first)
        self._press_seen(middle, "action_choose", 0)
        last = self._newer(middle["current_id"])
        self._press_seen(middle, "action_choose", 1, changing=True)
        self._press_seen(last, "action_choose", 0)
        self.assertEqual(last["current_id"].sudo()["overturned_id"], first)
        self.assertEqual(self._in_force(), {last["current_id"].id})
        self._press_seen(middle, "action_choose", 0, changing=True)
        self.assertEqual(self._in_force(), {middle["current_id"].id})
        self._press_seen(middle, "action_choose", 1, changing=True)
        self.assertEqual(self._in_force(), {last["current_id"].id})
        with TestCase.assertRaises(self, UserError):
            self._newer(middle["current_id"])

    def test_a_reading_waiting_on_a_replaced_question_does_not_need_him(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        self._write(self.question, "or the long one?")
        turn = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self.decisions.create({"question_id": self.question.id, "reading": "The long name.", "turn_id": turn.id})
        self.assertEqual(self._waiting_on(self.question), "you")
        self._press_seen(newer, "action_choose", 0)
        self.env.invalidate_all()
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertFalse(self.question["reading_id"])
        self._press_seen(newer, "action_choose", 1, changing=True)
        self.env.invalidate_all()
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_a_reading_replaces_only_when_it_says_so_and_he_confirms_it(self) -> None:
        self._press(self.question, "action_choose", 0)
        older = self.question["current_id"]
        for replaces, left in ((False, True), (True, False)):
            newer = self._newer(older)
            self._write(newer, "ok, but only for clients")
            turn = records(self.env, decisions.Turn).sudo().search([("question_id", "=", newer.id)])
            reading: dict[str, object] = {"question_id": newer.id, "reading": "The long name, for Clients.", "turn_id": turn.id}
            with TestCase.assertRaises(self, ValidationError):
                self.decisions.create(reading)
            self.decisions.create(reading | {"replaces": replaces})
            self.assertIn(older.id, self._in_force())
            told = "replaces it" if replaces else "keeps it"
            self.assertIn(told, plain(newer.with_user(self.director)["older_note"]))
            self._press_seen(newer, "action_confirm_reading")
            self.assertEqual(older.id in self._in_force(), left)

    def test_the_page_shows_what_an_answer_would_replace_and_then_what_it_did(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        note = plain(newer.with_user(self.director)["older_note"])
        for part in (
            "This would replace",
            "Use the short name",
            str(self.question["subject"]),
            "Clients ask.",
            "Keep both keeps it.",
        ):
            self.assertIn(part, note)
        with TestCase.assertRaises(self, AccessError):
            newer.with_user(self.agent).read(["older_note"])
        self._press_seen(newer, "action_choose", 0)
        self.env.invalidate_all()
        self.assertIn("This replaced", plain(newer.with_user(self.director)["older_note"]))
        self.assertIn("Replaced on", plain(self.question.with_user(self.director)["older_note"]))

    def test_a_question_that_names_an_older_decision_says_why_and_which_choice_keeps_it(self) -> None:
        self._press(self.question, "action_choose", 0)
        older = self.question["current_id"]
        every = [each | {"keeps": True} for each in CHOICES]
        for values in ({"replaces_why": ""}, {"choices": CHOICES}, {"choices": every}, {"replaces_id": False}):
            with self.subTest(values=values), TestCase.assertRaises(self, ValidationError):
                self._newer(older, **values)

    def test_a_question_that_breaks_the_form_is_refused_with_every_problem_at_once(self) -> None:
        broken = self._question_values(
            subject="Merge #512 and deploy " + "x" * 120,
            choices=[{"label": "Merge it", "outcome": "It ships."}],
            senior="",
        )
        with TestCase.assertRaises(self, ValidationError) as refused:
            self.questions.create(broken)
        message = str(refused.exception)
        for problem in (
            "subject is",
            "commit, issue or question number",
            "choices has 1",
            "exactly one choice recommended",
            "senior is required",
        ):
            self.assertIn(problem, message)
        twins = [{**row, "label": "Same"} for row in CHOICES]
        with TestCase.assertRaisesRegex(self, ValidationError, "its own label"):
            self.questions.create(self._question_values(choices=twins))

    def test_a_headline_names_the_decision_not_a_commit_issue_or_question_number(self) -> None:
        for subject in ("Close Q4 billing on Friday?", "Rotate the Ed25519 key on scratch?", "Issue 2 sandbox keys?"):
            with self.subTest(subject=subject):
                self.questions.create(self._question_values(subject=subject))
        for subject in ("Follow up on question 12?", "Ship 0b78f77b to testing?", "Close #512?", "Reopen Q1685?"):
            with self.subTest(subject=subject), TestCase.assertRaises(self, ValidationError):
                self.questions.create(self._question_values(subject=subject))

    def test_a_seat_reads_what_belongs_in_each_part_through_the_api(self) -> None:
        described = self.questions.fields_get(["subject", "why", "choices", "senior", "you_do", "due", "checked"], ["help"])
        self.assertTrue(all(field["help"] for field in described.values()))

    def test_a_seat_reads_every_limit_before_it_can_run_into_it(self) -> None:
        described = self.questions.fields_get([*TEXTS, "choices"], ["help"])
        for name, limit in LIMITS.items():
            with self.subTest(name=name):
                self.assertIn(str(limit), described[name if name in TEXTS else "choices"]["help"])

    def test_the_brief_puts_the_recommended_choice_first_and_hides_empty_parts(self) -> None:
        choices = [
            {"label": "Keep both", "outcome": "Both names stay."},
            {"label": "Use the short name", "outcome": "Renamed on Friday.", "recommended": True, "reason": "Testers use it."},
        ]
        values = self._question_values(choices=choices)
        brief = str(self.questions.create(values)["brief"])
        self.assertLess(brief.index("Recommended: Use the short name."), brief.index("Other ways:"))
        self.assertNotIn("You do:", brief)
        self.assertNotIn("By when:", brief)

    def test_addresses_in_a_question_are_links_and_its_words_stay_as_written(self) -> None:
        site = "https://forms.example.test/new?a=1&b=2"
        choices = [
            {"label": "Post it", "outcome": f"It is at {site}.", "recommended": True, "reason": "Run `make post`."},
            {"label": "Keep it", "outcome": "<b>Nothing</b> happens."},
        ]
        asked = self._question_values(
            choices=choices, why="1. First\n2. Then", you_do=f"Open {site} and press [Send](https://send.example.test)."
        )
        question = self.questions.create(asked)
        brief = etree.HTML(str(question["brief"]))
        self.assertEqual(brief.xpath("//a/@href"), [site, site, "https://send.example.test"])
        self.assertEqual(brief.xpath("//code/text()"), ["make post"])
        self.assertIn("<b>Nothing</b> happens.", brief.xpath("string()"))
        self.assertEqual(etree.HTML(str(question["reason"])).xpath("//text()"), ["1. First\n2. Then"])
        buttons = etree.HTML(str(question["to_do"])).xpath("//a[contains(@class, 'btn')]")
        self.assertEqual(
            [(button.text, button.get("href")) for button in buttons],
            [("Open forms.example.test", site), ("Send (send.example.test)", "https://send.example.test")],
        )

    def test_a_question_with_nothing_left_to_do_says_nothing_of_it(self) -> None:
        self.assertFalse(self.question["to_do"])

    def test_only_what_a_seat_writes_is_read_for_links(self) -> None:
        self._write(self.question, "See https://mine.example.test and `this`.")
        self._write(self.question, "See https://seats.example.test\nand `that`.", self.agent)
        talk = etree.HTML(str(self.question.with_user(self.director)["conversation"]))
        self.assertEqual(talk.xpath("//a/@href"), ["https://seats.example.test"])
        self.assertEqual(talk.xpath("//code/text()"), ["that"])

    def test_a_retracted_answer_leaves_the_question_waiting_and_the_record_whole(self) -> None:
        self._device()
        self._press(self.question, "action_choose", 0)
        self._press(self.question, "action_choose", 1, changing=True)
        self._press(self.question, "action_retract")
        self.assertEqual(self._waiting_on(self.question), "you")
        self.assertEqual((self._on_the_clock(), self._in_force()), (self.question.ids, set()))
        kept = self.question.sudo()["decision_ids"]
        self.assertEqual(set(kept.mapped("state")), {"retracted"})
        self.assertIn("Retracted: Keep both", str(self.question.with_user(self.director)["conversation"]))
        self._press(self.question, "action_choose", 0)
        self.assertEqual((self._waiting_on(self.question), self.question["answer"]), ("answered", "Use the short name"))

    def test_words_written_before_an_answer_do_not_hand_the_question_back_when_it_is_retracted(self) -> None:
        self._write(self.question, "Either is fine, I think.")
        self._press(self.question, "action_choose", 0)
        self._press(self.question, "action_retract")
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_retracting_brings_back_the_decision_that_answer_replaced(self) -> None:
        self._press(self.question, "action_choose", 0)
        older = self.question["current_id"]
        newer = self._newer(older)
        self._press_seen(newer, "action_choose", 0)
        with TestCase.assertRaisesRegex(self, UserError, "Change it there"):
            self._press_seen(self.question, "action_retract")
        self._press_seen(newer, "action_retract")
        self.assertEqual(self._in_force(), {older.id})
        self.assertEqual((self._waiting_on(newer), self._waiting_on(self.question)), ("you", "answered"))

    def test_a_newer_question_stands_by_itself_once_the_answer_it_would_replace_is_retracted(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        self._press(self.question, "action_retract")
        self.assertEqual((self._waiting_on(self.question), self._waiting_on(newer)), ("you", "you"))
        self.assertIn("You retracted", str(newer.with_user(self.director)["older_note"]))
        self._press_seen(newer, "action_choose", 1)
        self.assertEqual(self._in_force(), set())
        self._press_seen(newer, "action_choose", 0, changing=True)
        self.assertEqual(self._in_force(), {newer["current_id"].id})
        self._press_seen(self.question, "action_choose", 1)
        self.assertEqual(self._in_force(), {newer["current_id"].id, self.question["current_id"].id})

    def _reads(self, question: decisions.Question, reading: str, entry: str, **values: object) -> None:
        turn, _known = self._capture("As you think.", entry=entry)
        self.decisions.create([{"question_id": question.ids[0], "reading": reading, "turn_id": turn.id, **values}])

    def test_retracting_asks_with_the_choices_again_not_with_an_earlier_reading(self) -> None:
        for entry in ("first", "second"):
            self._reads(self.question, f"The {entry} one.", entry)
        self._press(self.question, "action_confirm_reading")
        self._press(self.question, "action_retract")
        self.assertEqual((self._waiting_on(self.question), self.question["reading_id"].ids), ("you", []))
        self._reads(self.question, "The third one.", "third")
        self._press(self.question, "action_confirm_reading")
        self.assertEqual((self._waiting_on(self.question), self.question["answer"]), ("answered", "The third one."))

    def test_after_a_retraction_a_question_is_about_the_decision_that_stands_again(self) -> None:
        self._press(self.question, "action_choose", 0)
        first = self.question["current_id"]
        middle = self._newer(first)
        self._press_seen(middle, "action_choose", 0)
        last = self._newer(middle["current_id"], subject="And now?")
        self._press_seen(middle, "action_retract")
        self.env.invalidate_all()
        self.assertEqual(last["older_id"], first)
        self._press_seen(last, "action_choose", 0)
        self.assertEqual(self._in_force(), {last["current_id"].id})

    def test_a_withdrawn_question_goes_back_to_withdrawn(self) -> None:
        self.question.withdraw("It settled itself.")
        for entry in ("first", "second"):
            self._reads(self.question, f"The {entry} one.", entry)
        self._press(self.question, "action_confirm_reading")
        self._press(self.question, "action_retract")
        self.assertEqual((self._waiting_on(self.question), self.question["reading_id"].ids), ("withdrawn", []))

    def test_two_answers_that_stand_side_by_side_do_not_claim_to_replace_each_other(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        self._press(self.question, "action_retract")
        self._press_seen(newer, "action_choose", 0)
        self._press_seen(self.question, "action_choose", 1)
        self.env.invalidate_all()
        self.assertIn("In force:", str(newer.with_user(self.director)["older_note"]))

    def test_a_reading_that_keeps_the_older_answer_counts_for_nothing_once_that_is_retracted(self) -> None:
        self._press(self.question, "action_choose", 0)
        newer = self._newer(self.question["current_id"])
        self._reads(newer, "Keep it.", "keeps", replaces=False)
        self._press(self.question, "action_retract")
        self._press_seen(newer, "action_confirm_reading")
        self.assertEqual(self._in_force(), set())

    def test_only_the_director_retracts_and_only_an_answer_that_is_there(self) -> None:
        with TestCase.assertRaisesRegex(self, UserError, "This changed"):
            self._press(self.question, "action_retract")
        self._press(self.question, "action_choose", 0)
        with self._session(self.agent.ids[0]), TestCase.assertRaises(self, AccessError):
            self.question.action_retract()

    def test_a_question_that_is_not_saved_yet_can_be_shown(self) -> None:
        draft = self.questions.with_user(self.director).new(self._question_values())
        shown = [draft[name] for name in ("number", "source", "waiting_on", "conversation", "brief", "older_note")]
        self.assertEqual((shown[0], shown[2]), (False, "you"))

    def test_a_question_is_found_by_its_number_and_sorted_by_it(self) -> None:
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "SELECT setval('launchplane_question_id_seq', GREATEST(last_value, 9999)) FROM launchplane_question_id_seq"
        )
        late = self.questions.create(self._question_values())
        number = f"Q{late.ids[0]}"
        self.assertEqual(late["number"], number)
        for typed in (number, number.lower(), number[1:]):
            self.assertEqual(self.questions.search([("number", "=ilike", typed if typed[0] in "Qq" else f"%{typed}")]), late)
        self.assertEqual(
            self.questions.search([("id", "in", (self.question | late).ids)], order="number desc"), late | self.question
        )

    def test_a_button_answer_reads_back_through_the_seats_api(self) -> None:
        self.assertEqual(self._waiting_on(self.question), "you")
        self.assertEqual(self.question["source"].split(", ")[:2], ["decisions-test-agent", f"Q{self.question.id}"])
        self._press(self.question, "action_choose", 1)
        self.question.invalidate_recordset()
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertEqual(self.question["answer"], "Keep both")
        answer = self.decisions.search([("question_id", "=", self.question.id)])
        self.assertEqual((answer.reading, answer.state, answer["confirmed_by"]), ("Keep both", "decided", self.director))

    def test_only_the_directors_signed_in_session_can_answer(self) -> None:
        question = self.question.with_user(self.director)
        admin = self.env.ref("base.user_admin")
        for record, uid, bearer in (
            (self.question, self.agent.ids[0], None),
            (self.question.with_user(admin), admin.ids[0], None),
            (question, self.agent.ids[0], None),
            (question, self.director.ids[0], "Bearer machine-fixture"),
            (question, self.director.ids[0], ""),
            (question.sudo(), self.director.ids[0], None),
        ):
            for action, args in (("action_choose", (0,)), ("action_confirm_reading", ()), ("action_not_quite", ())):
                with (
                    self.subTest(uid=uid, bearer=bool(bearer), sudo=record.env.su, action=action),
                    self._session(uid, bearer),
                    TestCase.assertRaises(self, AccessError),
                ):
                    getattr(record, action)(*args)
        with TestCase.assertRaises(self, AccessError):
            self._write(self.question, "Forged reply", admin)
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_writing_back_goes_to_the_seat_and_its_reply_returns_the_question(self) -> None:
        typed = "  Would the shorter name\nclash with the old one?  "
        message = self._write(self.question, typed)
        self.assertEqual(self._waiting_on(self.question), "seat")
        self.assertFalse(self.question["current_id"])
        words = records(self.env, decisions.Turn).with_user(self.agent).search([("question_id", "=", self.question.id)])
        self.assertEqual((words.text, words.entry, words["author_id"]), (typed, str(message.id), self.director))
        self._write(self.question, "No, the old one is retired.", self.agent)
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_the_list_sorts_by_since_and_groups_by_status_and_month(self) -> None:
        asked = self.questions.create(self._question_values())
        reply = self._write(self.question, "Which testers?")
        self.env.flush_all()
        self.env.cr.execute("UPDATE mail_message SET date = '2026-03-02 08:00' WHERE id = %s", (reply.id,))  # pyright: ignore[reportUnknownMemberType]
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "UPDATE launchplane_question SET create_date = '2026-02-01 08:00' WHERE id = ANY(%s)", ([asked.id, self.question.id],)
        )
        self.env.invalidate_all()
        both = fields.Domain("id", "in", [asked.id, self.question.id])
        listed = self.questions.with_user(self.director)
        self.assertEqual(listed.search(both, order="since").ids, [asked.id, self.question.id])
        self.assertEqual(listed.search(both, order="since desc").ids, [self.question.id, asked.id])
        for groupby in ("waiting_on", "since:month"):
            groups = cast(list[dict[str, Any]], cast(Any, listed).formatted_read_group(both, [groupby], ["id:array_agg"]))
            opened = [listed.search(both & fields.Domain(group["__extra_domain"])).ids for group in groups]
            with self.subTest(groupby=groupby):
                self.assertCountEqual(opened, [[asked.id], [self.question.id]])
                self.assertEqual(opened, [group["id:array_agg"] for group in groups])
            if groupby == "waiting_on":
                self.assertEqual({group[groupby] for group in groups if group["id:array_agg"] == [asked.id]}, {"you"})

    def test_each_old_link_opens_the_questions_it_used_to(self) -> None:
        with_seat, answered, withdrawn = self.questions.create([self._question_values()] * 3)
        self._write(with_seat, "Which testers?")
        self._press(answered, "action_choose", 0)
        withdrawn.withdraw("Settled in chat.")
        every = self.question | with_seat | answered | withdrawn
        search = etree.fromstring(str(self.env.ref("launchplane.view_questions_search")["arch"]))
        filters = {str(each.get("name")): literal_eval(str(each.get("domain"))) for each in search.xpath("//filter[@domain]")}
        for path, expected in (
            ("launchplane-needs-you", self.question),
            ("launchplane-with-a-seat", with_seat),
            ("launchplane-answered", answered | withdrawn),
        ):
            action = self.env["ir.actions.act_window"].search([("path", "=", path)])
            self.assertFalse(action["domain"])
            picked = [filters[key.removeprefix("search_default_")] for key in literal_eval(str(action["context"]))]
            opened = {number for domain in picked for number in self.questions.search(fields.Domain(domain)).ids}
            with self.subTest(path=path):
                self.assertEqual(opened & set(every.ids), set(expected.ids))

    def test_writing_back_from_the_page_needs_words_and_the_directors_session(self) -> None:
        question = self.question.with_user(self.director)
        with self._session(self.director.ids[0]), TestCase.assertRaises(self, UserError):
            question.action_write_back("   ")
        admin = self.env.ref("base.user_admin")
        with self._session(admin.ids[0]), TestCase.assertRaises(self, AccessError):
            self.question.with_user(admin).action_write_back("Forged")
        with self._session(self.director.ids[0]):
            question.action_write_back("Which testers?")
        self.assertEqual(self._waiting_on(self.question), "seat")

    def test_no_message_on_a_question_sends_an_email_or_an_inbox_notice(self) -> None:
        follower = self._user("follower", "base.group_user", "launchplane.group_director")
        # noinspection PyUnresolvedReferences
        self.question.sudo().message_subscribe(partner_ids=follower["partner_id"].ids)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        for user in (self.director, self.agent):
            message = self._write(self.question, f"A note from {user['name']}", user)
            self.assertFalse(message.sudo()["notification_ids"])
        self.assertFalse(self.env["mail.mail"].sudo().search([("model", "=", "launchplane.question")]))

    def test_the_conversation_reads_oldest_first_with_his_exact_words(self) -> None:
        typed = "  short one,\n  if the testers agree  "
        self._write(self.question, typed)
        self._write(self.question, "They agree.\nAll three.", self.agent)
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": words.id})
        page = str(self.question.with_user(self.director)["conversation"])
        order = [page.index(typed), page.index("They agree.\nAll three."), page.index("I took that as: Use the short name.")]
        self.assertEqual(order, sorted(order))
        self.assertIn("From:", page)

    def test_a_reading_right_under_his_words_does_not_quote_them_again(self) -> None:
        typed = "short one, if the testers agree"
        self._write(self.question, typed)
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": words.id})
        page = str(self.question.with_user(self.director)["conversation"])
        self.assertEqual(page.count(typed), 1)
        self.assertNotIn("From:", page)

    def test_a_confirmed_condition_cannot_be_replaced_by_one_tap_on_a_fresh_page(self) -> None:
        self._write(self.question, "yes, monday, but leave out the paper supplier")
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        condition = "Yes, send it Monday, without the paper supplier."
        self.decisions.create({"question_id": self.question.id, "reading": condition, "turn_id": words.id})
        self._press(self.question, "action_confirm_reading")
        for position in (0, 1):
            with self.subTest(position=position), TestCase.assertRaises(self, UserError):
                self._press(self.question, "action_choose", position)
        self.assertEqual(self.question["answer"], condition)
        self._press(self.question, "action_choose", 0, changing=True)
        self.question.invalidate_recordset()
        self.assertEqual(self.question["answer"], "Use the short name")

    def test_thats_right_records_the_seats_reading_and_quotes_his_whole_message(self) -> None:
        self._write(self.question, "go with the short one, and tell the testers")
        words = records(self.env, decisions.Turn).with_user(self.agent).search([("question_id", "=", self.question.id)])
        reading = self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": words.id})
        self.assertEqual(self._waiting_on(self.question), "you")
        reviewed = self.question.with_user(self.director)
        self.assertEqual(reviewed["reading_id"], reading)
        with TestCase.assertRaises(self, UserError):
            self._press(self.question, "action_confirm_reading", reading_id=False)
        self._press(self.question, "action_confirm_reading")
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertEqual(
            (reading.state, reading.reading, self.question["answer"]), ("decided", "Use the short name.", "Use the short name.")
        )
        self.assertEqual(reading.with_user(self.director)["turn_id"], words)

    def test_a_reading_can_name_a_captured_chat_turn_but_not_another_questions_words(self) -> None:
        captured, _ = self._capture("Short one is fine.")
        self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": captured.id})
        self.assertEqual(self.question.with_user(self.director)["reading_id"]["turn_id"], captured)
        other = self.questions.create(self._question_values(subject="Rename the bucket?"))
        self._write(other, "Rename it.")
        elsewhere = records(self.env, decisions.Turn).sudo().search([("question_id", "=", other.id)])
        for turn in (elsewhere, records(self.env, decisions.Turn).browse()):
            with self.subTest(turn=turn.ids), TestCase.assertRaises(self, ValidationError):
                self.decisions.create({"question_id": self.question.id, "reading": "Rename it.", "turn_id": turn.id})
        with TestCase.assertRaises(self, AccessError):
            captured.with_user(self.agent).read(["text"])

    def test_not_quite_sends_the_reading_back_to_the_seat(self) -> None:
        self._write(self.question, "short one, I think")
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": words.id})
        self._press(self.question, "action_not_quite")
        self.assertEqual(self._waiting_on(self.question), "seat")
        self.assertFalse(self.question.with_user(self.director)["reading_id"])
        self.assertFalse(self.question["current_id"])

    def test_a_message_that_looks_like_a_secret_is_refused_with_the_reason(self) -> None:
        leaked = f"Authorization: Bearer {invented_token(42)}"
        for user in (self.director, self.agent):
            with self.subTest(user=user["name"]), TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
                self._write(self.question, leaked, user)
        with TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
            self.decisions.create({"question_id": self.question.id, "reading": leaked, "turn_id": self._capture("Fine.")[0].id})
        with TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
            self.questions.create(self._question_values(why=leaked))
        quoted = f'Set it in the config:\napi_key = "{invented_generic_key()}"'
        choices = [CHOICES[0], {"label": "Keep both", "outcome": quoted}]
        with TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
            self.questions.create(self._question_values(choices=choices))
        hidden_link = Markup('<p>See <a href="https://relay.westline-logistics.net/webhooks/%s">the hook</a></p>') % invented_token(
            36
        )
        with TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
            self._write(self.question, hidden_link)  # pyright: ignore[reportArgumentType]
        self.assertFalse(self.question.sudo()["message_ids"].filtered_domain([("message_type", "=", "comment")]))
        self.assertFalse(records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)]))

    def test_a_seat_cannot_write_as_the_director_or_record_a_decision(self) -> None:
        director = self.director["partner_id"].id
        for forged in (
            {"message_type": "comment", "author_id": director},
            {"message_type": "notification"},
            {"message_type": "comment", "date": "2020-01-01 00:00:00"},
            {"message_type": "comment", "attachment_ids": [1]},
        ):
            with self.subTest(fields=tuple(forged)), TestCase.assertRaises(self, AccessError), self._session(self.agent.ids[0]):
                self.question.message_post(body="Release it.", **forged)
        turn, _ = self._capture("Fine.")
        values = {"question_id": self.question.id, "reading": "Keep both", "turn_id": turn.id}
        for forged in ({"state": "decided"}, {"confirmed_by": self.director.id}, {"message_id": False}):
            with self.subTest(fields=tuple(forged)), TestCase.assertRaises(self, AccessError):
                self.decisions.create(values | forged)
        reading = self.decisions.create(values)
        with TestCase.assertRaises(self, AccessError):
            reading.write({"state": "decided"})
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_a_button_on_a_page_opened_before_a_reading_arrived_is_refused(self) -> None:
        self._write(self.question, "short one")
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self.decisions.create({"question_id": self.question.id, "reading": "Use the short name.", "turn_id": words.id})
        for action, args in (("action_choose", (0,)), ("action_not_quite", ())):
            with self.subTest(action=action), TestCase.assertRaises(self, UserError):
                self._press(self.question, action, *args, reading_id=False)
        self.assertEqual(self._waiting_on(self.question), "you")

    def test_staff_cannot_search_the_conversation_on_a_question(self) -> None:
        self._write(self.question, "Private words for the seat")
        staff = self._user("staff", "base.group_user", "launchplane.group_staff")
        self.assertFalse(self.env["mail.message"].with_user(staff).search([("body", "ilike", "Private words")]))

    def test_no_one_writes_edits_or_deletes_question_messages_around_its_checks(self) -> None:
        message = self._write(self.question, "Original words")
        messages = self.env["mail.message"].with_user(self.director)
        forged = {"model": "launchplane.question", "res_id": self.question.id, "message_type": "comment", "body": "Release it."}
        for attempt in (
            lambda: messages.create(forged),
            lambda: message.with_user(self.director).write({"body": "Different words"}),
            lambda: message.with_user(self.director).unlink(),
        ):
            with TestCase.assertRaises(self, AccessError):
                attempt()
        self.assertEqual(self._waiting_on(self.question), "seat")

    def test_messages_on_a_question_cannot_be_edited(self) -> None:
        message = self._write(self.question, "Original words")
        with self._session(self.director.ids[0]), TestCase.assertRaises(self, UserError):
            # noinspection PyProtectedMember,PyUnresolvedReferences
            self.question.with_user(self.director)._message_update_content(message, body="Different words")  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType, reportAttributeAccessIssue]

    def test_a_follow_up_after_an_answer_returns_to_answered_when_the_seat_replies(self) -> None:
        self._press(self.question, "action_choose", 0)
        self._write(self.question, "Did the testers see the new name?")
        self.assertEqual(self._waiting_on(self.question), "seat")
        self._write(self.question, "Yes, this morning.", self.agent)
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertFalse(self.question.with_user(self.director)["reading_id"])

    def test_only_a_new_reading_after_an_answer_returns_it_to_the_director(self) -> None:
        self._device()
        self._press(self.question, "action_choose", 0)
        self._write(self.question, "Actually keep both for a week")
        words = records(self.env, decisions.Turn).sudo().search([("question_id", "=", self.question.id)])
        self._write(self.question, "Understood.", self.agent)
        self.assertEqual(self._rings(), [])
        self.decisions.create({"question_id": self.question.id, "reading": "Keep both for one week.", "turn_id": words.id})
        self.assertEqual(self._waiting_on(self.question), "you")
        self.assertEqual(len(self._rings()), 1)
        self._press(self.question, "action_confirm_reading")
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertEqual(self.question["answer"], "Keep both for one week.")

    def test_a_changed_answer_replaces_the_old_one_and_a_stale_page_is_refused(self) -> None:
        self._press(self.question, "action_choose", 0)
        first = self.question.with_user(self.director)["current_id"]
        with TestCase.assertRaises(self, UserError):
            self._press(self.question, "action_choose", 1, current_id=False, changing=True)
        self._press(self.question, "action_choose", 1, changing=True)
        self.question.invalidate_recordset()
        second = self.question.with_user(self.director)["current_id"]
        self.assertEqual((second.reading, second.predecessor_id, first.reading), ("Keep both", first, "Use the short name"))
        self.assertEqual(self._waiting_on(self.question), "answered")
        duplicate = errors.lookup(errorcodes.UNIQUE_VIOLATION)
        with TestCase.assertRaises(self, duplicate), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE launchplane_decision SET predecessor_id = NULL WHERE id = %s", (second.id,))  # pyright: ignore[reportUnknownMemberType]

    def test_a_withdrawn_question_leaves_needs_you_without_an_answer(self) -> None:
        for wrote_first in (False, True):
            with self.subTest(wrote_first=wrote_first):
                question = self.questions.create(self._question_values())
                if wrote_first:
                    self._write(question, "Settled in chat, thanks.")
                    self._write(question, "Understood.", self.agent)
                question.withdraw("  Settled in chat on Thursday.  ")
                self.assertEqual(self._waiting_on(question), "withdrawn")
                self.assertEqual((question["withdrawn"], question["answer"]), ("Settled in chat on Thursday.", False))
                self.assertFalse(self.decisions.search([("question_id", "=", question.id)]))
                page = str(question.with_user(self.director)["conversation"])
                self.assertIn("Withdrawn: Settled in chat on Thursday.\ndecisions-test-agent", page)
                lines = len(question.sudo()["message_ids"])
                question.withdraw("Settled in chat on Thursday.")
                self.assertEqual(len(question.sudo()["message_ids"]), lines)
                self._write(question, "I still want this one.")
                question.withdraw("Settled in chat on Thursday.")
                self.assertEqual(self._waiting_on(question), "seat")

    def test_only_the_asking_seat_withdraws_and_never_an_answered_question(self) -> None:
        other = self._user("other-seat", "launchplane.group_agent")
        for user in (other, self.director, self.env.ref("base.user_admin")):
            with self.subTest(user=user["name"]), self._session(user.ids[0]), TestCase.assertRaises(self, AccessError):
                self.question.with_user(user).withdraw("Not mine.")
        for reason in ("  ", None):
            with self.subTest(reason=reason), TestCase.assertRaises(self, UserError):
                self.question.withdraw(reason)
        with TestCase.assertRaisesRegex(self, UserError, "looks like it has a secret"):
            self.question.withdraw(f"Authorization: Bearer {invented_token(42)}")
        self.assertEqual(self._waiting_on(self.question), "you")
        self._press(self.question, "action_choose", 0)
        with TestCase.assertRaises(self, UserError):
            self.question.withdraw("Too late.")
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertEqual((self.question["answer"], self.question["withdrawn"]), ("Use the short name", False))

    def test_a_page_opened_before_the_withdrawal_cannot_record_an_answer(self) -> None:
        self.question.withdraw("Settled in chat.")
        with TestCase.assertRaisesRegex(self, UserError, "Withdrawn"):
            self._press(self.question, "action_choose", 0)
        self.assertEqual(self._waiting_on(self.question), "withdrawn")
        self.assertFalse(self.question["current_id"])

    def test_his_words_from_chat_still_become_his_decision_after_a_withdrawal(self) -> None:
        self.question.withdraw("Settled in chat.")
        turn, _ = self._capture("Neither, archive the bucket.")
        self.decisions.create({"question_id": self.question.id, "reading": "Archive the bucket.", "turn_id": turn.id})
        self.assertEqual(self._waiting_on(self.question), "you")
        self._press(self.question, "action_confirm_reading")
        self.question.withdraw("Settled in chat.")
        self.assertEqual(self._waiting_on(self.question), "answered")
        self.assertEqual(self.question["answer"], "Archive the bucket.")

    def test_writing_back_on_a_withdrawn_question_reaches_the_seat(self) -> None:
        self.question.withdraw("Settled in chat.")
        self._write(self.question, "I still want this one.")
        self.assertEqual(self._waiting_on(self.question), "seat")
        self._write(self.question, "Understood, I will ask again.", self.agent)
        self.assertEqual(self._waiting_on(self.question), "withdrawn")

    def test_every_seat_finds_what_the_director_told_another_seat(self) -> None:
        self._write(self.question, "Keep the old alias for a week")
        self._write(self.question, "Will do, until Friday.", self.agent)
        self._press(self.question, "action_choose", 0)
        captured, _ = self._capture("Words from a chat that no question holds.")
        other = self._user("other-seat", "launchplane.group_agent")
        found = self.questions.with_user(other).search([("message_ids.body", "ilike", "until Friday")])
        self.assertEqual((found, found["answer"]), (self.question, "Use the short name"))
        page = plain(found["conversation"])
        for words in ("Keep the old alias for a week", "Will do, until Friday.", str(self.director["name"])):
            self.assertIn(words, page)
        self.assertEqual(self.decisions.with_user(other).search([]), self.question["current_id"])
        turns = records(self.env, decisions.Turn).with_user(other).search([])
        self.assertIn("Keep the old alias for a week", turns.mapped("text"))  # pyright: ignore[reportUnknownMemberType]
        self.assertNotIn(captured, turns)
        for seat, question in (
            (self.agent, self.question),
            (other, self.questions.with_user(other).create(self._question_values())),
        ):
            self.decisions.with_user(seat).create({"question_id": question.id, "reading": "Guessing.", "turn_id": captured.id})
            self.assertNotIn("no question holds", plain(question.with_user(seat)["conversation"]))
            self.assertIn("no question holds", plain(question.with_user(self.director)["conversation"]))

    def test_clients_cannot_read_questions_or_decisions(self) -> None:
        client = self._user("client", "launchplane.group_client")
        product = self.env["launchplane.product"].create(
            {"name": "client-questions", "client_id": client["partner_id"].id, "responsible_id": self.director.id}
        )
        self.agent.write({"launchplane_seat_product_ids": [fields.Command.link(product.ids[0])]})
        question = self.questions.create(self._question_values(step=False, product_id=product.id))
        self._press(question, "action_choose", 0)
        for model in ("launchplane.question", "launchplane.decision"):
            with self.subTest(model=model), TestCase.assertRaises(self, AccessError):
                self.env[model].with_user(client).search([])

    def test_turn_cannot_be_changed_or_deleted_by_sql(self) -> None:
        turn, _ = self._capture("Original source")
        immutable = errors.lookup(errorcodes.RAISE_EXCEPTION)
        with TestCase.assertRaises(self, immutable), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE launchplane_turn SET text = %s WHERE id = %s", ("Different source", turn.id))  # pyright: ignore[reportUnknownMemberType]
        with TestCase.assertRaises(self, immutable), self.env.cr.savepoint():
            self.env.cr.execute("DELETE FROM launchplane_turn WHERE id = %s", (turn.id,))  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(turn["text"], "Original source")


class TestAnswerRace(TransactionCase):
    @contextmanager
    def _saved_question(self) -> Generator[tuple[sql_db.Connection, int, int, int]]:
        connection = sql_db.db_connect(self.env.cr.dbname)
        with connection.cursor() as cr:
            env = api.Environment(cr, api.SUPERUSER_ID, {"no_reset_password": True})
            seat, director = (
                env["res.users"]
                .create({"name": login, "login": login, "group_ids": [fields.Command.set(env.ref(group).ids)]})
                .ids[0]
                for login, group in (("race-seat", "launchplane.group_agent"), ("race-director", "launchplane.group_director"))
            )
            values = TestDecisions._question_values()  # pyright: ignore[reportPrivateUsage]
            number = env["launchplane.question"].with_user(seat).create(values).ids[0]
        try:
            yield connection, number, seat, director
        finally:
            with connection.cursor() as cr:
                env = api.Environment(cr, api.SUPERUSER_ID, {})
                env["launchplane.decision"].search([("question_id", "=", number)]).unlink()
                env["launchplane.question"].browse(number).unlink()
                users = env["res.users"].browse([seat, director])
                partners = users["partner_id"]
                users.unlink()
                partners.unlink()

    def test_a_withdrawal_that_started_before_an_answer_committed_is_retried(self) -> None:
        with (
            self._saved_question() as (connection, number, seat, director),
            connection.cursor() as slow,
            connection.cursor() as quick,
        ):
            late = records(api.Environment(slow, seat, {}), decisions.Question).browse(number)
            self.assertEqual(late["waiting_on"], "you")
            context = {"current_id": False, "reading_id": False}
            question = records(api.Environment(quick, director, context), decisions.Question).browse(number)
            with TestDecisions._session(director):  # pyright: ignore[reportPrivateUsage]
                question.action_choose(0)
            quick.commit()
            with TestCase.assertRaises(self, errors.lookup(errorcodes.SERIALIZATION_FAILURE)):
                late.withdraw("Settled in chat.")
                late.env.flush_all()
            slow.rollback()

    def test_of_two_replies_at_the_same_moment_the_second_starts_again(self) -> None:
        with (
            self._saved_question() as (connection, number, seat, _director),
            connection.cursor() as slow,
            connection.cursor() as quick,
        ):
            first, second = (records(api.Environment(cr, seat, {}), decisions.Question).browse(number) for cr in (quick, slow))
            self.assertEqual(second["waiting_on"], "you")
            first.message_post(body="One.", message_type="comment")
            quick.commit()
            with TestCase.assertRaises(self, errors.lookup(errorcodes.SERIALIZATION_FAILURE)):
                second.message_post(body="Two.", message_type="comment")
            slow.rollback()


class TestSeatApi(HttpCase):
    def test_a_seat_asks_reads_replies_and_reads_the_answer_through_json2(self) -> None:
        # noinspection PyUnnecessaryCast
        agent = cast(models.BaseModel, new_test_user(self.env, login="decisions-api-seat", groups="launchplane.group_agent"))  # pyright: ignore[reportUnknownArgumentType]
        groups = "base.group_user,launchplane.group_director"
        # noinspection PyUnnecessaryCast
        director = cast(models.BaseModel, new_test_user(self.env, login="decisions-api-director", groups=groups))  # pyright: ignore[reportUnknownArgumentType]
        keys = self.env["res.users.apikeys"].with_user(agent)
        # noinspection PyProtectedMember,PyUnresolvedReferences
        key = keys._generate("launchplane", "seat fixture", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

        def call(model: str, method: str, **body: object) -> object:
            reply = self.url_open(f"/json/2/{model}/{method}", headers={"Authorization": f"Bearer {key}"}, json=body)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(reply.status_code, 200, reply.text)
            return reply.json()

        def waiting_on() -> object:
            return cast(
                list[dict[str, object]], call("launchplane.question", "read", ids=[number], fields=["waiting_on", "answer"])
            )[0]

        values = TestDecisions._question_values()  # pyright: ignore[reportPrivateUsage]
        number = cast(list[int], call("launchplane.question", "create", vals_list=[values]))[0]
        self.assertEqual(waiting_on(), {"id": number, "waiting_on": "you", "answer": False})
        question = records(self.env, decisions.Question).browse(number).with_user(director)
        with TestDecisions._session(director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.message_post(body="the short one, if the testers agree", message_type="comment")
        self.assertEqual(waiting_on(), {"id": number, "waiting_on": "seat", "answer": False})
        turns = call("launchplane.turn", "search_read", domain=[("question_id", "=", number)], fields=["text"])
        turn = cast(list[dict[str, Any]], turns)[0]
        self.assertEqual(turn["text"], "the short one, if the testers agree")
        call("launchplane.question", "message_post", ids=[number], body="They agree.", message_type="comment")
        call(
            "launchplane.decision",
            "create",
            vals_list=[{"question_id": number, "reading": "Use the short name.", "turn_id": turn["id"]}],
        )
        self.assertEqual(waiting_on(), {"id": number, "waiting_on": "you", "answer": False})
        refused = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/json/2/launchplane.question/action_confirm_reading", headers={"Authorization": f"Bearer {key}"}, json={"ids": [number]}
        )
        self.assertNotEqual(refused.status_code, 200)
        question.invalidate_recordset()
        context = {"current_id": False, "reading_id": question["reading_id"].id}
        with TestDecisions._session(director.ids[0]):  # pyright: ignore[reportPrivateUsage]
            question.with_context(context).action_confirm_reading()  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(waiting_on(), {"id": number, "waiting_on": "answered", "answer": "Use the short name."})
        number = cast(list[int], call("launchplane.question", "create", vals_list=[values]))[0]
        call("launchplane.question", "withdraw", ids=[number], reason="Settled in chat.")
        self.assertEqual(waiting_on(), {"id": number, "waiting_on": "withdrawn", "answer": False})
