"""The two databases of a move to PostgreSQL, and how each reaches the current schema."""

import json
import os
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.pool import NullPool

from config import (
    ROMM_DB_DRIVER,
    TARGET_DB_HOST,
    TARGET_DB_NAME,
    TARGET_DB_PASSWD,
    TARGET_DB_PORT,
    TARGET_DB_QUERY_JSON,
    TARGET_DB_USER,
)
from islands.postgresql_migration.errors import MigrationError
from utils.database import get_db_url, is_mysql_server

BACKEND_ROOT: Final = Path(__file__).resolve().parents[2]

# A slow PostgreSQL disk stalls the reads, and the server drops a stalled reader after this.
SOURCE_WRITE_TIMEOUT_SECONDS: Final = 3600


def target_url() -> sa.URL:
    """The PostgreSQL connection URL built from the TARGET_DB_* settings."""
    settings = {
        "TARGET_DB_HOST": TARGET_DB_HOST,
        "TARGET_DB_USER": TARGET_DB_USER,
        "TARGET_DB_PASSWD": TARGET_DB_PASSWD,
    }
    if missing := [name for name, value in settings.items() if not value]:
        raise MigrationError(
            f"Set {', '.join(missing)} to the new PostgreSQL database's settings."
        )
    try:
        query = json.loads(TARGET_DB_QUERY_JSON) if TARGET_DB_QUERY_JSON else {}
    except ValueError as exc:
        raise MigrationError(f"TARGET_DB_QUERY_JSON is not valid JSON: {exc}") from exc

    return sa.URL.create(
        drivername="postgresql+psycopg",
        username=TARGET_DB_USER,
        password=TARGET_DB_PASSWD,
        host=TARGET_DB_HOST,
        port=TARGET_DB_PORT,
        database=TARGET_DB_NAME,
        query=query,
    )


def source_engine() -> sa.Engine:
    """The MariaDB or MySQL database RomM uses now, from its usual settings."""
    if ROMM_DB_DRIVER not in ("mariadb", "mysql"):
        raise MigrationError(
            f"ROMM_DB_DRIVER is {ROMM_DB_DRIVER}. Keep RomM's own database settings "
            "on the MariaDB or MySQL database you are moving from, and put the "
            "PostgreSQL ones in TARGET_DB_*."
        )
    return sa.create_engine(get_db_url(), poolclass=NullPool, hide_parameters=True)


def target_engine() -> sa.Engine:
    return sa.create_engine(target_url(), poolclass=NullPool, hide_parameters=True)


def begin_source_read(conn: sa.Connection) -> None:
    """Make the server refuse writes from `conn`, and give its reads one snapshot.

    The session keeps the server's time zone. RomM never sets one, so on a server
    outside UTC only that zone gives back the times RomM wrote.
    """
    conn.exec_driver_sql(
        "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )
    conn.exec_driver_sql(
        f"SET SESSION net_write_timeout = {SOURCE_WRITE_TIMEOUT_SECONDS}"
    )
    if is_mysql_server(conn.dialect):
        conn.exec_driver_sql("SET SESSION max_execution_time = 0")
        # Its cached table statistics can be a day old.
        conn.exec_driver_sql("SET SESSION information_schema_stats_expiry = 0")
    else:
        conn.exec_driver_sql("SET SESSION max_statement_time = 0")
    # The settings apply from the next transaction on.
    conn.commit()


def _script_directory() -> ScriptDirectory:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


def schema_revision(conn: sa.Connection) -> str | None:
    """The migration `conn`'s database is at, or None when RomM never set it up."""
    return MigrationContext.configure(conn).get_current_revision()


def schema_head() -> str:
    """The migration this RomM release needs."""
    head = _script_directory().get_current_head()
    assert head is not None
    return head


def is_known_revision(revision: str) -> bool:
    """Whether this RomM release has the migration, which a newer one's database fails."""
    try:
        return _script_directory().get_revision(revision) is not None
    except CommandError:
        return False


def _run_migrations(env: dict[str, str]) -> None:
    result = subprocess.run(  # nosec B603
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND_ROOT, env=env
    )
    if result.returncode:
        raise MigrationError(
            "The database migrations failed. The log above says which one and why."
        )


def upgrade_source() -> None:
    """Migrate the source as a normal RomM start does."""
    _run_migrations(dict(os.environ))


def romm_settings(url: sa.URL) -> dict[str, str]:
    """The RomM settings that make the PostgreSQL database at `url` its own."""
    return {
        "ROMM_DB_DRIVER": "postgresql",
        "DB_HOST": url.host or "",
        "DB_PORT": str(url.port or ""),
        "DB_NAME": url.database or "",
        "DB_USER": url.username or "",
        "DB_PASSWD": url.password or "",
        "DB_QUERY_JSON": json.dumps(dict(url.query)) if url.query else "",
    }


def create_target_schema(url: sa.URL) -> None:
    """Create RomM's tables in the database at `url`."""
    # Some old migrations read the settings and the data folder, so they get a process
    # that sees neither the source nor the user's files.
    with tempfile.TemporaryDirectory(prefix="romm-postgresql-") as empty_folder:
        # Without a config file, RomM warns that it creates one.
        config_file = Path(empty_folder, "config", "config.yml")
        config_file.parent.mkdir()
        config_file.touch()
        _run_migrations(
            os.environ | romm_settings(url) | {"ROMM_BASE_PATH": empty_folder}
        )
