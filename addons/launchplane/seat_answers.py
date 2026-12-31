import re
from collections.abc import Mapping, Sequence
from typing import Literal, NamedTuple

NUMBER = re.compile(r"([q#]?)(\d{1,9})[\s.:)]+")
NAMED = re.compile(r"\bq(\d{1,9})\b")
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+(?=[q#]?\d))?")
ENDS = re.compile(r"$|[\s,;.!]")

NEEDS_ITS_Q_BELOW = 100


class Answer(NamedTuple):
    question: int
    label: str
    problem: Literal["", "short", "unknown", "twice", "unclear"] = ""


def numbers_answered_in(text: str) -> list[int]:
    text = text.casefold().lstrip()
    return [int(number) for _, number in NUMBER.findall(text)] if NUMBER.match(text) else []


def questions_named_in(text: str) -> set[int]:
    return {int(number) for number in NAMED.findall(text.casefold())}


def label_at_the_start(words: str, labels: Sequence[str]) -> tuple[str, str] | None:
    names = {" ".join(label.casefold().split()): label for label in labels}
    for name in sorted(names, key=len, reverse=True):
        if words.startswith(name) and ENDS.match(words, len(name)):
            return names[name], BETWEEN.sub("", words[len(name) :], count=1)
    return None


def only_label_in(text: str, labels: Sequence[str]) -> str | None:
    said = label_at_the_start(" ".join(text.casefold().split()), labels)
    return said[0] if said and not said[1] else None


# Words that are no choice may change the answers beside them, so then none of them counts.
def answers_in(text: str, choices: Mapping[int, Sequence[str]]) -> list[Answer]:
    rest = " ".join(text.casefold().split())
    found: list[Answer] = []
    while rest and (number := NUMBER.match(rest)):
        asked = int(number[2])
        # A short number without its Q may be a point in the seat's own numbered list.
        is_short = not number[1] and asked < NEEDS_ITS_Q_BELOW
        labels = choices.get(asked) if not is_short else None
        said = label_at_the_start(rest[number.end() :], labels or [label for each in choices.values() for label in each])
        if said is None:
            break
        label, rest = said
        found.append(Answer(asked, label, "short" if is_short else "" if labels else "unknown"))
    named = [answer for answer in found if answer.problem != "short"]
    if not named or rest:
        return [answer._replace(problem="unclear") for answer in named]
    asked_twice = {answer.question for answer in named if [each.question for each in named].count(answer.question) > 1}
    return [answer._replace(problem="twice") if answer.question in asked_twice else answer for answer in found]
