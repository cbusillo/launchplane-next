import re
from collections.abc import Callable, Sequence
from itertools import takewhile
from urllib.parse import urlsplit

from linkify_it import LinkifyIt  # pyright: ignore[reportMissingTypeStubs]
from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup
from odoo.tools.mail import html_sanitize  # pyright: ignore[reportUnknownVariableType]

QUESTION = re.compile(r"\bQ(\d{4,9})\b")


def leads_outside(address: str) -> bool:
    return address.startswith(("https://", "http://", "mailto:"))


# A file or folder on the session's computer would lead to a page here that doesn't exist, so its name stays plain words.
def without_dead_links(children: Sequence[Token]) -> list[Token]:
    kept: list[Token] = []
    is_dead = False
    for token in children:
        if token.type == "link_open":
            is_dead = not leads_outside(str(token.attrGet("href")))
            token.attrSet("target", "_blank")
            token.attrSet("rel", "noreferrer noopener")
        if not (is_dead and token.type in ("link_open", "link_close")):
            kept.append(token)
        if token.type == "link_close":
            is_dead = False
    return kept


# What a session writes is untrusted. HTML and pictures are off, so it can neither run nor load anything.
READER = MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": True})
READER.enable(["table", "strikethrough", "linkify"]).disable(["html_block", "html_inline", "image"])
# Only a whole address becomes a link, not every word with a dot, such as a file's name.
READER.linkify = LinkifyIt(options={"fuzzy_link": False, "fuzzy_email": False})


def _spans(text: str) -> list[Token]:
    return [kept for token in READER.parseInline(text) for kept in without_dead_links(token.children or [])]


# Links, code and emphasis inside a text of its own line or paragraph. Its line breaks are left to the page.
def inline(text: str) -> Markup:
    return Markup(re.sub(r"<br ?/?>\n", "\n", READER.renderer.render(_spans(text), READER.options, {})))  # noqa: S704


# Each address in the text as a button, which always names the site it opens.
def link_buttons(text: str) -> Markup:
    spans = _spans(text)
    buttons: list[Markup] = []
    for at, span in enumerate(spans):
        if span.type == "link_open":
            address = str(span.attrGet("href"))
            words = "".join(inside.content for inside in takewhile(lambda inside: inside.type != "link_close", spans[at + 1 :]))
            site = urlsplit(address).hostname or address.removeprefix("mailto:")
            label = f"{words} ({site})" if words and span.markup != "linkify" else f"Open {site}"
            buttons.append(
                Markup('<a class="btn btn-primary" href="%s" target="_blank" rel="noreferrer noopener">%s</a>') % (address, label)
            )
    return Markup("").join(buttons)


# Words inside a link or code stay as they are.
def _with_questions(children: Sequence[Token], address_of: Callable[[int], str]) -> list[Token]:
    kept: list[Token] = []
    depth = 0
    for token in children:
        depth += {"link_open": 1, "link_close": -1}.get(token.type, 0)
        if token.type != "text" or depth:
            kept.append(token)
            continue
        for at, part in enumerate(QUESTION.split(token.content)):
            address = address_of(int(part)) if at % 2 else ""
            if address:
                kept.append(Token("link_open", "a", 1, attrs={"href": address, "class": "lp_question_link"}))
            if part or at % 2:
                kept.append(Token("text", "", 0, content=f"Q{part}" if at % 2 else part))
            if address:
                kept.append(Token("link_close", "a", -1))
    return kept


def formatted(text: str, address_of: Callable[[int], str] = lambda _number: "") -> Markup:
    tokens = READER.parse(text)
    for token in tokens:
        if token.children:
            token.children = _with_questions(without_dead_links(token.children), address_of)
        if token.type == "table_open":
            token.attrSet("class", "table table-sm table-bordered w-auto mb-0")
        # Odoo folds a quote away as the rest of an old e-mail.
        if token.tag == "blockquote":
            token.tag = "div"
            token.attrSet("class", "lp_quote")
    page = READER.renderer.render(tokens, READER.options, {})
    page = page.replace("<table", '<div class="lp_wide"><table').replace("</table>", "</table></div>")
    return Markup('<div class="lp_formatted">%s</div>') % Markup(html_sanitize(page, sanitize_attributes=True, sanitize_style=True))  # noqa: S704
