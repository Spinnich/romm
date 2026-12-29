from typing import Any

import sqlalchemy as sa

from islands.postgresql_migration.samples import ROWS_PER_COLUMN, SPREAD_ROWS, Sample
from islands.postgresql_migration.verification import Report, TableReport, report_lines

GAMES = sa.Table(
    "games",
    sa.MetaData(),
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("note", sa.Text),
)


def _sampled(rows: list[tuple[Any, ...]]) -> list[Any]:
    sample = Sample(list(GAMES.c), len(rows))
    assert list(sample.watch(rows)) == rows
    return [row[0] for row in sample.rows]


def test_a_small_table_is_sampled_in_full() -> None:
    rows = [(row, None) for row in range(SPREAD_ROWS)]
    assert _sampled(rows) == [*range(SPREAD_ROWS)]


def test_a_large_table_is_sampled_from_start_to_end() -> None:
    size = SPREAD_ROWS * 50
    ids = _sampled([(row, None) for row in range(size)])
    assert len(ids) <= SPREAD_ROWS + ROWS_PER_COLUMN
    assert max(ids) >= size - 50


def test_the_few_rows_that_fill_a_column_are_sampled() -> None:
    notes = {4_321: "rare", 7_777: "[]", 9_999: "last"}
    ids = _sampled([(row, notes.get(row)) for row in range(10_000)])
    assert {4_321, 9_999} <= set(ids)
    assert 7_777 not in ids


def test_the_report_lists_filled_tables_and_names_the_empty_ones() -> None:
    report = Report(
        copied={
            "roms": TableReport(98_435, 98_435, 512),
            "saves": TableReport(0, 0),
            "users": TableReport(10, 10, 10),
        },
        rebuilt={"roms_search": TableReport(98_435, 98_435)},
    )
    assert (report.rows, report.compared) == (98_445, 522)
    assert [line.split() for line in report_lines(report)] == [
        ["Table", "Old", "rows", "New", "rows", "Compared"],
        ["roms", "98,435", "98,435", "512"],
        ["users", "10", "10", "10"],
        ["roms_search", "98,435", "98,435", "rebuilt"],
        ["Empty", "in", "both", "databases:", "saves"],
    ]
