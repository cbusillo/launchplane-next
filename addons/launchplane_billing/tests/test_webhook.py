import base64
import hmac
import json
import os
import time
from unittest.mock import patch

from odoo.tests import HttpCase

ADDRESS = "/mail_resend_inbound/webhook"
SECRET = base64.b64encode(b"an invented secret for this test").decode()
LIVE = {"PLATFORM_INSTANCE": "prod", "RESEND_INBOUND_API_KEY": "fixture-key"}
CALL = json.dumps({"type": "email.received", "data": {"email_id": "fixture-email"}})


class TestWebhook(HttpCase):
    def _call(self, *, signed: bool) -> int:
        now = str(int(time.time()))
        told = f"fixture-call.{now}.{CALL}".encode()
        digest = base64.b64encode(hmac.digest(base64.b64decode(SECRET), told, "sha256")).decode()
        signature = digest if signed else "made-up"
        headers = {"Content-Type": "application/json", "svix-id": "fixture-call", "svix-timestamp": now}
        headers["svix-signature"] = f"v1,{signature}"
        return self.url_open(ADDRESS, data=CALL.encode(), headers=headers).status_code  # pyright: ignore[reportUnknownMemberType]

    def _listed(self) -> int:
        self.env.invalidate_all()
        return self.env["mail.resend.inbound"].search_count([])

    def test_only_resends_own_call_adds_an_email_to_the_list_and_only_once(self) -> None:
        with patch.dict(os.environ, LIVE | {"RESEND_INBOUND_WEBHOOK_SECRET": f"whsec_{SECRET}"}):
            self.assertEqual((self._call(signed=False), self._listed()), (401, 0))
            self.assertEqual((self._call(signed=True), self._listed()), (200, 1))
            self.assertEqual((self._call(signed=True), self._listed()), (200, 1))

    def test_without_its_secret_or_on_a_copy_the_address_is_not_there(self) -> None:
        secret = {"RESEND_INBOUND_WEBHOOK_SECRET": f"whsec_{SECRET}"}
        for settings in (LIVE, LIVE | secret | {"PLATFORM_INSTANCE": "testing"}, {"PLATFORM_INSTANCE": "prod"} | secret):
            with self.subTest(settings=sorted(settings)), patch.dict(os.environ, settings):
                self.assertEqual((self._call(signed=True), self._listed()), (404, 0))
