"""How one stored value reads from MariaDB or MySQL and is written to PostgreSQL."""

import re
from collections.abc import Callable
from typing import Any, Final

import sqlalchemy as sa

from utils.datetime import to_utc

type Converter = Callable[[Any], Any]

NUL: Final = "\x00"
REPLACEMENT_CHARACTER: Final = "\\ufffd"

# The \u escapes jsonb may refuse: a null character, or half of a surrogate pair.
_SUSPECT_ESCAPE = re.compile(r"\\u(?:0000|[dD][89a-fA-F])")
# Every escape, so that the `\\` in `\\u0000` is read as a backslash, not as its start.
_ESCAPE = re.compile(
    r"\\(?:"
    r"(?P<pair>u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2})"
    r"|(?P<nul>u0000)"
    r"|(?P<half>u[dD][89a-fA-F][0-9a-fA-F]{2})"
    r"|.)",
    re.DOTALL,
)


def clean_text(value: str) -> str:
    """`value` without the null characters PostgreSQL text can't hold."""
    return value.replace(NUL, "") if NUL in value else value


def clean_json(value: str) -> str:
    """The JSON document `value` without the escapes PostgreSQL's jsonb refuses."""
    if not _SUSPECT_ESCAPE.search(value):
        return value

    def replace(match: re.Match[str]) -> str:
        if match["nul"]:
            return ""
        return REPLACEMENT_CHARACTER if match["half"] else match[0]

    return _ESCAPE.sub(replace, value)


# The converters that can change what a value says, so the report counts their edits.
CLEANERS: Final = (clean_text, clean_json)


def is_json(column: sa.Column[Any]) -> bool:
    return isinstance(column.type, sa.JSON)


def source_expression(column: sa.Column[Any]) -> sa.ColumnElement[Any]:
    """What to select for `column`.

    JSON is read as its text. Parsed, a stored `null` and an empty column both
    become None, and PostgreSQL would store them alike.
    """
    return sa.type_coerce(column, sa.Text) if is_json(column) else column


def converter(column: sa.Column[Any], target: sa.Dialect) -> Converter | None:
    """What turns a value read from `column` into what PostgreSQL takes, if anything."""
    if is_json(column):
        return clean_json
    if isinstance(column.type, sa.DateTime):
        # Neither MariaDB nor MySQL returns a zone, and RomM writes and reads UTC.
        return to_utc
    if isinstance(column.type, sa.Enum):
        return column.type.dialect_impl(target).bind_processor(target)
    if issubclass(column.type.python_type, str):
        return clean_text
    return None
