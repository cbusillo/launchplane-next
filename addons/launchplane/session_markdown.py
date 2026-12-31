from collections.abc import Sequence

from linkify_it import LinkifyIt  # pyright: ignore[reportMissingTypeStubs]
from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup
from odoo.tools.mail import html_sanitize  # pyright: ignore[reportUnknownVariableType]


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


def formatted(text: str) -> Markup:
    tokens = READER.parse(text)
    for token in tokens:
        if token.children:
            token.children = without_dead_links(token.children)
        if token.type == "table_open":
            token.attrSet("class", "table table-sm table-bordered w-auto mb-0")
        # Odoo folds a quote away as the rest of an old e-mail.
        if token.tag == "blockquote":
            token.tag = "div"
            token.attrSet("class", "lp_quote")
    page = READER.renderer.render(tokens, READER.options, {})
    page = page.replace("<table", '<div class="lp_wide"><table').replace("</table>", "</table></div>")
    return Markup('<div class="lp_formatted">%s</div>') % Markup(html_sanitize(page, sanitize_attributes=True, sanitize_style=True))  # noqa: S704
