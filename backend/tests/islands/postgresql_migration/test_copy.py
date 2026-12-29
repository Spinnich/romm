"""Moves a full MariaDB or MySQL database to PostgreSQL and compares the two."""

import os
import subprocess
import sys
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import migrate_to_postgresql
import psycopg
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool
from tests.conftest import engine as test_engine
from tests.islands.postgresql_migration import use_romm
from tests.islands.postgresql_migration.full_database import (
    ROWS,
    fill_every_table,
    filled_tables,
    read_rows,
)

from config import DB_NAME, ROMM_DB_DRIVER
from handler.database.base_handler import sync_engine
from islands.postgresql_migration import checks, databases, table_copy
from islands.postgresql_migration.errors import MigrationError
from islands.postgresql_migration.values import converter
from islands.postgresql_migration.verification import verify_copy
from models.base import BaseModel
from utils.database import get_db_url

pytestmark = pytest.mark.skipif(
    ROMM_DB_DRIVER == "postgresql", reason="the move starts from MariaDB or MySQL"
)

# Far from UTC and without daylight saving, so a wrong zone always shows.
SOURCE_TIME_ZONE = "-05:00"
TEMPLATE_NAME = f"{DB_NAME}_move_template"
TARGET_NAME = f"{DB_NAME}_move"


