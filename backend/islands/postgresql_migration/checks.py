"""What has to hold before, and after, the rows are copied."""

import time
from typing import Final

import sqlalchemy as sa

from islands.postgresql_migration.databases import (
    is_known_revision,
    schema_head,
    schema_revision,
)
from islands.postgresql_migration.errors import MigrationError
from logger.logger import log
from models.permission import PermissionGroup, PermissionGroupGrant
from utils.database import (
    describe_server,
    is_postgresql,
    server_version,
    unsupported_server_version,
)
from utils.database_versions import MIN_POSTGRESQL_MAJOR, NEWEST_TESTED_POSTGRESQL_MAJOR

ALEMBIC_TABLE: Final = "alembic_version"

# The tables RomM's migrations put rows in, so a database holding only these is unused.
SEEDED_TABLES: Final = frozenset(
    {ALEMBIC_TABLE, PermissionGroup.__tablename__, PermissionGroupGrant.__tablename__}
)

# A server can still list a connection for a moment after it closed.
CLOSING_SECONDS: Final = 3


def quoted(conn: sa.Connection, name: str) -> str:
    return conn.dialect.identifier_preparer.quote(name)


def row_count(conn: sa.Connection, table: str) -> int:
    count: int = conn.exec_driver_sql(
        f"SELECT COUNT(*) FROM {quoted(conn, table)}"  # nosec B608
    ).scalar_one()
    return count


def check_source(conn: sa.Connection) -> bool:
    """Stop unless `conn` holds a RomM database this release can read.

    Returns:
        Whether its schema has to be upgraded first.
    """
    if message := unsupported_server_version(conn.dialect):
        raise MigrationError(message)

    revision = schema_revision(conn)
    if revision is None:
        raise MigrationError(
            f"The database {conn.engine.url.database!r} has no RomM tables. Check "
            "DB_HOST and DB_NAME."
        )
    if not is_known_revision(revision):
        raise MigrationError(
            f"The old database is at {revision}, which this version of RomM doesn't "
            "know. Run the command from the RomM version you last used, or a newer one."
        )
    return revision != schema_head()


def check_target(conn: sa.Connection) -> None:
    """Stop unless `conn` is a supported PostgreSQL database that holds no data."""
    major, *_ = server_version(conn.dialect) or (0,)
    if major < MIN_POSTGRESQL_MAJOR:
        raise MigrationError(
            f"RomM needs PostgreSQL {MIN_POSTGRESQL_MAJOR} or newer, but the new "
            f"database runs {describe_server(conn.dialect)}."
        )
    if major > NEWEST_TESTED_POSTGRESQL_MAJOR:
        log.warning(
            f"RomM is tested up to PostgreSQL {NEWEST_TESTED_POSTGRESQL_MAJOR}, and "
            f"the new database runs {describe_server(conn.dialect)}."
        )

    tables = sa.inspect(conn).get_table_names()
    if ALEMBIC_TABLE in tables:
        # RomM created these, on a first start or in a move that failed.
        tables = [
            table
            for table in tables
            if table not in SEEDED_TABLES and _has_rows(conn, table)
        ]
    if tables:
        raise MigrationError(
            f"The new database {conn.engine.url.database!r} isn't empty: it has "
            f"{_listed(tables)}. Use an empty database, so nothing is overwritten."
        )


def check_unused(conn: sa.Connection, name: str) -> None:
    """Stop while anything else is connected to `conn`'s database.

    Args:
        name: Which database this is, for the message.
    """
    deadline = time.monotonic() + CLOSING_SECONDS
    while clients := _other_clients(conn):
        if time.monotonic() >= deadline:
            raise MigrationError(
                f"Something else is connected to the {name} database: "
                f"{_listed(clients)}. Stop RomM and close any other program using the "
                "database."
            )
        time.sleep(0.2)


def _other_clients(conn: sa.Connection) -> list[str]:
    if is_postgresql(conn):
        rows = conn.exec_driver_sql(
            "SELECT usename, client_addr::text FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            # The server's own workers have no user.
            "AND usename IS NOT NULL"
        ).all()
        return [f"{user} from {address or 'a local socket'}" for user, address in rows]

    database, own_id = conn.exec_driver_sql("SELECT DATABASE(), CONNECTION_ID()").one()
    # Without the PROCESS privilege this lists the same user's connections, and RomM's
    # are among them because the command signs in as RomM does.
    return [
        f"{row['User']} from {row['Host']}"
        for row in conn.exec_driver_sql("SHOW PROCESSLIST").mappings()
        if row["db"] == database and row["Id"] != own_id
    ]


def _has_rows(conn: sa.Connection, table: str) -> bool:
    return bool(
        conn.exec_driver_sql(
            f"SELECT EXISTS (SELECT 1 FROM {quoted(conn, table)})"  # nosec B608
        ).scalar()
    )


def _listed(items: list[str], limit: int = 5) -> str:
    unique = sorted(set(items))
    more = len(unique) - limit
    return ", ".join(unique[:limit]) + (f" and {more} more" if more > 0 else "")
