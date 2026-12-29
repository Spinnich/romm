"""Fill every table and column of a RomM database, so a new one is covered without an edit."""

import enum
import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from itertools import product
from typing import Any

import sqlalchemy as sa

from islands.postgresql_migration.table_copy import TRIGGER_FILLED_TABLES
from models import load_all_models
from models.base import BaseModel
from models.rom import compute_search_titles

# A virtual collection needs three ROMs, and two rows here hold no metadata.
ROWS = 5
# Leaves gaps, so a sequence that only counts rows would hand out a used id.
ID_STEP = 7

NESTED_JSON = json.dumps(
    {
        "genres": ["RPG", "rpg", "Shoot 'em Up"],
        "nested": {
            "list": [1, 2.5, None, {"deep": ["é", "😀", '"quoted"', "\\u0000"]}]
        },
        "big": 2**53 + 1,
    }
)

# Two that differ only by case, and two only by an accent.
TEXTS = ("name é😀", "NAME é😀", "resume", "résumé", "other")

# Columns whose values another rule of the schema limits, by row.
SPECIAL: dict[tuple[str, str], Any] = {
    # The seeded groups hold the only two keys.
    ("permission_groups", "system_key"): lambda row: None,
    # Exactly one of these is set.
    ("hidden_entities", "user_id"): lambda row: _id(row) if row % 2 else None,
    ("hidden_entities", "group_id"): lambda row: None if row % 2 else _id(row),
    # A computed column takes the first of this list.
    ("roms", "regions"): lambda row: json.dumps(["Europe", "Japan"][row % 3 :]),
    # The search looks for folded words.
    ("roms", "search_titles"): lambda row: compute_search_titles(TEXTS[row], {}),
}


def _id(row: int) -> int:
    return 100 + row * ID_STEP


def _uuid(row: int) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_OID, str(row))


def _text(column: sa.Column[Any], row: int) -> str:
    value = TEXTS[row]
    length = getattr(column.type, "length", None) or 60
    # A unique column on MariaDB rejects values that differ only by case or accent.
    if column.primary_key or _is_unique(column):
        value = f"{row}{value}"
    return value[:length]


def _is_unique(column: sa.Column[Any]) -> bool:
    if column.unique:
        return True
    return any(
        index.unique and column.name in index.columns for index in column.table.indexes
    ) or any(
        isinstance(constraint, sa.UniqueConstraint)
        and column.name in constraint.columns
        for constraint in column.table.constraints
    )


def _value(column: sa.Column[Any], row: int) -> Any:
    special = SPECIAL.get((column.table.name, column.name))
    if special:
        return special(row)
    for key in column.foreign_keys:
        parent = key.column
        if parent.table is column.table or key.constraint.use_alter:  # type: ignore[union-attr]
            # `link_circular_rows` sets these once the rows they name exist.
            return None
        if column.nullable and row == ROWS - 1:
            return None
        return _value(parent, row)
    if isinstance(column.type, sa.Uuid):
        return _uuid(row)
    if isinstance(column.type, sa.JSON):
        # The document, a stored `null`, and an empty column.
        if row % 4 == 1:
            return "null"
        return None if row % 4 == 2 and column.nullable else NESTED_JSON
    if column.nullable and row == ROWS - 1:
        return None
    if isinstance(column.type, sa.Enum):
        members = column.type.enum_class or column.type.enums
        return list(members)[row % len(members)]
    if isinstance(column.type, sa.Boolean):
        return bool(row % 2)
    if isinstance(column.type, sa.DateTime):
        return datetime(2024, 2, 29, 23, 30, tzinfo=timezone.utc) + timedelta(days=row)
    if isinstance(column.type, sa.BigInteger):
        return 2**40 + row
    if isinstance(column.type, sa.Integer):
        return _id(row)
    if isinstance(column.type, sa.Float):
        return 0.5 + row
    return _text(column, row)


def filled_tables(conn: sa.Connection) -> Iterator[tuple[sa.Table, list[str]]]:
    """Every table that takes rows, with the columns that aren't computed."""
    load_all_models()
    inspector = sa.inspect(conn)
    skipped = TRIGGER_FILLED_TABLES | set(inspector.get_view_names())
    for table in BaseModel.metadata.sorted_tables:
        if table.name not in skipped:
            yield table, [
                column["name"]
                for column in inspector.get_columns(table.name)
                if not column.get("computed")
            ]


def fill_every_table(conn: sa.Connection) -> None:
    """Add `ROWS` rows to every table, each column holding a value somewhere."""
    for table, names in filled_tables(conn):
        # JSON goes in as text, the only way to store `null` next to an empty column.
        statement = table.insert().values(
            {
                name: (
                    sa.bindparam(name, type_=sa.Text)
                    if isinstance(table.c[name].type, sa.JSON)
                    else sa.bindparam(name, type_=table.c[name].type)
                )
                for name in names
            }
        )
        conn.execute(
            statement,
            [{n: _value(table.c[n], row) for n in names} for row in range(ROWS)],
        )
    _link_circular_rows(conn)


def _link_circular_rows(conn: sa.Connection) -> None:
    """Point each circular or self-referring key at a row copied after its own."""
    for table, _ in filled_tables(conn):
        for column in table.c:
            for key in column.foreign_keys:
                circular = key.constraint.use_alter  # type: ignore[union-attr]
                if key.column.table is not table and not circular:
                    continue
                (own_key,) = table.primary_key
                for row, later in product(range(ROWS - 1), (1,)):
                    conn.execute(
                        table.update()
                        .where(own_key == _value(own_key, row))
                        .values({column.name: _value(key.column, row + later)})
                    )


def read_rows(conn: sa.Connection, table: sa.Table) -> dict[str, dict[str, Any]]:
    """Every row of `table` in a form both engines should give alike, by primary key."""

    def plain(column: sa.Column[Any], value: Any) -> Any:
        if value is None:
            return None
        if isinstance(column.type, sa.JSON):
            # Keeps a stored `null` apart from an empty column.
            return ("json", json.loads(value))
        if isinstance(value, datetime):
            return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
        return value.name if isinstance(value, enum.Enum) else value

    columns = list(table.c)
    selected = [
        (
            (sa.cast if conn.dialect.name == "postgresql" else sa.type_coerce)(
                column, sa.Text
            )
            if isinstance(column.type, sa.JSON)
            else column
        )
        for column in columns
    ]
    rows = {}
    for row in conn.execute(sa.select(*selected)):
        values = {c.name: plain(c, v) for c, v in zip(columns, row, strict=True)}
        rows[str([str(values[c.name]) for c in table.primary_key])] = values
    return rows
