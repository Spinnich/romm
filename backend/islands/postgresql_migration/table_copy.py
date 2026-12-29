"""Copying every table of one RomM database into another at the same schema revision."""

import time
from collections import Counter
from collections.abc import Generator, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Final

import sqlalchemy as sa

from islands.postgresql_migration.checks import ALEMBIC_TABLE, quoted
from islands.postgresql_migration.errors import MigrationError
from islands.postgresql_migration.values import CLEANERS, converter, source_expression
from logger.logger import log
from models.base import BaseModel
from models.collection import VirtualCollectionRom
from models.rom import RomFacets, RomIdentityKey, RomSearch
from utils.database import column_names

# Triggers on `roms` write these on every engine, so copying them would fill them twice.
TRIGGER_FILLED_TABLES: Final = frozenset(
    model.__tablename__
    for model in (RomFacets, RomIdentityKey, RomSearch, VirtualCollectionRom)
)

# Rows held in memory at a time. A single one can reach several megabytes.
FETCH_ROWS: Final = 200
# Rows sent per COPY. PostgreSQL runs the triggers at the end of each, so progress
# would stand still for minutes after one that covers a large table.
CHUNK_ROWS: Final = 5000
# The first COPY is short, because the ANALYZE after it speeds up all the others.
FIRST_CHUNK_ROWS: Final = 500
PROGRESS_SECONDS: Final = 5


@dataclass
class CopyResult:
    """What a copy did, for the closing report."""

    rows: dict[str, int] = field(default_factory=dict)
    # Values that lost characters PostgreSQL can't store, by "table.column".
    cleaned: Counter[str] = field(default_factory=Counter)
    # Source tables no RomM model describes.
    unknown_tables: list[str] = field(default_factory=list)


def copy_database(source: sa.Connection, target: sa.Connection) -> CopyResult:
    """Replace every row of `target` with those of `source`, in `target`'s transaction.

    Raises:
        MigrationError: The two schemas differ, or a table's row counts do.
    """
    tables = copied_tables(target)
    columns = {table.name: _copied_columns(source, target, table) for table in tables}
    result = CopyResult(unknown_tables=_unknown_tables(source))

    _clear(target, tables)
    with _deferred_forward_keys(target, tables):
        for table in tables:
            result.rows[table.name] = _copy_table(
                source, target, table, columns[table.name], result.cleaned
            )
    _advance_sequences(source, target, tables)
    _check_row_counts(target, result.rows)
    return result


def copied_tables(target: sa.Connection) -> list[sa.Table]:
    """The tables to copy, each after the ones it refers to, except in a cycle."""
    skipped = TRIGGER_FILLED_TABLES | set(sa.inspect(target).get_view_names())
    return [t for t in BaseModel.metadata.sorted_tables if t.name not in skipped]


def _unknown_tables(source: sa.Connection) -> list[str]:
    known = {*BaseModel.metadata.tables, ALEMBIC_TABLE}
    return sorted(set(sa.inspect(source).get_table_names()) - known)


def _copied_columns(
    source: sa.Connection, target: sa.Connection, table: sa.Table
) -> list[sa.Column[Any]]:
    """Every column of `table` that PostgreSQL doesn't compute itself."""
    names = [
        column["name"]
        for column in sa.inspect(target).get_columns(table.name)
        if not column.get("computed")
    ]
    readable = column_names(source, table.name) & set(table.c.keys())
    missing = [name for name in names if name not in readable]
    if missing:
        raise MigrationError(
            f"The old database's {table.name} table has no {', '.join(missing)} "
            "column, so its schema doesn't match this version of RomM."
        )
    return [table.c[name] for name in names]


def _clear(target: sa.Connection, tables: Sequence[sa.Table]) -> None:
    """Remove the rows the migrations add, which clash with the source's own."""
    names = [quoted(target, t.name) for t in tables]
    names += [quoted(target, name) for name in TRIGGER_FILLED_TABLES]
    target.exec_driver_sql(f"TRUNCATE {', '.join(names)}")


