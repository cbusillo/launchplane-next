import re
from collections.abc import Mapping, Sequence

NUMBER = re.compile(r"[q#]?(\d+)[\s.:)=-]+")
BETWEEN = re.compile(r"[\s,;.!]*(?:and\s+)?(?=[q#]?\d|$)")
ENDS = re.compile(r"$|[\s,;.!]")


def plain_answers(text: str, choices: Mapping[int, Sequence[str]]) -> dict[int, str]:
    """Each numbered answer in a message that holds nothing else, or none at all."""
    rest = " ".join(text.casefold().split())
    found: dict[int, str] = {}
    while rest:
        number = NUMBER.match(rest)
        if not number or (asked := int(number[1])) not in choices or asked in found:
            return {}
        rest = rest[number.end() :]
        ways = {" ".join(label.casefold().split()): label for label in choices[asked]}
        said = next(
            (way for way in sorted(ways, key=len, reverse=True) if rest.startswith(way) and ENDS.match(rest, len(way))), None
        )
        if said is None or not (gap := BETWEEN.match(rest, len(said))):
            return {}
        found[asked] = ways[said]
        rest = rest[gap.end() :]
    return found
