import json
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.http.router import root
from odoo.tests import HttpCase, TransactionCase
from pydantic import ValidationError
from requests import Response

from .. import people_lookup
from ..people import SEAT
from ..people_lookup import NICKNAMES, fill_contacts
from .test_seats import api_key


def add_person(company: models.BaseModel, name: str, *, people_id: str = "", github: str = "", **values: object) -> models.BaseModel:
    person = company.create([{"name": name, "parent_id": company.id, **values}])
    for system, identifier in (("people", people_id), ("github", github)):
        if identifier:
            # noinspection PyUnresolvedReferences
            person.set_external_id(system, identifier)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    return person


class TestPeopleLookup(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.company = self.env["res.partner"].create({"name": "Invented Boats"})
        self.odalys = add_person(
            self.company,
            "Odalys Quillfeather",
            people_id="odalys-q",
            github="odalys-codes",
            function="Shop manager",
            email="odalys@quillfeather.example",
            phone="+1 555 010 0199",
            street="1 Invented Way",
            comment="Internal remark",
            launchplane_private_notes="Private remark",
            **{NICKNAMES: "Oda, Captain Q"},
        )
        self.seat = self._user("lookup-seat", SEAT)
        self.headers = {"Authorization": f"Bearer {api_key(self.seat)}"}

    def _user(self, login: str, group: str) -> models.BaseModel:
        return self.env["res.users"].create(
            {"name": login, "login": login, "group_ids": [fields.Command.set(self.env.ref(group).ids)]}
        )

    def _ask(self, headers: dict[str, str] | None = None, **body: object) -> Response:
        return self.url_open("/people", headers=self.headers if headers is None else headers, json=body, method="POST")  # pyright: ignore[reportUnknownMemberType]

    def _find(self, who: str) -> dict[str, Any]:
        response = self._ask(who=who)
        self.assertEqual(response.status_code, HTTPStatus.OK, response.text)
        return response.json()

    def test_every_way_of_naming_a_person_finds_them_and_returns_only_the_agreed_facts(self) -> None:
        admin = self.env.ref("base.user_admin")
        self.env["launchplane.product"].create(
            [{"name": "quillfeather-site", "client_id": self.odalys.id, "responsible_id": admin.id}]
        )
        for who in (
            "Odalys Quillfeather",
            "  odalys   QUILLFEATHER ",
            "Captain Q",
            "odalys-codes",
            "@Odalys-Codes",
            "Odalys@Quillfeather.example",
            "odalys-q",
            "people:odalys-q",
        ):
            with self.subTest(who=who):
                self.assertEqual(
                    self._find(who),
                    {
                        "status": "matched",
                        "near_match": False,
                        "person": {
                            "name": "Odalys Quillfeather",
                            "call_them": "Oda",
                            "role": "Shop manager",
                            "company": "Invented Boats",
                            "github": "odalys-codes",
                            "client_of": ["quillfeather-site"],
                        },
                    },
                )

    def test_a_misspelling_is_reported_as_a_near_match_and_a_stranger_with_the_same_surname_is_not_found(self) -> None:
        for who in ("Odalis Quilfeather", "Odlays", "Quillfeather"):
            with self.subTest(who=who):
                found = self._find(who)
                self.assertEqual((found["status"], found["near_match"]), ("matched", True))
                self.assertEqual(found["person"]["name"], "Odalys Quillfeather")
        for who in (
            "Bertrand Quillfeather",
            "odalis@quillfeather.example",
            "@odalis-codes",
            "people:odalis-q",
            "people:",
            "@",
            "?!",
            "Oda Lys",
        ):
            with self.subTest(who=who):
                self.assertEqual(self._find(who), {"status": "not_found"})

    def test_several_people_with_one_name_are_offered_by_name_and_none_is_picked(self) -> None:
        add_person(self.company, "Oda Marrowby")
        add_person(self.company, "Tamsin Marrowby", **{NICKNAMES: "Oda"})
        self.assertEqual(
            self._find("Oda"),
            {"status": "ambiguous", "near_match": False, "names": ["Oda Marrowby", "Odalys Quillfeather", "Tamsin Marrowby"]},
        )
        self.assertEqual(
            self._find("Marowby"), {"status": "ambiguous", "near_match": True, "names": ["Oda Marrowby", "Tamsin Marrowby"]}
        )

    def test_an_email_or_phone_number_typed_into_another_field_is_not_returned(self) -> None:
        add_person(
            self.company,
            "Peregrine Marrowby",
            function="Call 555-010-0142",
            email="peregrine@marrowby.example",
            **{NICKNAMES: "peregrine@marrowby.example, Perry"},
        )
        found = self._find("peregrine@marrowby.example")
        self.assertEqual((found["person"]["call_them"], found["person"]["role"]), ("Perry", "Call"))
        add_person(self.company, "nameless@marrowby.example", email="nameless@marrowby.example")
        self.assertEqual(self._find("nameless@marrowby.example")["person"]["name"], "Unnamed contact")
        self.assertEqual(self._find("Unnamed contact"), {"status": "not_found"})
        add_person(self.company, "Thaddeus Marrowby (555/010/0177)", people_id="thaddeus")
        self.assertEqual(self._find("thaddeus")["person"]["name"], "Thaddeus Marrowby")

    def test_a_github_name_with_a_long_number_is_returned_whole(self) -> None:
        add_person(self.company, "Isolde Marrowby", github="isolde12345678")
        self.assertEqual(self._find("Isolde Marrowby")["person"]["github"], "isolde12345678")

    def test_a_one_word_people_id_does_not_hide_someone_with_that_first_name(self) -> None:
        add_person(self.company, "Corwin Marrowby", people_id="corwin")
        add_person(self.company, "Corwin Quillfeather")
        self.assertEqual(self._find("corwin")["names"], ["Corwin Marrowby", "Corwin Quillfeather"])
        self.assertEqual(self._find("people:corwin")["person"]["name"], "Corwin Marrowby")

    def test_two_email_addresses_in_one_search_find_nobody(self) -> None:
        self.assertEqual(self._find("stranger@marrowby.example, odalys@quillfeather.example"), {"status": "not_found"})

    def test_an_id_kept_from_a_merged_contact_still_finds_the_person(self) -> None:
        self.env["external.id"].create(
            [
                {
                    "res_model": "res.partner",
                    "res_id": self.odalys.id,
                    "system_id": self.env.ref("launchplane.external_system_github").id,
                    "resource": "alternate",
                    "external_id": "odalys-old",
                }
            ]
        )
        found = self._find("@odalys-old")
        self.assertEqual((found["status"], found["person"]["github"]), ("matched", "odalys-codes"))

    def test_only_a_seat_can_look_people_up(self) -> None:
        for group in ("launchplane.group_client", "launchplane.group_staff", "launchplane.group_turn_capture", "base.group_system"):
            with self.subTest(group=group):
                other = self._user(f"lookup-{group}", group)
                refused = self._ask({"Authorization": f"Bearer {api_key(other)}"}, who="Oda")
                self.assertEqual(refused.status_code, HTTPStatus.FORBIDDEN, refused.text)
                self.assertNotIn("Odalys", refused.text)
        self.assertEqual(self._ask({}, who="Oda").status_code, HTTPStatus.UNAUTHORIZED)

    def test_a_seat_reads_no_contact_or_external_id_through_json2(self) -> None:
        entry = self.odalys["external_ids"][:1]
        private = ["name", "email", "phone", "street", "comment", "launchplane_private_notes", NICKNAMES]
        for record, name in [*((self.odalys, name) for name in private), (entry, "external_id")]:
            for method, arguments in (
                ("read", {"ids": record.ids, "fields": [name]}),
                ("search_read", {"domain": [], "fields": [name]}),
            ):
                with self.subTest(model=record._name, field=name, method=method):  # pyright: ignore[reportPrivateUsage]
                    refused = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                        f"/json/2/{record._name}/{method}",  # pyright: ignore[reportPrivateUsage]
                        headers=self.headers,
                        json=arguments,
                        method="POST",
                    )
                    self.assertEqual(refused.status_code, HTTPStatus.FORBIDDEN, refused.text)

    def test_a_lookup_that_was_not_answered_never_looks_like_nobody_was_found(self) -> None:
        bodies: list[dict[str, Any]] = [{}, {"who": " "}, {"who": ["Oda"]}, {"who": "Oda", "fields": ["email"]}]
        for body in bodies:
            with self.subTest(body=body):
                refused = self._ask(None, **body)
                self.assertEqual(refused.status_code, HTTPStatus.UNPROCESSABLE_ENTITY, refused.text)
                self.assertNotIn("status", refused.json())
        with patch.object(people_lookup, "look_up", side_effect=ValueError("odalys@quillfeather.example")):
            failed = self._ask(None, who="Oda")
        self.assertEqual(failed.status_code, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.assertNotIn("quillfeather", failed.text)
        endpoint, arguments = cast(Any, root).nodb_routing_map.bind("").match("/people", method="POST")
        self.assertEqual(endpoint(**arguments).status_code, HTTPStatus.SERVICE_UNAVAILABLE)


class TestContactFill(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        company = self.env["res.partner"].create({"name": "Marrowby Sails"})
        self.empty = add_person(company, "Tamsin Marrowby", people_id="tamsin")
        self.typed = add_person(company, "Peregrine Marrowby", people_id="peregrine", github="typed-here", **{NICKNAMES: "Perry"})

    def _fill(self, facts: list[dict[str, object]]) -> dict[str, list[str]]:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "people.json"
            path.write_text(json.dumps(facts))
            return fill_contacts(self.env, path)

    @staticmethod
    def _facts(contact: models.BaseModel) -> tuple[str, list[str]]:
        contact.invalidate_recordset()
        entries = contact["external_ids"].filtered_domain([("system_id.code", "=", "github")])
        return contact[NICKNAMES], entries.mapped("external_id")

    def test_filling_twice_changes_nothing_and_keeps_what_a_person_typed(self) -> None:
        facts: list[dict[str, object]] = [
            {"people_id": "tamsin", "nicknames": ["Tam", "Tammy"], "github": "tamsin-codes"},
            {"people_id": "peregrine", "nicknames": ["Falcon"], "github": "from-the-file"},
            {"people_id": "nobody-here", "nicknames": ["Ghost"]},
        ]
        contacts = self.env["res.partner"].search_count([])
        self._fill(facts)
        self.assertEqual(self.env["res.partner"].search_count([]), contacts)
        expected = [("Tam, Tammy", ["tamsin-codes"]), ("Perry", ["typed-here"])]
        self.assertEqual([self._facts(contact) for contact in (self.empty, self.typed)], expected)
        rewritten = AssertionError("The second run wrote to a contact.")
        partner, external = (self.env.registry[name] for name in ("res.partner", "external.id"))
        with (
            patch.object(partner, "write", side_effect=rewritten),
            patch.object(external, "write", side_effect=rewritten),
            patch.object(external, "create", side_effect=rewritten),
        ):
            self._fill(facts)
        self.assertEqual([self._facts(contact) for contact in (self.empty, self.typed)], expected)

    def test_a_blank_nickname_in_the_file_is_not_written(self) -> None:
        with patch.object(self.env.registry["res.partner"], "write", side_effect=AssertionError("A blank nickname was written.")):
            self._fill([{"people_id": "tamsin", "nicknames": ["", " "]}])

    def test_a_duplicated_contact_does_not_take_the_nicknames_along(self) -> None:
        self.assertFalse(self.typed.copy()[NICKNAMES])

    def test_filling_never_takes_a_github_name_from_another_contact(self) -> None:
        result = self._fill([{"people_id": "tamsin", "github": " @Typed-Here "}])
        self.assertTrue(result["tamsin"])
        self.assertEqual([self._facts(contact)[1] for contact in (self.empty, self.typed)], [[], ["typed-here"]])

    def test_a_file_with_private_details_is_refused_without_repeating_them(self) -> None:
        with cast(TestCase, self).assertRaises(ValidationError) as refused:
            self._fill([{"people_id": "tamsin", "notes": "Private remark"}])
        self.assertNotIn("Private remark", str(refused.exception))

    def test_a_client_cannot_read_what_people_call_them(self) -> None:
        group = self.env.ref("launchplane.group_client")
        client = self.env["res.users"].create(
            {"name": "client", "login": "nickname-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        own = client["partner_id"]
        own.write({NICKNAMES: "Blunt nickname"})
        self.assertEqual(own.with_user(client).read(["name"])[0]["name"], "client")
        with cast(TestCase, self).assertRaises(AccessError):
            own.with_user(client).read([NICKNAMES])