@contextmanager
def _deferred_forward_keys(
    target: sa.Connection, tables: Sequence[sa.Table]
) -> Iterator[None]:
    """Hold back the foreign keys that can refer to a row not copied yet.

    Those point to a later table, as in a cycle, or to a later row of their own table.
    """
    order = {table.name: position for position, table in enumerate(tables)}
    inspector = sa.inspect(target)
    constraints = [
        f"ALTER TABLE {quoted(target, table.name)} "
        f"ALTER CONSTRAINT {quoted(target, key['name'])}"
        for table in tables
        for key in inspector.get_foreign_keys(table.name)
        if key["name"] and order[key["referred_table"]] >= order[table.name]
    ]
    for constraint in constraints:
        target.exec_driver_sql(f"{constraint} DEFERRABLE INITIALLY DEFERRED")
    yield
    target.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    for constraint in constraints:
        target.exec_driver_sql(f"{constraint} NOT DEFERRABLE")


def _copy_table(
    source: sa.Connection,
    target: sa.Connection,
    table: sa.Table,
    columns: Sequence[sa.Column[Any]],
    cleaned: Counter[str],
) -> int:
    """Copy one table, returning how many rows the source has."""
    total = source.execute(sa.select(sa.func.count()).select_from(table)).scalar_one()
    name = quoted(target, table.name)
    names = ", ".join(quoted(target, column.name) for column in columns)
    psycopg_connection: Any = target.connection.driver_connection
    copied, chunk, reported = 0, FIRST_CHUNK_ROWS, time.monotonic()
    # Left open after an error, the reads would fail the source's own cleanup, and that
    # second error would hide the first.
    with closing(_converted_rows(source, target, table, columns, cleaned)) as rows:
        while copied < total:
            sent = 0
            with (
                psycopg_connection.cursor() as cursor,
                cursor.copy(f"COPY {name} ({names}) FROM STDIN") as copy,
            ):
                for row in islice(rows, chunk):
                    copy.write_row(row)
                    sent += 1
            if not sent:
                break
            if not copied and total > sent:
                # Without statistics PostgreSQL 16 checks foreign keys to a new table
                # through an index that doesn't fit, and keeps doing so all session.
                target.exec_driver_sql(f"ANALYZE {name}")
            copied += sent
            chunk = CHUNK_ROWS
            if time.monotonic() - reported >= PROGRESS_SECONDS:
                reported = time.monotonic()
                log.info(f"  {table.name}: {copied:,} of {total:,} rows")
    log.info(f"Copied {table.name}: {copied:,} rows")
    return total


def _converted_rows(
    source: sa.Connection,
    target: sa.Connection,
    table: sa.Table,
    columns: Sequence[sa.Column[Any]],
    cleaned: Counter[str],
) -> Generator[list[Any]]:
    """Every row of `table`, in the values PostgreSQL takes."""
    converters = [
        (index, column.name, convert)
        for index, column in enumerate(columns)
        if (convert := converter(column, target.dialect))
    ]
    with source.execute(
        sa.select(*map(source_expression, columns)),
        execution_options={"yield_per": FETCH_ROWS},
    ) as rows:
        for row in rows:
            values = list(row)
            for index, name, convert in converters:
                value = values[index]
                if value is None:
                    continue
                values[index] = convert(value)
                if convert in CLEANERS and values[index] != value:
                    cleaned[f"{table.name}.{name}"] += 1
            yield values


def _advance_sequences(
    source: sa.Connection, target: sa.Connection, tables: Sequence[sa.Table]
) -> None:
    """Start each PostgreSQL id sequence where the source's next id would have been."""
    # Its counter is past the ids of deleted rows, whose files can still be on disk.
    counters: dict[str, int | None] = {
        name: counter
        for name, counter in source.exec_driver_sql(
            "SELECT TABLE_NAME, AUTO_INCREMENT FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE()"
        )
    }
    for table in tables:
        column = table.autoincrement_column
        if column is None:
            continue
        name = quoted(target, table.name)
        target.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence(:table, :column), GREATEST("  # nosec B608
                f"(SELECT COALESCE(MAX({quoted(target, column.name)}), 0) + 1 FROM {name}),"
                " :next), false)"
            ),
            {"table": name, "column": column.name, "next": counters[table.name] or 1},
        )


def _check_row_counts(target: sa.Connection, expected: dict[str, int]) -> None:
    wrong = []
    for name, rows in expected.items():
        found = target.exec_driver_sql(
            f"SELECT COUNT(*) FROM {quoted(target, name)}"  # nosec B608
        ).scalar_one()
        if found != rows:
            wrong.append(f"{name} has {found:,} of {rows:,}")
    if wrong:
        raise MigrationError(f"Some rows are missing: {', '.join(wrong)}.")
