import re
import sys
from contextlib import AbstractContextManager, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from random import SystemRandom
from runpy import run_path
from secrets import choice, token_hex
from string import ascii_letters, digits
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from typing import LiteralString
from unittest import TestCase
from unittest.mock import patch

from odoo import fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, TransactionCase
from odoo.tools import SQL
from psycopg2 import errorcodes, errors
from werkzeug.datastructures import Headers

from launchplane.odoo import CURRENT_SCHEMA, DATABASE_SCAN, MODEL_CREDENTIALS, SCRUB_URLS
from launchplane.record import CarriesASecret
from launchplane.secret_scan import CONFIG, GITLEAKS, LineCounter, SecretScanUnavailable, scan_fields

from .. import decisions
from ..requests import records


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


def copy_sample(value: str, stream: LineCounter) -> None:
    stream.write((value + "\n").encode())


class TestDecisions(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.director = self._user("director", "base.group_user", "launchplane.group_director")
        self.agent = self._user("agent", "launchplane.group_agent")
        self.questions = records(self.env, decisions.Question).with_user(self.agent)
        self.decisions = records(self.env, decisions.Decision).with_user(self.agent)
        self.question = self.questions.create({"subject": "Pick a name", "recommendation": "Use the shorter name", "step": "41"})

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

    def test_answer_refuses_a_credential_in_the_recommendation_before_saving_a_turn(self) -> None:
        question = self.questions.create(
            {"subject": "Pick a name", "recommendation": f"Authorization: Bearer {invented_token(42)}", "step": "41"}
        ).with_user(self.director)
        with self._session(self.director.ids[0]), TestCase.assertRaises(self, UserError):
            question.action_answer("Agree.")
        self.assertFalse(records(self.env, decisions.Turn).sudo().search([("session", "=", str(question.id))]))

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

    def test_a_build_check_refuses_data_with_a_module_or_column_the_build_cannot_load(self) -> None:
        def check() -> None:
            with TemporaryDirectory() as folder:
                script = Path(folder) / "schema.py"
                script.write_text(CURRENT_SCHEMA)
                run_path(str(script), init_globals={"env": self.env})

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

    def test_agent_cannot_forge_state_or_edit_another_agents_proposal(self) -> None:
        values = {"question_id": self.question.id, "reading": "Use the release name"}
        proposal = self.decisions.create(values)
        proposal.write({"reading": "Use the testing release name"})
        self.assertEqual(proposal["reading"], "Use the testing release name")
        for forbidden in (
            {"state": "decided"},
            {"confirmed_by": self.director.id},
            {"question_id": self.question.id},
            {"span_start": 0, "span_end": 1},
            {"predecessor_id": proposal.id},
        ):
            with self.subTest(fields=tuple(forbidden)), TestCase.assertRaises(self, AccessError):
                proposal.write(forbidden)
        with TestCase.assertRaises(self, AccessError):
            self.decisions.create(values | {"state": "decided"})
        other = self._user("other-agent", "launchplane.group_agent")
        with TestCase.assertRaises(self, AccessError):
            proposal.with_user(other).write({"reading": "Altered by someone else"})
        self.assertEqual(proposal["status"], "proposed")

    def test_answer_requires_the_directors_own_live_non_bearer_session(self) -> None:
        question = self.question.with_user(self.director)
        with TestCase.assertRaises(self, AccessError):
            question.action_answer("No session")
        admin = self.env.ref("base.user_admin")
        for record, uid, bearer in (
            (self.question, self.agent.ids[0], None),
            (self.question.with_user(admin), admin.ids[0], None),
            (question, self.agent.ids[0], None),
            (question, self.director.ids[0], "Bearer machine-fixture"),
            (question, self.director.ids[0], ""),
            (question.sudo(), self.director.ids[0], None),
        ):
            with (
                self.subTest(uid=uid, bearer=bool(bearer), sudo=record.env.su),
                self._session(uid, bearer),
                TestCase.assertRaises(self, AccessError),
            ):
                record.action_answer("Forged answer")
        with self._session(self.director.ids[0]):
            question.action_answer("Authorized answer")

    def test_answer_dialog_carries_the_number_scope_and_recommendation(self) -> None:
        product = self.env["launchplane.product"].create(
            {"name": "release-notes", "client_id": self.director["partner_id"].id, "responsible_id": self.director.id}
        )
        product_question = self.questions.create(
            {"subject": "When to publish?", "recommendation": "After the review", "product_id": product.id}
        )
        wizards = records(self.env, decisions.Answer).with_user(self.director)
        with self._session(self.director.ids[0]):
            for question in (self.question | product_question).with_user(self.director):
                with self.subTest(question=question.id):
                    wizard = wizards.browse(question.action_open_answer()["res_id"])
                    self.assertEqual(wizard["question_number"], question.id)
                    for field in ("product_id", "step", "recommendation"):
                        self.assertEqual(wizard[field], question[field])

    def test_confirm_keeps_the_exact_selected_code_points_and_private_context(self) -> None:
        prefix = "🚀 Other text: "
        exact = '  excat "word"\nwith an accent é  '
        turn, _ = self._capture(prefix + exact + " another voice")
        proposal = self.decisions.create(
            {"question_id": self.question.id, "reading": "First name", "alternatives": "Second name", "ambiguous": True}
        )
        self.assertEqual(proposal["status"], "needs_confirming")
        self.assertFalse(self.question.with_user(self.director)["current_id"])
        start, end = len(prefix), len(prefix) + len(exact)
        confirmed = proposal.with_user(self.director)
        reviewed = confirmed["proposal_version"]
        with self._session(self.agent.ids[0]), TestCase.assertRaises(self, AccessError):
            proposal.action_confirm(turn.ids[0], start, end, reviewed)
        proposal.write({"reading": "A different first name"})
        with self._session(self.director.ids[0]):
            with TestCase.assertRaises(self, UserError):
                confirmed.action_confirm(turn.ids[0], start, end, reviewed)
            opened = confirmed.action_open_confirm()
            wizard = records(self.env, decisions.Answer).with_user(self.director).browse(opened["res_id"])
            review = Form(wizard, view="launchplane.view_answer_form")
            review.turn_id = turn.with_user(self.director)
            review.save()
            self.assertFalse(wizard["preview"])
            with TestCase.assertRaises(self, ValidationError):
                wizard.action_save()
            self.assertEqual(confirmed["status"], "needs_confirming")
            wizard.write({"span_start": start, "span_end": end})
            wizard.action_save()
        self.assertEqual(confirmed["quote"], exact)
        self.assertEqual(confirmed["confirmed_by"], self.director)
        self.assertEqual(confirmed["status"], "decided")
        self.assertEqual(self.question.with_user(self.director)["current_id"], confirmed)
        with TestCase.assertRaises(self, AccessError):
            proposal.write({"reading": "Changed after confirmation"})
        with TestCase.assertRaises(self, AccessError):
            turn.with_user(self.agent).read(["text"])
        self.assertNotIn(exact, str(turn.display_name))
        self.assertTrue({"turn_id", "span_start", "span_end", "quote"}.isdisjoint(proposal.fields_get()))

    def test_change_adds_a_decision_without_rewriting_the_closed_answer(self) -> None:
        question = self.question.with_user(self.director)
        exact = "  First ansewr\nwith space  "
        with self._session(self.director.ids[0]):
            first = self.decisions.with_user(self.director).browse(question.action_answer(exact)["res_id"])
            with TestCase.assertRaises(self, UserError):
                question.action_answer("Repeated answer")
        proposal = self.decisions.create({"question_id": question.id, "reading": "Change the name"})
        proposal.flush_recordset(["predecessor_id"])
        duplicate = errors.lookup(errorcodes.UNIQUE_VIOLATION)
        with TestCase.assertRaises(self, duplicate), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE launchplane_decision SET state = 'decided' WHERE id = %s", (proposal.id,))  # pyright: ignore[reportUnknownMemberType]
        self.env.cr.execute("UPDATE launchplane_decision SET predecessor_id = %s WHERE id = %s", (first.id, proposal.id))  # pyright: ignore[reportUnknownMemberType]
        proposal.invalidate_recordset(["predecessor_id"], flush=False)
        first.invalidate_recordset(["status", "successor_id", "successor_ids"])
        self.assertEqual(first["status"], "decided")
        self.assertFalse(first["successor_id"])
        with self._session(self.director.ids[0]):
            second = self.decisions.with_user(self.director).browse(
                question.action_change_answer("Second answer", first.ids[0])["res_id"]
            )
            with TestCase.assertRaises(self, UserError):
                question.action_change_answer("Stale change", first.ids[0])
        self.assertEqual(first["status"], "replaced")
        self.assertEqual(first["quote"], exact)
        self.assertEqual(first["successor_id"], second)
        self.assertEqual(second["predecessor_id"], first)
        with TestCase.assertRaises(self, duplicate), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE launchplane_decision SET state = 'decided' WHERE id = %s", (proposal.id,))  # pyright: ignore[reportUnknownMemberType]

    def test_clients_read_only_their_product_and_cannot_read_turns(self) -> None:
        clients = [self._user(name, "launchplane.group_client") for name in ("first-client", "second-client")]
        products = self.env["launchplane.product"].create(
            [
                {"name": client["name"], "client_id": client["partner_id"].id, "responsible_id": self.director.id}
                for client in clients
            ]
        )
        questions = self.questions.create(
            [{"subject": "Which name?", "recommendation": "The short name", "product_id": product.id} for product in products]
        )
        with self._session(self.director.ids[0]):
            answered = [row.action_answer("The short name") for row in questions.with_user(self.director)]
            self.question.with_user(self.director).action_answer("Private step answer")
        for client, action in zip(clients, answered, strict=True):
            visible = self.decisions.with_user(client).search([])
            self.assertEqual(visible.ids, [action["res_id"]])
            self.assertTrue({"turn_id", "span_start", "span_end", "quote"}.isdisjoint(visible.fields_get()))

    def test_turn_cannot_be_changed_or_deleted_by_sql(self) -> None:
        turn, _ = self._capture("Original source")
        immutable = errors.lookup(errorcodes.RAISE_EXCEPTION)
        with TestCase.assertRaises(self, immutable), self.env.cr.savepoint():
            self.env.cr.execute("UPDATE launchplane_turn SET text = %s WHERE id = %s", ("Different source", turn.id))  # pyright: ignore[reportUnknownMemberType]
        with TestCase.assertRaises(self, immutable), self.env.cr.savepoint():
            self.env.cr.execute("DELETE FROM launchplane_turn WHERE id = %s", (turn.id,))  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(turn["text"], "Original source")
