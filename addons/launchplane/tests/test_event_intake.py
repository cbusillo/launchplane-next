import hashlib
import hmac
import json
import secrets
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from odoo.tests import HttpCase, tagged  # pyright: ignore[reportUnknownVariableType]

from launchplane.event_hint import EVENT_PATH
from launchplane.host_secrets import HostSecrets
from launchplane.judge import Work
from launchplane.record import Gate, Stands

from .. import event_intake
from ..reports import Product
from ..requests import MoveRequest, records
from ..store import RequestStore


@tagged("post_install", "-at_install")  # pyright: ignore[reportUntypedClassDecorator]
class TestSourceEvents(HttpCase):
    def test_receiver_strips_key_file_whitespace_keeps_one_wake_and_rejects_unrelated_workflows(self) -> None:
        admin = self.env.ref("base.user_admin")
        product = records(self.env, Product).create(
            {
                "name": "event-site",
                "client_id": admin["partner_id"].id,
                "responsible_id": admin.id,
                "description": {
                    "publisher": {
                        "repository": "owner/event",
                        "workflow": ".github/workflows/build.yml",
                        "image": "ghcr.io/owner/event",
                    }
                },
            }
        )
        payload = {
            "action": "completed",
            "repository": {"id": 12, "full_name": "owner/event"},
            "workflow_run": {"path": ".github/workflows/build.yml", "event": "push"},
        }
        secret = secrets.token_hex(32).encode("ascii")
        wakes = records(self.env, event_intake.SourceWake)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "webhook"
            path.write_bytes(b" \t" + secret + b"\r\n")
            with patch.object(event_intake, "SECRET", path):
                body = json.dumps(payload).encode()
                headers = {"Content-Type": "application/json", "X-GitHub-Event": "workflow_run"}
                self.assertEqual(self.url_open(EVENT_PATH, data=body, headers=headers).status_code, 401)  # pyright: ignore[reportUnknownMemberType]
                self.assertFalse(wakes.search([]))
                for candidate in (payload | {"workflow_run": {"path": "other.yml", "event": "push"}}, payload, payload):
                    body = json.dumps(candidate).encode()
                    signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
                    reply = self.url_open(EVENT_PATH, data=body, headers=headers | {"X-Hub-Signature-256": signature})  # pyright: ignore[reportUnknownMemberType]
                    self.assertEqual(reply.status_code, 202 if candidate == payload else 200)
                wake = wakes.search([])
                self.assertEqual(len(wake), 1)
                self.assertEqual(wake.repository, "owner/event")
                self.assertIsNotNone(event_intake.oldest_wake(self.env))
                with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
                    [first] = event_intake.pending_wakes(self.env.registry)
                    event_intake.finish_wake(self.env.registry, first, "Waiting for source")
                    self.assertFalse(event_intake.pending_wakes(self.env.registry))
                replay = self.url_open(EVENT_PATH, data=body, headers=headers | {"X-Hub-Signature-256": signature})  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(replay.status_code, 202)
                with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
                    [second] = event_intake.pending_wakes(self.env.registry)
                    event_intake.finish_wake(self.env.registry, first, "")
                    self.assertEqual(event_intake.pending_wakes(self.env.registry), [second])
                    event_intake.finish_wake(self.env.registry, second, "Waiting for the paused preview")
                    wake = records(self.env, MoveRequest).create(
                        {"product": product.name, "product_id": product.id, "lane": "preview-7", "work": Work.END_MAINTENANCE}
                    )
                    store = RequestStore(self.env.registry, Gate(HostSecrets()))
                    with patch.object(store, "transaction", side_effect=lambda: nullcontext(self.env)):
                        taken = store.take_up(wake.ids[0])
                        if taken is None:
                            raise AssertionError("The preview wake was not taken up.")
                        self.assertTrue(store.end(taken.attempt, Stands.DONE, None, None))
                    event_intake.finish_wake(self.env.registry, second, "The earlier read still saw the pause")
                    [third] = event_intake.pending_wakes(self.env.registry)
                    self.assertEqual(third.repository, second.repository)
                    self.assertNotEqual(third.version, second.version)
                self.assertEqual(self.url_open("/requests").status_code, 401)  # pyright: ignore[reportUnknownMemberType]
