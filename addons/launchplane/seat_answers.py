import re
from collections.abc import Collection, Mapping, Sequence

NUMBER = re.compile(r"[q#]?(\d+)[\s.:)]+")
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+)?(?=[q#]?\d|$)")
ENDS = re.compile(r"$|[\s,;.!]")


ENOUGH_DIGITS = 3


def question_meant(typed: str, waiting: Collection[int], every: Collection[int]) -> int | None:
    if (number := int(typed)) in every:
        return number if number in waiting else None
    endings = [each for each in waiting if str(each).endswith(typed)] if len(typed) >= ENOUGH_DIGITS else []
    return endings[0] if len(endings) == 1 else None


def answers_if_nothing_else(text: str, choices: Mapping[int, Sequence[str]], every: Collection[int] = ()) -> dict[int, str]:
    rest = " ".join(text.casefold().split())
    found: dict[int, str] = {}
    while rest:
        number = NUMBER.match(rest)
        asked = question_meant(number[1], choices, every or choices) if number else None
        if not number or asked is None or asked in found:
            return {}
        rest = rest[number.end() :]
        names = {" ".join(label.casefold().split()): label for label in choices[asked]}
        said = next(
            (name for name in sorted(names, key=len, reverse=True) if rest.startswith(name) and ENDS.match(rest, len(name))), None
        )
        if said is None or not (gap := BETWEEN.match(rest, len(said))):
            return {}
        found[asked] = names[said]
        rest = rest[gap.end() :]
    return found
