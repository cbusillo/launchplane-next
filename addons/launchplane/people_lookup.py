import re
import unicodedata
from dataclasses import dataclass
from difflib import get_close_matches
from http import HTTPStatus
from pathlib import Path
from typing import Literal, Self, cast

from odoo import api, http, models
from odoo.tools.mail import email_normalize_all  # pyright: ignore[reportUnknownVariableType]
from pydantic import BaseModel, ConfigDict, TypeAdapter

from .controllers import bearer_post, current, json_response
from .people import is_seat

NICKNAMES = "launchplane_nicknames"
EMAIL_OR_PHONE = re.compile(r"[^\s@]+@[^\s@]+|\d(?:[\s().-]*\d){6,}")
CLOSE_ENOUGH = 0.75


def shown(value: str | Literal[False]) -> str:
    text = (value or "").strip()
    return "" if EMAIL_OR_PHONE.search(text) else text


def words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(letter for letter in folded if not unicodedata.combining(letter))
    return re.findall(r"[^\W_]+", plain)


def split_nicknames(value: str | Literal[False]) -> list[str]:
    return [name for part in (value or "").split(",") if (name := part.strip())]


def outside_id(contact: models.BaseModel, system: str) -> str:
    for entry in contact["external_ids"]:
        if entry["system_id"]["code"] == system and entry["resource"] == "default":
            return str(entry["external_id"])
    return ""


@dataclass(frozen=True)
class Person:
    contact: models.BaseModel
    name: str
    nicknames: list[str]
    github: str
    people_id: str

    @classmethod
    def read(cls, contact: models.BaseModel) -> Self:
        return cls(
            contact=contact,
            name=shown(contact["name"]),
            nicknames=split_nicknames(contact[NICKNAMES]),
            github=outside_id(contact, "github"),
            people_id=outside_id(contact, "people"),
        )

    def is_called(self, query: str) -> bool:
        asked = query.casefold()
        if asked.startswith("people:"):
            return asked == f"people:{self.people_id}".casefold() != "people:"
        if asked.startswith("@"):
            return asked == f"@{self.github}".casefold() != "@"
        if "@" in asked:
            return not set(email_normalize_all(query)).isdisjoint(email_normalize_all(self.contact["email"] or ""))
        if asked in (self.people_id.casefold(), self.github.casefold()):
            return True
        return bool(words(query)) and any("".join(words(query)) == "".join(words(name)) for name in (self.name, *self.nicknames))

    def is_nearly_called(self, query: str) -> bool:
        known = words(" ".join((self.name, *self.nicknames)))
        asked = words(query)
        return bool(asked) and all(get_close_matches(word, known, 1, CLOSE_ENOUGH) for word in asked)

    def describe(self) -> dict[str, object]:
        company = self.contact["commercial_partner_id"]
        products = self.contact.env["launchplane.product"].search([("client_id", "=", self.contact.id)])
        return {
            "name": self.name,
            "call_them": next((name for each in self.nicknames if (name := shown(each))), self.name),
            "role": shown(self.contact["function"]),
            "company": shown(company["name"]) if company != self.contact else "",
            "github": shown(self.github),
            "client_of": products.mapped("name"),
        }


def look_up(env: api.Environment, query: str) -> dict[str, object]:
    contacts = env["res.partner"].sudo().search([("type", "=", "contact")])
    people = [person for contact in contacts if (person := Person.read(contact)).name]
    found = [person for person in people if person.is_called(query)]
    near = not found and "@" not in query and not query.casefold().startswith("people:")
    if near:
        found = [person for person in people if person.is_nearly_called(query)]
    if not found:
        return {"status": "not_found"}
    if len(found) > 1:
        return {"status": "ambiguous", "near_match": near, "names": sorted(person.name for person in found)}
    return {"status": "matched", "near_match": near, "person": found[0].describe()}


class PeopleLookup(http.Controller):
    @http.route("/<any(people):_collection>", type="http", auth="none", methods=["POST"], csrf=False, save_session=False)
    def unavailable(self, _collection: str) -> http.Response:
        return json_response({"error": "Launchplane cannot read Contacts."}, HTTPStatus.SERVICE_UNAVAILABLE)

    # A search can hold an email address, and Odoo logs every URL, so it comes in the body.
    @bearer_post("/people", readonly=True)
    def look_up(self, who: object = None, **other: object) -> http.Response:
        if not is_seat(current.env):
            return json_response({"error": "Only the Director's own seats can look people up."}, HTTPStatus.FORBIDDEN)
        if other or not isinstance(who, str) or not who.strip():
            return json_response({"error": "Say who to look up, and nothing else."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        return json_response(look_up(current.env, who.strip()))


class ContactFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    people_id: str
    nicknames: list[str] = []
    github: str = ""


def fill_github(contact: models.BaseModel, handle: str) -> str:
    entries = contact.env["external.id"].with_context(active_test=False).search([("system_id.code", "=", "github")])  # pyright: ignore[reportUnknownMemberType]
    if entries.filtered(lambda entry: entry["res_model"] == contact._name and entry["res_id"] == contact.id):  # pyright: ignore[reportPrivateUsage]
        return "GitHub name kept"
    if any(str(entry["external_id"]).casefold() == handle.casefold() for entry in entries):
        return "GitHub name is on another contact"
    # noinspection PyUnresolvedReferences
    contact.set_external_id("github", handle)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    return "GitHub name filled"


def fill_nicknames(contact: models.BaseModel, nicknames: list[str]) -> str:
    if contact[NICKNAMES]:
        return "nicknames kept"
    contact.write({NICKNAMES: ", ".join(nicknames)})
    return "nicknames filled"


def fill_contacts(env: api.Environment, path: Path | str) -> dict[str, list[str]]:
    results: dict[str, list[str]] = {}
    reader = TypeAdapter(list[ContactFacts], config=ConfigDict(hide_input_in_errors=True))
    for facts in reader.validate_json(Path(path).read_bytes()):
        # noinspection PyUnresolvedReferences,PyUnnecessaryCast
        contact = cast(models.BaseModel, env["res.partner"].search_by_external_id("people", facts.people_id))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if not contact:
            results[facts.people_id] = ["no contact has this People ID"]
            continue
        done = results.setdefault(facts.people_id, [])
        if facts.nicknames:
            done.append(fill_nicknames(contact, facts.nicknames))
        if facts.github:
            done.append(fill_github(contact, facts.github))
    return results
