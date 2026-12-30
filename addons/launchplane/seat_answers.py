import re
from collections.abc import Mapping, Sequence

NUMBER = re.compile(r"[q#]?(\d+)[\s.:)]+")
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+)?(?=[q#]?\d|$)")
ENDS = re.compile(r"$|[\s,;.!]")


def answers_if_nothing_else(text: str, choices: Mapping[int, Sequence[str]]) -> dict[int, str]:
    rest = " ".join(text.casefold().split())
    found: dict[int, str] = {}
    while rest:
        number = NUMBER.match(rest)
        if not number or (asked := int(number[1])) not in choices or asked in found:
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
