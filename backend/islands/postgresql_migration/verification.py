"""Checking a finished copy against its source, and reporting what was checked."""

from collections.abc import Iterator
from dataclasses import dataclass

import sqlalchemy as sa

from islands.postgresql_migration.checks import row_count
from islands.postgresql_migration.errors import MigrationError
from islands.postgresql_migration.table_copy import TRIGGER_FILLED_TABLES, CopyResult


@dataclass(frozen=True)
class TableReport:
    old_rows: int
    new_rows: int
    compared: int = 0


@dataclass(frozen=True)
class Report:
    copied: dict[str, TableReport]
    # The tables PostgreSQL filled itself, from the ROMs.
    rebuilt: dict[str, TableReport]

    @property
    def rows(self) -> int:
        return sum(table.new_rows for table in self.copied.values())

    @property
    def compared(self) -> int:
        return sum(table.compared for table in self.copied.values())


def verify_copy(
    source: sa.Connection, target: sa.Connection, copy: CopyResult
) -> Report:
    """Compare the row counts and sample records of every copied table.

    Raises:
        MigrationError: Rows are missing in `target`, or a value differs.
    """
    counts = {name: row_count(target, name) for name in copy.rows}
    if wrong := [
        f"{name} has {counts[name]:,} of {rows:,}"
        for name, rows in copy.rows.items()
        if counts[name] != rows
    ]:
        raise MigrationError(f"Some rows are missing: {', '.join(wrong)}.")

    return Report(
        copied={
            name: TableReport(rows, counts[name], copy.samples[name].check(target))
            for name, rows in copy.rows.items()
        },
        rebuilt={
            name: TableReport(row_count(source, name), row_count(target, name))
            for name in sorted(TRIGGER_FILLED_TABLES)
        },
    )


def report_lines(report: Report) -> Iterator[str]:
    """The report as a table, with the empty tables named in one line."""
    filled = {n: t for n, t in report.copied.items() if t.old_rows or t.new_rows}
    width = max(map(len, [*filled, *report.rebuilt]))

    yield f"{'Table':<{width}}  {'Old rows':>12}  {'New rows':>12}  {'Compared':>8}"
    for name, table in sorted(filled.items()):
        yield (
            f"{name:<{width}}  {table.old_rows:>12,}  {table.new_rows:>12,}  "
            f"{table.compared:>8,}"
        )
    for name, table in report.rebuilt.items():
        yield (
            f"{name:<{width}}  {table.old_rows:>12,}  {table.new_rows:>12,}   rebuilt"
        )
    if empty := sorted(report.copied.keys() - filled.keys()):
        yield f"Empty in both databases: {', '.join(empty)}"
