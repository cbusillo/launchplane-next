import json
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase

from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.http.router import root
from odoo.tests import HttpCase, TransactionCase
from pydantic import ValidationError
from requests import Response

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
        ):
            with self.subTest(who=who):
                self.assertEqual(self._find(who), {"status": "not_found"})

    def test_several_people_with_one_name_are_offered_by_name_and_none_is_picked(self) -> None:
        add_person(self.company, "Oda Marrowby")
        add_person(self.company, "Tamsin Marrowby", **{NICKNAMES: "Oda"})
        self.assertEqual(
            self._find("Oda"),
            {"status": "ambiguous", "near_match": False, "names": ["Odalys Quillfeather", "Tamsin Marrowby"]},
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
        self.assertEqual((found["person"]["call_them"], found["person"]["role"]), ("Perry", ""))
        add_person(self.company, "nameless@marrowby.example", email="nameless@marrowby.example")
        self.assertEqual(self._find("nameless@marrowby.example"), {"status": "not_found"})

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
        for record, names in ((self.odalys, ["name", "email", NICKNAMES]), (entry, ["external_id"])):
            for method, arguments in (
                ("read", {"ids": record.ids, "fields": names}),
                ("search_read", {"domain": [], "fields": names}),
            ):
                with self.subTest(model=record._name, method=method):  # pyright: ignore[reportPrivateUsage]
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
        without_database = cast(Any, root).nodb_routing_map.bind("").match("/people", method="POST")
        self.assertEqual(without_database[0].func.__name__, "unavailable")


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
        self._fill(facts)
        expected = [("Tam, Tammy", ["tamsin-codes"]), ("Perry", ["typed-here"])]
        self.assertEqual([self._facts(contact) for contact in (self.empty, self.typed)], expected)
        self.empty.write({NICKNAMES: "Tamsy"})
        again = self._fill(facts)
        self.assertEqual(again["tamsin"], ["nicknames kept", "GitHub name kept"])
        self.assertEqual(again["nobody-here"], ["no contact has this People ID"])
        self.assertEqual(self._facts(self.empty), ("Tamsy", ["tamsin-codes"]))

    def test_filling_never_takes_a_github_name_from_another_contact(self) -> None:
        result = self._fill([{"people_id": "tamsin", "github": "Typed-Here"}])
        self.assertEqual(result["tamsin"], ["GitHub name is on another contact"])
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
