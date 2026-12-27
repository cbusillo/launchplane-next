import json
import os
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from odoo import models
from odoo.addons.authentik_sso.tests.fixtures.id_tokens import AuthentikSigner, application_claims
from odoo.exceptions import AccessDenied
from odoo.tests import HttpCase, TransactionCase
from requests import Session

from .. import controllers


class TestProductionRoot(HttpCase):
    def test_signed_out_backend_root_answers_without_leaving_the_candidate(self) -> None:
        with patch.dict(os.environ, {"PLATFORM_INSTANCE": "prod"}):
            response = self.url_open("/", allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    def test_release_status_reads_the_revision_from_the_serving_build(self) -> None:
        with TemporaryDirectory() as fixture:
            revision = Path(fixture) / "revision"
            expected = "0123456789abcdef" * 2 + "01234567"
            with patch.object(controllers, "RELEASE_REVISION", revision):
                missing = self.url_open("/launchplane/release-status?revision=1")  # pyright: ignore[reportUnknownMemberType]
                revision.write_text(expected + "\n")
                answer = self.url_open("/launchplane/release-status?revision=1")  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(missing.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(answer.status_code, HTTPStatus.OK)
        self.assertEqual(answer.text, expected)


class TestClientSignin(TransactionCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.provider = cls.env["auth.oauth.provider"].create(
            {
                "name": "Authentik",
                "auth_endpoint": "https://id.example.test/authorize",
                "validation_endpoint": "https://id.example.test/userinfo",
                "body": "Company sign-in",
            }
        )

    def _name_client(self, contact_id: int, name: str = "Company product") -> models.BaseModel:
        return self.env["launchplane.product"].create(
            {
                "name": name,
                "client_id": contact_id,
                "responsible_id": self.env.ref("base.user_admin").id,
            }
        )

    def _signin(self, invitation: str | None = None, /, **claims: object) -> str:
        users: Any = self.env["res.users"]
        validation = {"sub": "new-company-subject", "name": "Provider display name", "groups": ["Launchplane Clients"], **claims}
        return users._auth_oauth_signin(
            self.provider.id, validation, {"access_token": "fixture-only", "state": json.dumps({"t": invitation})}
        )

    def test_first_verified_signin_uses_one_named_contact_across_products(self) -> None:
        partners = self.env["res.partner"]
        contact = partners.create({"name": "Recorded Client", "email": "Client@Example.Test", "phone": "5550100"})
        partners.create({"name": "Unrelated contact", "email": contact["email"]})
        products = self._name_client(contact.ids[0]) | self._name_client(contact.ids[0], "Second company product")
        count = partners.search_count([])
        login = self._signin(email="client@example.test", email_verified=True)
        self.assertEqual(self._signin(email="client@example.test", email_verified=True), login)
        user = self.env["res.users"].search([("login", "=", login)])
        self.assertEqual(user["partner_id"], contact)
        self.assertIn(self.env.ref("launchplane.group_client"), user["all_group_ids"])
        self.assertCountEqual(products.with_user(user).search([]).ids, products.ids)
        self.assertEqual(
            (contact["name"], contact["email"], contact["phone"]), ("Recorded Client", "Client@Example.Test", "5550100")
        )
        self.assertEqual(partners.search_count([]), count)

    def test_failed_first_signin_creates_neither_contact_nor_user(self) -> None:
        partners = self.env["res.partner"].with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
        users = self.env["res.users"].with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
        for email in ("ambiguous@example.test", "ambiguous@example.test", "unverified@example.test"):
            partner = partners.create({"name": "Named Client", "email": email})
            self._name_client(partner.ids[0], f"Product for {partner.id}")
        partners.create({"name": "Never named", "email": "outside@example.test"})
        before = (partners.search_count([]), users.search_count([]))
        for claims in (
            {"email": "outside@example.test", "email_verified": True},
            {"email": "ambiguous@example.test", "email_verified": True},
            {"email": "unverified@example.test", "email_verified": False},
            {"preferred_username": "unverified@example.test", "email_verified": True},
        ):
            with self.subTest(claims=claims), TestCase.assertRaises(self, AccessDenied):
                self._signin(**claims)
            self.assertEqual((partners.search_count([]), users.search_count([])), before)

    def test_invitation_must_name_the_matched_contact(self) -> None:
        partners = self.env["res.partner"]
        named: Any = partners.create({"name": "Client", "email": "invited-client@example.test"})
        unrelated: Any = partners.create({"name": "Other contact", "email": "other-invite@example.test"})
        self._name_client(named.id)
        named.signup_prepare()
        unrelated.signup_prepare()
        before = partners.search_count([])
        # noinspection PyProtectedMember
        with TestCase.assertRaises(self, AccessDenied):
            self._signin(unrelated._generate_signup_token(), email=named.email, email_verified=True)
        self.assertFalse(unrelated.user_ids | named.user_ids)
        # noinspection PyProtectedMember
        login = self._signin(named._generate_signup_token(), email=named.email, email_verified=True)
        self.assertEqual(self.env["res.users"].search([("login", "=", login)])["partner_id"], named)
        self.assertEqual(partners.search_count([]), before)

    def test_production_refuses_another_provider_before_lookup(self) -> None:
        alternate = self.env["auth.oauth.provider"].create(
            {
                "name": "Alternate",
                "auth_endpoint": "https://other.example.test/authorize",
                "validation_endpoint": "https://other.example.test/userinfo",
                "body": "Alternate sign-in",
            }
        )
        self.env["ir.config_parameter"].create({"key": "launchplane.production_provider", "value": str(self.provider.id)})
        users: Any = self.env["res.users"]
        with patch.object(Session, "request") as outbound, TestCase.assertRaises(self, AccessDenied):
            users.auth_oauth(alternate.id, {"access_token": "fixture-only"})
        outbound.assert_not_called()

    def test_production_accepts_keys_only_from_the_configured_authentik_application(self) -> None:
        site = "https://issuer.example.test/application/o/"
        issuer, audience, access = f"{site}launchplane/", "launchplane", "fixture-only"
        self.provider.write({"auth_endpoint": f"{site}authorize/", "client_id": audience})
        self.env["ir.config_parameter"].create(
            [
                {"key": "launchplane.production_provider", "value": str(self.provider.id)},
                {"key": "launchplane.production_issuer", "value": issuer},
            ]
        )
        signer = AuthentikSigner("fixture-signing-key")
        users: Any = self.env["res.users"]
        with patch.object(Session, "request") as outbound:
            another_app = signer.id_token(application_claims(f"{site}another/", audience, access))
            with TestCase.assertRaises(self, AccessDenied):
                users.auth_oauth(self.provider.id, {"id_token": another_app, "access_token": access})
            outbound.assert_not_called()

            outbound.return_value.json.return_value = signer.published_keys()
            valid = signer.id_token(application_claims(issuer, audience, access))
            with (
                patch.object(type(users), "_auth_oauth_validate", side_effect=AccessDenied) as validate,
                TestCase.assertRaises(self, AccessDenied),
            ):
                users.auth_oauth(self.provider.id, {"id_token": valid, "access_token": access})
            validate.assert_called_once_with(self.provider.id, access)
            outbound.assert_called_once()
            self.assertEqual(outbound.call_args_list[0].kwargs["url"], f"{issuer}jwks/")
