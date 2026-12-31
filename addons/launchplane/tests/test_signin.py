import json
import os
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import api, fields, models
from odoo.addons.authentik_sso.tests.fixtures.id_tokens import AuthentikSigner, application_claims
from odoo.exceptions import AccessDenied, AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from requests import Session

from launchplane.down_alert import CHECKS_HEADER, CHECKS_STOPPED
from launchplane.instance import SITE_LANE_VARIABLE

from .. import controllers, home, signin
from ..client import is_client
from ..people import is_director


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

    def test_the_sign_in_redirect_says_when_checks_have_stopped(self) -> None:
        answers: list[str | None] = []
        for stopped in (False, True):
            with (
                patch.dict(os.environ, {"PLATFORM_INSTANCE": "prod"}),
                patch.object(home, "checks_have_stopped", return_value=stopped),
            ):
                answer = self.url_open("/authentik/login", headers={"X-Launchplane-Return-Path": "/"}, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(answer.status_code, HTTPStatus.SEE_OTHER)
            answers.append(answer.headers.get(CHECKS_HEADER))
        self.assertEqual(answers, [None, CHECKS_STOPPED])

    def test_the_door_opens_for_a_client_and_not_for_other_accounts(self) -> None:
        welcome = {
            "door-client": "launchplane.group_client",
            "door-staff": "launchplane.group_staff",
            "door-other": "base.group_user",
        }
        opened: list[str] = []
        for login, group in welcome.items():
            new_test_user(self.env, login=login, password=f"{login}-password", groups=group)
            self.authenticate(login, f"{login}-password")  # pyright: ignore[reportUnknownMemberType]
            answer = self.url_open("/launchplane/session")  # pyright: ignore[reportUnknownMemberType]
            if answer.status_code == HTTPStatus.NO_CONTENT:
                opened.append(login)
            else:
                self.assertEqual(answer.status_code, HTTPStatus.FORBIDDEN)
        self.assertEqual(opened, ["door-client"])
        self.authenticate("door-client", "door-client-password")  # pyright: ignore[reportUnknownMemberType]
        home = self.url_open("/odoo/launchplane-home", allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual((home.status_code, home.headers.get("Location")), (HTTPStatus.SEE_OTHER, "/odoo/launchplane-products"))
        signed_in = self.env["res.users"].search([("login", "=", "door-client")])["log_ids"]
        signed_in.flush_recordset()
        self.env.cr.execute("UPDATE res_users_log SET create_date = create_date - interval '25 hours'")  # pyright: ignore[reportUnknownMemberType]
        signed_in.invalidate_recordset()
        self.assertEqual(self.url_open("/launchplane/session").status_code, HTTPStatus.UNAUTHORIZED)  # pyright: ignore[reportUnknownMemberType]
        self.authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(self.url_open("/launchplane/session").status_code, HTTPStatus.UNAUTHORIZED)  # pyright: ignore[reportUnknownMemberType]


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
        state = {"access_token": "fixture-only", "state": json.dumps({"t": invitation})}
        # On the real page nobody is signed in, and what is still to be saved when a savepoint ends is saved as nobody.
        nobody: Any = api.Environment
        with patch.object(self.env.transaction, "default_env", nobody(self.env.cr, None, {})):
            return users._auth_oauth_signin(self.provider.id, validation, state)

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

    def _production(self) -> None:
        parameters: Any = self.env["ir.config_parameter"]
        parameters.set_str("authentik_sso.callback_mode", "existing_user")
        parameters.set_int("launchplane.production_provider", self.provider.id)
        self.provider["enabled"] = True

    def test_production_gives_only_the_companys_named_client_an_account(self) -> None:
        self._production()
        contact = self.env["res.partner"].create({"name": "Named Client", "email": "named@example.test"})
        product = self._name_client(contact.ids[0])
        theirs = self._name_client(self.env["res.partner"].create({"name": "Somebody else"}).ids[0], "Another company")
        users = self.env["res.users"].with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
        before = users.search_count([])
        verified: dict[str, object] = {"email_verified": True}
        refused: tuple[dict[str, object], ...] = (
            {"email": "named@example.test", "groups": []},
            {"email": "named@example.test", "groups": ["Somebody else"]},
            {"email": "stranger@example.test"},
            {"email": "named@example.test", "groups": ["Launchplane Clients", "Launchplane Staff"]},
            {"email": "named@example.test", "email_verified": False},
        )
        for claims in refused:
            with self.subTest(claims=claims), TestCase.assertRaises(self, AccessDenied):
                self._signin(**(verified | claims))
            self.assertEqual(users.search_count([]), before)
        self._signin(email="named@example.test", email_verified=True)
        client = contact["user_ids"]
        self.assertTrue(is_client(self.env(user=client.id, su=False)))
        self.assertEqual(self.env["launchplane.product"].with_user(client).search([]), product)
        with TestCase.assertRaises(self, AccessError):
            theirs.with_user(client).read(["name"])
        self._signin(email="named@example.test", email_verified=True, groups=["Launchplane Clients", "Launchplane Staff"])
        self.assertEqual(
            client["all_group_ids"], self.env.ref("launchplane.group_client")["all_implied_ids"], "The Client gained a group."
        )
        for groups, let_in in (([], False), (["Launchplane Clients"], True)):
            self._signin(email="named@example.test", email_verified=True, groups=groups)
            self.assertEqual(is_client(self.env(user=client.id, su=False)), let_in, f"Signed in with {groups}")

    def test_the_clients_group_never_changes_the_director(self) -> None:
        self._production()
        groups = "base.group_system,launchplane.group_director"
        director = cast(models.BaseModel, new_test_user(self.env, login="director@example.test", groups=groups))  # pyright: ignore[reportUnknownArgumentType]
        director.write({"email": "director@example.test"})
        self._name_client(director["partner_id"].id)
        before = director["group_ids"].ids
        claims: dict[str, object] = {"sub": "director-subject", "email": "director@example.test", "email_verified": True}
        with TestCase.assertRaises(self, AccessDenied):
            self._signin(**claims)
        self.assertEqual(self._signin(**(claims | {"groups": ["authentik Admins"]})), "director@example.test")
        self.assertEqual(self._signin(**claims), "director@example.test")
        self.assertEqual((director["group_ids"].ids, director["active"]), (before, True))

    def test_only_a_copy_lets_a_test_agent_in_and_gives_it_the_directors_roles(self) -> None:
        self._production()
        users = self.env["res.users"].with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
        roles = "base.group_system,launchplane.group_director"
        director = cast(models.BaseModel, new_test_user(self.env, login="director@example.test", groups=roles))  # pyright: ignore[reportUnknownArgumentType]
        parameters: Any = self.env["ir.config_parameter"]
        parameters.set_int("launchplane.production_admin", director.ids[0])
        address: dict[str, object] = {"email": "agent@example.test", "email_verified": True}
        named: dict[str, object] = {"sub": "agent", "preferred_username": "test-agent", "groups": [signin.TEST_AGENTS]}
        agent = named | address
        # Its address, and even its sign-in, already belong to somebody on the live site.
        clients = "base.group_user,launchplane.group_client"
        someone = cast(models.BaseModel, new_test_user(self.env, login="agent@example.test", groups=clients))  # pyright: ignore[reportUnknownArgumentType]
        before = users.search_count([])
        linked = {"oauth_provider_id": self.provider.id, "oauth_uid": "agent"}
        for shape in ({"active": True}, {"active": True} | linked, {"active": False} | linked):
            someone.write(shape)
            for claims in (agent, named, agent | {"groups": [signin.TEST_AGENTS, "Launchplane Clients"]}):
                with self.subTest(shape=shape, claims=claims), TestCase.assertRaises(self, AccessDenied):
                    self._signin(**claims)
            self.assertEqual((someone["active"], bool(someone["oauth_access_token"])), (shape["active"], False))
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "testing"}):
            for groups in ([], ["Launchplane Staff"], ["Somebody else"]):
                with self.subTest(groups=groups), TestCase.assertRaises(self, AccessDenied):
                    self._signin(**(named | {"groups": groups}))
            self.assertEqual(users.search_count([]), before)
            self.assertEqual([self._signin(**agent), self._signin(**agent)], ["test-agent", "test-agent"])
            account = users.search([("login", "=", "test-agent")])
            self.assertEqual((account["group_ids"], users.search_count([])), (director["group_ids"], before + 1))
            self.assertFalse(someone["active"])
            self.assertTrue(is_director(self.env(user=account.ids[0], su=False)))
        self.assertTrue(is_director(self.env(user=director.ids[0], su=False)))
        self.assertFalse(is_director(self.env(user=account.ids[0], su=False)))

    def test_a_test_agent_gets_no_billing_role_of_the_directors(self) -> None:
        self._production()
        groups = self.env["res.groups"]
        billing = groups.browse()
        for name in signin.BILLING_ROLES:
            role = self.env.ref(name, raise_if_not_found=False)
            if not role:
                module, _, label = name.partition(".")
                role = groups.create([{"name": label}])
                self.env["ir.model.data"].create([{"module": module, "name": label, "model": "res.groups", "res_id": role.ids[0]}])
            billing |= role
        manager = groups.create([{"name": "Billing manager", "implied_ids": [fields.Command.link(billing.ids[0])]}])
        director = cast(models.BaseModel, new_test_user(self.env, login="director@example.test", groups="base.group_system"))  # pyright: ignore[reportUnknownArgumentType]
        kept = director["group_ids"] | self.env.ref("launchplane.group_director")
        director.write({"group_ids": [fields.Command.set((kept | billing | manager).ids)]})
        parameters: Any = self.env["ir.config_parameter"]
        parameters.set_int("launchplane.production_admin", director.ids[0])
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "testing"}):
            self._signin(sub="agent", preferred_username="test-agent", groups=[signin.TEST_AGENTS])
        account = self.env["res.users"].search([("login", "=", "test-agent")])
        self.assertEqual(account["group_ids"], kept)
        self.assertFalse(account["all_group_ids"] & (billing | manager))
        self.assertEqual(director["group_ids"], kept | billing | manager)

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

    def test_a_copy_signs_in_through_its_own_application_and_no_other(self) -> None:
        site = "https://issuer.example.test/application/o/"
        access, signer = "fixture-only", AuthentikSigner("fixture-signing-key")
        self.provider.write({"auth_endpoint": f"{site}authorize/", "client_id": "copies"})
        self.env["ir.config_parameter"].create(
            [
                {"key": "launchplane.production_provider", "value": str(self.provider.id)},
                {"key": "launchplane.production_issuer", "value": f"{site}live/"},
            ]
        )
        users: Any = self.env["res.users"]
        with (
            patch.dict(os.environ, {SITE_LANE_VARIABLE: "preview"}),
            patch.object(Session, "request") as outbound,
            patch.object(type(users), "_auth_oauth_validate", side_effect=AccessDenied) as validate,
        ):
            outbound.return_value.json.return_value = signer.published_keys()
            for application, reaches_the_site in (("live", False), ("copies", True)):
                token = signer.id_token(application_claims(f"{site}{application}/", application, access))
                with TestCase.assertRaises(self, AccessDenied):
                    users.auth_oauth(self.provider.id, {"id_token": token, "access_token": access})
                self.assertEqual(validate.called, reaches_the_site)
