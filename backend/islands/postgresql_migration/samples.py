"""Comparing sample records, to catch a value that changed on its way to PostgreSQL."""

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime
from itertools import batched
from typing import Any, Final

import sqlalchemy as sa

from islands.postgresql_migration.errors import MigrationError
from islands.postgresql_migration.values import NUL, is_json
from utils.datetime import to_utc

# A table with no more rows than this is compared in full, and others evenly spread.
SPREAD_ROWS: Final = 1000
# Further rows per column that hold a value there, which a spread can miss.
ROWS_PER_COLUMN: Final = 3
# Rows read back at a time.
READ_ROWS: Final = 50

# Values that don't show whether a column was copied properly.
_BLANK: Final = frozenset({None, "", "{}", "[]"})
_HALF_SURROGATE_PAIR = re.compile("[\ud800-\udfff]")


class Sample:
    """The records of one table to compare, chosen while they are read from the source."""

    def __init__(self, columns: Sequence[sa.Column[Any]], total: int) -> None:
        self.columns = columns
        self.rows: list[Sequence[Any]] = []
        self._interval = max(1, -(-total // SPREAD_ROWS))
        self._seen = 0
        self._missing = dict.fromkeys(range(len(columns)), ROWS_PER_COLUMN)

    def watch(self, rows: Iterable[Sequence[Any]]) -> Iterator[Sequence[Any]]:
        """Pass `rows` on, keeping those that belong in the sample."""
        for row in rows:
            shown = [index for index in self._missing if row[index] not in _BLANK]
            if shown or self._seen % self._interval == 0:
                self.rows.append(row)
            for index in shown:
                self._missing[index] -= 1
                if not self._missing[index]:
                    del self._missing[index]
            self._seen += 1
            yield row

    def check(self, target: sa.Connection) -> int:
        """Compare the sample with the same records in `target`.

        Returns:
            How many records were compared.

        Raises:
            MigrationError: A record is missing or has another value.
        """
        keys = [index for index, c in enumerate(self.columns) if c.primary_key]
        differing: Counter[str] = Counter()
        example: dict[str, str] = {}
        for rows in batched(self.rows, READ_ROWS, strict=False):
            expected = {
                tuple(values[index] for index in keys): values
                for values in map(self._comparable, rows)
            }
            found = {
                tuple(values[index] for index in keys): values
                for values in map(self._comparable, self._read(target, keys, rows))
            }
            for key, values in expected.items():
                name = " ".join(map(str, key))
                if key not in found:
                    raise MigrationError(
                        f"Record {name} of {self.columns[0].table.name} is missing in "
                        "the new database."
                    )
                for column, old, new in zip(
                    self.columns, values, found[key], strict=True
                ):
                    if old != new:
                        differing[str(column)] += 1
                        example.setdefault(str(column), name)
        if differing:
            raise MigrationError(
                "Some values changed on the way to the new database: "
                + ", ".join(
                    f"{column} in {count:,} of {len(self.rows):,} sample records, "
                    f"such as {example[column]}"
                    for column, count in differing.items()
                )
                + ". Please report this to RomM."
            )
        return len(self.rows)

    def _read(
        self, target: sa.Connection, keys: Sequence[int], rows: Sequence[Sequence[Any]]
    ) -> Sequence[Sequence[Any]]:
        """The records of `target` with the primary keys of `rows`."""
        # As text, since a parsed `null` looks like an empty column.
        selected = [sa.cast(c, sa.Text) if is_json(c) else c for c in self.columns]
        wanted = [tuple(row[index] for index in keys) for row in rows]
        key = sa.tuple_(*(self.columns[index] for index in keys))
        return target.execute(sa.select(*selected).where(key.in_(wanted))).all()

    def _comparable(self, row: Sequence[Any]) -> list[Any]:
        return [
            comparable(column, value)
            for column, value in zip(self.columns, row, strict=True)
        ]


def comparable(column: sa.Column[Any], value: Any) -> Any:
    """`value` in a form that is equal for both databases when nothing was lost."""
    if value is None:
        return None
    if is_json(column):
        # Wrapped, so that a stored `null` differs from an empty column.
        return (_storable(json.loads(value)),)
    if isinstance(value, datetime):
        return to_utc(value)
    return _storable(value)


def _storable(value: Any) -> Any:
    """`value` as PostgreSQL can hold it, without null characters or half characters."""
    if isinstance(value, str):
        return _HALF_SURROGATE_PAIR.sub("\ufffd", value.replace(NUL, ""))
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item) for item in value]
    return value
