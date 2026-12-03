import json
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from jwt import PyJWKClient
from odoo import models
from odoo.exceptions import AccessDenied
from odoo.tests import TransactionCase
from requests import Session

from ..signin import ensure_token_pair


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

    def test_production_requires_a_signed_current_token_pair_for_the_configured_app(self) -> None:
        issuer, audience, access = "https://issuer.example.test/app/", "production", "fixture-only"
        key = generate_private_key(public_exponent=65537, key_size=2048)
        different_key = generate_private_key(public_exponent=65537, key_size=2048)
        public = jwt.get_algorithm_by_name("RS256").to_jwk(key.public_key(), as_dict=True)
        jwks = {"keys": [dict(public, kid="signing")]}
        claims = {
            "iss": issuer,
            "aud": audience,
            "exp": datetime.now(UTC) + timedelta(minutes=10),
            "at_hash": urlsafe_b64encode(sha256(access.encode()).digest()[:16]).rstrip(b"=").decode(),
        }
        header = {"kid": "signing"}
        valid = jwt.encode(claims, key, algorithm="RS256", headers=header)
        changed_claims = {
            "another issuer": {"iss": "https://other.example.test/"},
            "another audience": {"aud": "launchplane-beds"},
            "expired assertion": {"exp": datetime.now(UTC) - timedelta(minutes=1)},
        }
        refusals: dict[str, tuple[str, str]] = {
            "access token alone": ("", access),
            "wrong signing key": (jwt.encode(claims, different_key, algorithm="RS256", headers=header), access),
            "another access token": (valid, "unpaired-token"),
        }
        for case, change in changed_claims.items():
            refusals[case] = (jwt.encode(claims | change, key, algorithm="RS256", headers=header), access)
        with patch.object(PyJWKClient, "fetch_data", return_value=jwks):
            ensure_token_pair(issuer, audience, valid, access)
            for case, (identity, supplied_access) in refusals.items():
                with self.subTest(case=case), TestCase.assertRaises(self, AccessDenied):
                    ensure_token_pair(issuer, audience, identity, supplied_access)
