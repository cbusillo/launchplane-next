import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Literal, NamedTuple

NUMBER = re.compile(r"\b(q?)(\d{1,9})[\s.:)]+")
ASKS = re.compile(r"\?(?!\w)")
# "Q2001: Should it ship?" or "**Q2001. Should it ship?**", where the Q may be a link.
LABELLED = re.compile(r"(?:^|[.!?]\s)[*_\[ ]*q(\d{1,9})\]?(?:\(\S+\))?[^\w\s]*[:.](?:[^.!?\n]|[.!?](?=\w))*\?(?!\w)", re.MULTILINE)
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+(?=q?\d))?")
ENDS = re.compile(r"$|[\s,;.!]")

NEEDS_ITS_Q_BELOW = 100


class Answer(NamedTuple):
    question: int
    label: str
    problem: Literal["", "short", "unknown", "twice", "unclear"] = ""


def numbers_answered_in(text: str) -> list[int]:
    text = text.casefold().lstrip()
    return [int(number) for _, number in NUMBER.findall(text)] if NUMBER.match(text) else []


# None when the text asks nothing. Zero when it asks something, but not plainly one numbered question.
def question_asked_in(text: str) -> int | None:
    asked = len(ASKS.findall(text))
    labelled = LABELLED.search(text.casefold())
    return (int(labelled[1]) if labelled and asked == 1 else 0) if asked else None


def label_at_the_start(words: str, labels: Sequence[str]) -> tuple[str, str] | None:
    names = {" ".join(label.casefold().split()): label for label in labels}
    for name in sorted(names, key=len, reverse=True):
        if words.startswith(name) and ENDS.match(words, len(name)):
            return names[name], BETWEEN.sub("", words[len(name) :], count=1)
    return None


def only_label_in(text: str, labels: Sequence[str]) -> str | None:
    said = label_at_the_start(" ".join(text.casefold().split()), labels)
    return said[0] if said and not said[1] else None


def answer_at(number: re.Match[str], choices: Mapping[int, Sequence[str]]) -> tuple[Answer, str] | None:
    asked, words = int(number[2]), number.string[number.end() :]
    # A short number without its Q may be a point in the seat's own numbered list.
    is_short = not number[1] and asked < NEEDS_ITS_Q_BELOW
    is_known = asked in choices and not is_short
    said = label_at_the_start(words, choices[asked] if is_known else ("Yes", "No"))
    if said is None:
        return None
    label, left = said
    return Answer(asked, label, "short" if is_short else "" if is_known else "unknown"), left


# Words that are no choice may change the answers beside them, so then none of them counts.
def answers_in(text: str, choices: Mapping[int, Sequence[str]]) -> list[Answer]:
    line = rest = " ".join(text.casefold().split())
    found: list[Answer] = []
    while (number := NUMBER.match(rest)) and (read := answer_at(number, choices)):
        found.append(read[0])
        rest = read[1]
    if rest:
        reads = filter(None, (answer_at(number, choices) for number in NUMBER.finditer(line)))
        return list({answer.question: answer._replace(problem="unclear") for answer, _ in reads if not answer.problem}.values())
    if all(answer.problem == "short" for answer in found):
        return []
    times = Counter(answer.question for answer in found if not answer.problem)
    return [answer._replace(problem="twice") if times[answer.question] > 1 else answer for answer in found]
