"""What stopped a check of ours, in the check's own sentence. Anything else in a log may be the site's."""

import ast
import re
from collections.abc import Iterator
from functools import cache
from typing import Final

from launchplane.odoo import (
    ANONYMIZATION,
    APPLY_TEST_SETTINGS,
    APPROVED_SIGN_IN,
    APPROVED_TEST_JOBS,
    CHECK_REGISTRY,
    CLEAR_TEST_ACCESS,
    CURRENT_SCHEMA,
    DATABASE_SCAN,
    MODEL_CREDENTIALS,
    TESTING_CHECK,
    TESTING_FILES_CHECK,
)

CHECKS: Final = (
    *(CHECK_REGISTRY, ANONYMIZATION, APPROVED_TEST_JOBS, APPROVED_SIGN_IN, MODEL_CREDENTIALS, APPLY_TEST_SETTINGS),
    *(CLEAR_TEST_ACCESS, TESTING_FILES_CHECK, TESTING_CHECK, DATABASE_SCAN, CURRENT_SCHEMA),
)
# What a sentence may fill in. One that fills in anything else, such as a setting's name, isn't told.
NAMES_A_CHECK_FILLS_IN: Final = {"models", "table", "column", "model._name", "', '.join(missing)", "', '.join(unread[:20])"}
NAMES: Final = r"[a-z0-9_.]+(?:, [a-z0-9_.]+)*"


def sentences(script: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(script)):
        match node:
            case ast.Call(func=ast.Name(id="SystemExit"), args=[ast.Constant(value=str(said))]):
                yield re.escape(said)
            case ast.Call(func=ast.Name(id="SystemExit"), args=[ast.JoinedStr(values=parts)]):
                filled = {ast.unparse(part.value) for part in parts if isinstance(part, ast.FormattedValue)}
                if filled <= NAMES_A_CHECK_FILLS_IN:
                    yield "".join(re.escape(str(part.value)) if isinstance(part, ast.Constant) else NAMES for part in parts)
            case _:
                pass


@cache
def every_sentence() -> re.Pattern[str]:
    return re.compile("|".join(said for script in CHECKS for said in sentences(script)))


def own_words(log: str) -> str:
    said = [found.group() for found in every_sentence().finditer(log)]
    return said[-1] if said else ""
