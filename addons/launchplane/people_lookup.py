import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from difflib import get_close_matches
from enum import Enum, auto
from http import HTTPStatus
from pathlib import Path
from typing import Literal, Self, cast

from odoo import api, http, models
from odoo.tools.mail import email_normalize_all  # pyright: ignore[reportUnknownVariableType]
from pydantic import BaseModel, ConfigDict, TypeAdapter

from .controllers import bearer_post, current, json_response
from .people import is_seat

NICKNAMES = "launchplane_nicknames"
EMAIL_OR_PHONE = re.compile(r"[^\s@<(]+@[^\s@>)]+|\+?\d(?:\W*\d){6,}")
CLOSE_ENOUGH = 0.75


class Fit(Enum):
    WHOLE = auto()
    ONE_WORD = auto()
    PART = auto()
    CLOSE = auto()


def shown(value: str | Literal[False]) -> str:
    return EMAIL_OR_PHONE.sub("", value or "").strip(" <>(),;:-")


def whole_or_nothing(name: str) -> str:
    return "" if "@" in name or EMAIL_OR_PHONE.fullmatch(name) else name


def words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(letter for letter in folded if not unicodedata.combining(letter))
    return re.findall(r"[^\W_]+", plain)


def split_nicknames(value: str | Literal[False]) -> list[str]:
    return [name for part in (value or "").split(",") if (name := part.strip())]


# Merging two contacts keeps the second one's ID under another resource.
def outside_ids(contact: models.BaseModel, system: str) -> list[str]:
    entries = contact["external_ids"].filtered_domain([("system_id.code", "=", system)])
    return (entries.filtered_domain([("resource", "=", "default")]) | entries).mapped("external_id")


@dataclass(frozen=True)
class Person:
    contact: models.BaseModel
    name: str
    nicknames: list[str]
    github: list[str]
    people_ids: list[str]

    @classmethod
    def read(cls, contact: models.BaseModel) -> Self:
        return cls(
            contact=contact,
            name=shown(contact["name"]),
            nicknames=[name for each in split_nicknames(contact[NICKNAMES]) if (name := shown(each))],
            github=outside_ids(contact, "github"),
            people_ids=outside_ids(contact, "people"),
        )

    def is_identified_by(self, query: str) -> bool:
        asked = query.casefold()
        people_ids = [f"people:{each}".casefold() for each in self.people_ids]
        github = [f"@{each}".casefold() for each in self.github]
        if "@" in asked.removeprefix("@"):
            emails = email_normalize_all(query)
            return len(emails) == 1 and emails[0] in email_normalize_all(self.contact["email"] or "")
        return bool({asked, f"@{asked}", f"people:{asked}"}.intersection(people_ids + github))

    def fit(self, query: str) -> Fit | None:
        asked, name = words(query), words(self.name)
        if self.is_identified_by(query) or (asked and asked in (name, *map(words, self.nicknames))):
            return Fit.WHOLE if len(asked) > 1 else Fit.ONE_WORD
        if not asked or "@" in query or query.casefold().startswith("people:"):
            return None
        if set(asked) <= set(name):
            return Fit.PART
        known = name + words(" ".join(self.nicknames))
        return Fit.CLOSE if all(get_close_matches(word, known, 1, CLOSE_ENOUGH) for word in asked) else None

    @property
    def label(self) -> str:
        return self.name or "Unnamed contact"

    def describe(self) -> dict[str, object]:
        company = self.contact["commercial_partner_id"]
        products = self.contact.env["launchplane.product"].search([("client_id", "=", self.contact.id)])
        return {
            "name": self.label,
            "call_them": next(iter(self.nicknames), self.label),
            "role": shown(self.contact["function"]),
            "company": shown(company["name"]) if company != self.contact else "",
            "github": next(map(whole_or_nothing, self.github), ""),
            "client_of": [whole_or_nothing(product["name"]) for product in products],
        }


# One word can be one person's nickname and another's first name, so both are offered.
def best_fits(fits: Collection[Fit]) -> set[Fit]:
    if Fit.WHOLE in fits:
        return {Fit.WHOLE}
    return {Fit.ONE_WORD, Fit.PART} if Fit.ONE_WORD in fits else {Fit.PART, Fit.CLOSE}


def look_up(env: api.Environment, query: str) -> dict[str, object]:
    fitting: dict[Fit, list[Person]] = {}
    for contact in env["res.partner"].sudo().search([("type", "=", "contact")]):
        person = Person.read(contact)
        if fit := person.fit(query):
            fitting.setdefault(fit, []).append(person)
    found = [person for fit in best_fits(fitting) for person in fitting.get(fit, [])]
    near = fitting.keys().isdisjoint({Fit.WHOLE, Fit.ONE_WORD})
    if not found:
        return {"status": "not_found"}
    if len(found) > 1:
        return {"status": "ambiguous", "near_match": near, "names": sorted(person.label for person in found)}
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
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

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
        if nicknames := split_nicknames(",".join(facts.nicknames)):
            done.append(fill_nicknames(contact, nicknames))
        if handle := facts.github.removeprefix("@"):
            done.append(fill_github(contact, handle))
    return results
