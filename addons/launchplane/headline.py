from typing import Any

from lxml import html
from markupsafe import Markup

NEWS = {"strong", "b", "h1", "h2", "h3", "h4", "h5", "h6"}


def opens_in_bold(answer: Markup) -> bool:
    page: Any = html.fragment_fromstring(str(answer), create_parent="div")
    first = next((text for text in page.iter() if (text.text or "").strip()), None)
    return first is not None and any(each.tag in NEWS for each in [first, *first.iterancestors()])