@pytest.fixture(scope="module")
def server() -> Iterator[sa.Connection]:
    """The PostgreSQL server the TARGET_DB_* settings name."""
    admin = sa.create_engine(
        databases.target_url().set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        conn = admin.connect()
    except sa.exc.OperationalError:
        # CI starts one for these tests, so there a missing server is a failure.
        if os.environ.get("CI"):
            raise
        pytest.skip("no PostgreSQL server at TARGET_DB_HOST")
    with conn:
        yield conn


def _recreate(server: sa.Connection, name: str, template: str = "template1") -> None:
    server.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    server.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')


@pytest.fixture(scope="module")
def migrated_template(server: sa.Connection) -> Iterator[str]:
    """A database holding RomM's tables, as `create_target_schema` leaves it."""
    _recreate(server, TEMPLATE_NAME)
    databases.create_target_schema(databases.target_url().set(database=TEMPLATE_NAME))
    yield TEMPLATE_NAME
    server.exec_driver_sql(f'DROP DATABASE "{TEMPLATE_NAME}" WITH (FORCE)')


@pytest.fixture
def empty_target(
    server: sa.Connection, monkeypatch: pytest.MonkeyPatch
) -> Iterator[sa.Engine]:
    """A new database, which the command takes for its target."""
    _recreate(server, TARGET_NAME)
    monkeypatch.setattr(databases, "TARGET_DB_NAME", TARGET_NAME)
    yield databases.target_engine()
    server.exec_driver_sql(f'DROP DATABASE "{TARGET_NAME}" WITH (FORCE)')


@pytest.fixture
def target(
    server: sa.Connection, empty_target: sa.Engine, migrated_template: str
) -> sa.Engine:
    """The target with RomM's tables already in it."""
    _recreate(server, TARGET_NAME, migrated_template)
    return empty_target


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Iterator[sa.Engine]:
    """The full source, on a server whose time zone isn't UTC."""
    source = sa.create_engine(get_db_url(), poolclass=NullPool)

    @sa.event.listens_for(source, "connect")
    def set_time_zone(dbapi_connection: Any, _record: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute(f"SET time_zone = '{SOURCE_TIME_ZONE}'")
        cursor.close()

    monkeypatch.setattr(databases, "source_engine", lambda: source)
    _remove_added_groups(source)
    with source.begin() as conn:
        fill_every_table(conn)
    # The command refuses a database that anything else is connected to.
    test_engine.dispose()
    sync_engine.dispose()
    yield source
    _remove_added_groups(source)


def _remove_added_groups(source: sa.Engine) -> None:
    """Undo what the shared cleanup leaves, since it keeps the tables the migrations seed."""
    with source.begin() as conn:
        # The cleanup before the next test removes the users in these groups.
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        for name in ("permission_group_grants", "permission_groups"):
            table = BaseModel.metadata.tables[name]
            conn.execute(table.delete().where(table.c.id >= 100))


def _checksums(engine: sa.Engine) -> dict[str, int]:
    with engine.connect() as conn:
        tables = sa.inspect(conn).get_table_names()
        rows = conn.exec_driver_sql(f"CHECKSUM TABLE {', '.join(tables)}").all()
    return {name: checksum for name, checksum in rows}


def _differences(old: sa.Connection, new: sa.Connection) -> list[str]:
    """Each value that isn't the same in both databases."""
    found = []
    for table, _ in filled_tables(new):
        before, after = read_rows(old, table), read_rows(new, table)
        if before.keys() != after.keys():
            found.append(f"{table.name}: ids {[*before]} became {[*after]}")
            continue
        found += [
            f"{table.name}.{name} {key}: {value!r} became {after[key][name]!r}"
            for key, row in before.items()
            for name, value in row.items()
            if after[key][name] != value
        ]
    return found


def _copy(source: sa.Engine, target: sa.Engine) -> table_copy.CopyResult:
    with source.connect() as old, target.begin() as new:
        databases.begin_source_read(old)
        return table_copy.copy_database(old, new)


def test_the_test_database_has_rows_in_every_table(source: sa.Engine) -> None:
    with source.connect() as conn:
        for table, names in filled_tables(conn):
            rows = read_rows(conn, table)
            assert len(rows) >= ROWS, table.name
            unset = [n for n in names if all(r[n] is None for r in rows.values())]
            assert not unset, f"{table.name}: {unset} is never filled"


def test_the_command_copies_every_value_and_leaves_the_source_alone(
    source: sa.Engine, empty_target: sa.Engine
) -> None:
    before = _checksums(source)

    assert migrate_to_postgresql.main([]) == 0

    assert _checksums(source) == before
    with source.connect() as old, empty_target.connect() as new:
        assert _differences(old, new) == []


def test_every_table_in_the_database_has_a_model(
    source: sa.Engine, target: sa.Engine
) -> None:
    # The copy goes by the models, so it would leave out a table without one.
    assert _copy(source, target).unknown_tables == []


@pytest.mark.parametrize(
    "damage, reported",
    [
        ("DELETE FROM play_sessions WHERE id = 100", "play_sessions has 4 of 5"),
        (
            "UPDATE snapshot_states SET slot = 'moved' WHERE snapshot_id = 100",
            "Record 100 .* of snapshot_states is missing",
        ),
        (
            "UPDATE roms SET summary = summary || '!' WHERE id = 107",
            "roms.summary in 1 of 5 sample records, such as 107",
        ),
        (
            "UPDATE saves SET created_at = created_at + interval '5 hours'",
            "saves.created_at in 5 of 5",
        ),
        # A stored `null` that became an empty column.
        (
            "UPDATE devices SET sync_config = NULL WHERE CAST(sync_config AS text) = 'null'",
            "devices.sync_config in 1 of 5",
        ),
        (
            "UPDATE roms SET igdb_metadata = jsonb_set(igdb_metadata, '{big}', '1') "
            "WHERE id = 100",
            "roms.igdb_metadata in 1 of 5",
        ),
    ],
)
def test_a_damaged_copy_is_noticed(
    source: sa.Engine, target: sa.Engine, damage: str, reported: str
) -> None:
    result = _copy(source, target)
    with source.connect() as old, target.begin() as new:
        verify_copy(old, new, result)
        new.exec_driver_sql(damage)
        with pytest.raises(MigrationError, match=reported):
            verify_copy(old, new, result)


def test_a_damaged_copy_is_not_kept(
    source: sa.Engine, empty_target: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def capitalised(column: sa.Column[Any], target: sa.Dialect) -> Any:
        return str.upper if str(column) == "roms.summary" else converter(column, target)

    monkeypatch.setattr(table_copy, "converter", capitalised)

    with pytest.raises(MigrationError, match="roms.summary") as caught:
        migrate_to_postgresql.migrate(backup_done=False)

    assert "name" not in str(caught.value).lower()
    with empty_target.connect() as conn:
        checks.check_target(conn)


def test_an_enum_value_romm_does_not_know_is_reported(
    source: sa.Engine, target: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = LookupError("'GONE' is not among the defined enum values")
    monkeypatch.setattr(table_copy, "_copy_table", Mock(side_effect=unknown))
    with pytest.raises(MigrationError, match="table holds a value .* 'GONE'"):
        _copy(source, target)


def test_new_rows_get_ids_the_source_never_used(
    source: sa.Engine, target: sa.Engine
) -> None:
    roms = BaseModel.metadata.tables["roms"]
    with source.begin() as conn:
        last = conn.execute(sa.select(sa.func.max(roms.c.id))).scalar_one()
        deleted = conn.execute(
            roms.insert().values(
                platform_id=100,
                fs_name="deleted.zip",
                fs_name_no_tags="deleted",
                fs_name_no_ext="deleted",
                fs_extension="zip",
                fs_path="roms",
                full_path_hash="deleted",
                fs_size_bytes=0,
            )
        ).inserted_primary_key
        assert deleted is not None and deleted[0] > last
        conn.execute(roms.delete().where(roms.c.id == deleted[0]))

    _copy(source, target)

    with target.connect() as conn:
        for table in table_copy.copied_tables(conn):
            column = table.autoincrement_column
            if column is None:
                continue
            highest, drawn = conn.execute(
                sa.select(
                    sa.func.max(column),
                    sa.func.nextval(
                        sa.func.pg_get_serial_sequence(table.name, column.name)
                    ),
                )
            ).one()
            assert drawn > highest, table.name
            if table is roms:
                assert drawn > deleted[0]


def test_romm_works_on_the_copied_database(
    source: sa.Engine, target: sa.Engine
) -> None:
    _copy(source, target)

    # RomM chooses its SQL by the settings it starts with, so it needs a process.
    result = subprocess.run(
        [sys.executable, "-m", use_romm.__name__],
        cwd=databases.BACKEND_ROOT,
        env=os.environ | databases.romm_settings(target.url),
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_the_triggers_fill_exactly_the_tables_the_copy_skips(
    source: sa.Engine, target: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    only = {"platforms", "roms"}
    every = table_copy.copied_tables
    with target.begin() as conn:
        table_copy._clear(conn, every(conn))
    monkeypatch.setattr(table_copy, "_clear", lambda *_: None)
    monkeypatch.setattr(
        table_copy, "copied_tables", lambda t: [x for x in every(t) if x.name in only]
    )

    _copy(source, target)

    with target.connect() as conn:
        filled = {
            name
            for name in sa.inspect(conn).get_table_names()
            if conn.exec_driver_sql(f"SELECT EXISTS (SELECT 1 FROM {name})").scalar()
        }
    assert filled - only - {checks.ALEMBIC_TABLE} == table_copy.TRIGGER_FILLED_TABLES


def test_null_characters_are_removed_and_reported(
    source: sa.Engine, target: sa.Engine
) -> None:
    roms = BaseModel.metadata.tables["roms"]
    with source.begin() as conn:
        conn.execute(
            roms.update()
            .where(roms.c.id == 100)
            .values(
                summary="a\x00b", igdb_metadata={"text": "c\x00d", "ok": "C:\\u0000"}
            )
        )

    result = _copy(source, target)

    with target.connect() as conn:
        row = conn.execute(
            sa.select(roms.c.summary, roms.c.igdb_metadata).where(roms.c.id == 100)
        ).one()
    assert tuple(row) == ("ab", {"text": "cd", "ok": "C:\\u0000"})
    assert result.cleaned == {"roms.summary": 1, "roms.igdb_metadata": 1}


def test_a_failed_move_keeps_nothing_and_can_run_again(
    source: sa.Engine, empty_target: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first row fails while the source still has others to send.
    monkeypatch.setattr(table_copy, "FETCH_ROWS", 1)
    monkeypatch.setattr(table_copy, "FIRST_CHUNK_ROWS", 1)
    saves = BaseModel.metadata.tables["saves"]
    with source.begin() as conn:
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        conn.execute(saves.update().where(saves.c.id == 100).values(user_id=999_999))

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        migrate_to_postgresql.migrate(backup_done=False)

    with empty_target.connect() as conn:
        assert databases.schema_revision(conn) == databases.schema_head()
        checks.check_target(conn)

    with source.begin() as conn:
        conn.execute(saves.update().where(saves.c.id == 100).values(user_id=100))
    assert migrate_to_postgresql.main([]) == 0


def test_the_source_session_refuses_writes(source: sa.Engine) -> None:
    with source.connect() as conn:
        databases.begin_source_read(conn)
        with pytest.raises(sa.exc.DBAPIError, match="(?i)read.only"):
            conn.exec_driver_sql("UPDATE users SET enabled = 0")


def test_a_program_using_the_old_database_stops_the_move(
    source: sa.Engine, empty_target: sa.Engine
) -> None:
    with source.connect() as other:
        other.exec_driver_sql("SELECT 1")
        with pytest.raises(MigrationError, match="connected to the old database"):
            migrate_to_postgresql.migrate(backup_done=False)

    with empty_target.connect() as conn:
        assert sa.inspect(conn).get_table_names() == []


def test_a_program_using_the_new_database_stops_the_move(
    source: sa.Engine, empty_target: sa.Engine
) -> None:
    with empty_target.connect() as other:
        other.exec_driver_sql("SELECT 1")
        with pytest.raises(MigrationError, match="connected to the new database"):
            migrate_to_postgresql.migrate(backup_done=False)


def test_a_target_with_data_is_refused(source: sa.Engine, target: sa.Engine) -> None:
    _copy(source, target)

    with pytest.raises(MigrationError, match="isn't empty"):
        migrate_to_postgresql.migrate(backup_done=False)


def test_a_target_with_another_programs_tables_is_refused(
    source: sa.Engine, empty_target: sa.Engine
) -> None:
    with empty_target.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE theirs (id int)")

    with pytest.raises(MigrationError, match="theirs"):
        migrate_to_postgresql.migrate(backup_done=False)


@pytest.fixture
def source_revision(source: sa.Engine) -> Iterator[Any]:
    """Sets the revision the source says it is at, and restores it afterwards."""

    def set_revision(revision: str) -> None:
        with source.begin() as conn:
            conn.execute(
                sa.text("UPDATE alembic_version SET version_num = :v"), {"v": revision}
            )

    yield set_revision
    set_revision(databases.schema_head())


def test_an_older_source_needs_a_backup_first(
    source: sa.Engine, empty_target: sa.Engine, source_revision: Any
) -> None:
    source_revision("0178_genre_source")

    with pytest.raises(MigrationError, match="--backup-done"):
        migrate_to_postgresql.migrate(backup_done=False)

    with source.connect() as conn:
        assert databases.schema_revision(conn) == "0178_genre_source"


def test_a_source_from_a_newer_romm_is_refused(
    source: sa.Engine, empty_target: sa.Engine, source_revision: Any
) -> None:
    source_revision("9999_from_the_future")

    with pytest.raises(MigrationError, match="9999_from_the_future"):
        migrate_to_postgresql.migrate(backup_done=True)


@pytest.mark.parametrize(
    "error, code",
    [(MigrationError("why"), 1), (TypeError("a bug"), 1), (KeyboardInterrupt(), 130)],
)
def test_a_move_that_stops_exits_with_a_failure(
    error: BaseException, code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(migrate_to_postgresql, "migrate", Mock(side_effect=error))
    assert migrate_to_postgresql.main([]) == code


def test_an_error_leaves_out_the_row_it_quotes(target: sa.Engine) -> None:
    with target.connect() as conn, pytest.raises(sa.exc.IntegrityError) as caught:
        conn.exec_driver_sql(
            "INSERT INTO users (id, username, hashed_password) VALUES (1, 'x', 'secret')"
        )
    assert "secret" in str(caught.value.orig)

    reason = migrate_to_postgresql._reason(caught.value)

    assert "secret" not in reason
    assert "users" in reason
