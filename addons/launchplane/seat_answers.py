import re
from collections.abc import Collection, Mapping, Sequence

NUMBER = re.compile(r"([q#]?)(\d+)[\s.:)]+")
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+)?(?=[q#]?\d|$)")
ENDS = re.compile(r"$|[\s,;.!]")

ENOUGH_DIGITS = 3


# A short number without its Q may be a point in the seat's own numbered list.
def question_meant(typed: str, waiting: Collection[int], every: Collection[int], *, in_full: bool) -> int | None:
    is_short = len(typed) < ENOUGH_DIGITS
    if is_short and not in_full:
        return None
    named = {each for each in every if str(each) == typed}
    if not is_short and not (in_full and named):
        named |= {each for each in waiting if str(each).endswith(typed)}
    return next(iter(named)) if len(named) == 1 and named <= set(waiting) else None


def answers_if_nothing_else(text: str, choices: Mapping[int, Sequence[str]], every: Collection[int] = ()) -> dict[int, str]:
    rest = " ".join(text.casefold().split())
    found: dict[int, str] = {}
    while rest:
        number = NUMBER.match(rest)
        asked = question_meant(number[2], choices, every or choices, in_full=bool(number[1])) if number else None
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
