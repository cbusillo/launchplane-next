import re
from typing import Any, Final

from lxml import html
from markupsafe import Markup

LONGEST: Final = 90
ENOUGH_WORDS: Final = 3
SENTENCE = re.compile(r"[^.!?]+(?:[.!?](?=\S)[^.!?]*)*[.!?]*\s*")
NEWS = {"strong", "b", "h1", "h2", "h3", "h4", "h5", "h6"}
BLOCKS = {"p", "li", "div", "pre", "td", "th", *NEWS - {"strong", "b"}}


def _plain(element: Any) -> str:  # noqa: ANN401
    return " ".join(str(element.text_content()).split())


def _cut(text: str) -> str:
    if len(text) <= LONGEST:
        return text
    return text[:LONGEST].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def _opening(answer: Markup) -> tuple[str, str]:
    """The first line of a finished answer, and the bold words it starts with."""
    page: Any = html.fragment_fromstring(str(answer), create_parent="div")
    for text in page.iter():
        if not (text.text or "").strip():
            continue
        around = [text, *text.iterancestors()]
        line = next((each for each in around if each.tag in BLOCKS), page)
        bold = next((each for each in around if each.tag in NEWS), None)
        return _plain(line), _plain(bold) if bold is not None else ""
    return "", ""


def opens_in_bold(answer: Markup) -> bool:
    return bool(_opening(answer)[1])


def headline_of(answer: Markup) -> str:
    line, bold = _opening(answer)
    if len(bold.split()) >= ENOUGH_WORDS:
        return _cut(bold)
    said = ""
    for sentence in SENTENCE.findall(line):
        said += sentence
        if len(said.split()) >= ENOUGH_WORDS:
            break
    return _cut(said.strip() or line)
