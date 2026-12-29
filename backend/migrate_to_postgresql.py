"""Copy RomM's MariaDB or MySQL database into a new, empty PostgreSQL one.

Run from the backend directory with RomM stopped. The usual ROMM_DB_DRIVER and DB_*
settings name the old database, and TARGET_DB_* the new one:

    python3 migrate_to_postgresql.py
"""

import argparse
import sys
import time
from collections.abc import Sequence

import psycopg
import sqlalchemy as sa

from islands.postgresql_migration import checks, databases
from islands.postgresql_migration.errors import MigrationError
from islands.postgresql_migration.table_copy import CopyResult, copy_database
from islands.postgresql_migration.verification import Report, report_lines, verify_copy
from logger.log_stream_handler import LogStreamHandler
from logger.logger import log
from models import load_all_models
from utils.database import describe_server


def migrate(*, backup_done: bool) -> tuple[CopyResult, Report]:
    """Run the whole move, keeping nothing in the new database unless all of it worked.

    Args:
        backup_done: The user already confirmed a backup, so don't ask.
    """
    source_engine, target_engine = databases.source_engine(), databases.target_engine()

    with source_engine.connect() as source, target_engine.connect() as target:
        log.info(f"Moving from: {describe_server(source.dialect)}")
        log.info(f"Moving to: {describe_server(target.dialect)}")
        checks.check_target(target)
        outdated = checks.check_source(source)
        checks.check_unused(source, "old")
        checks.check_unused(target, "new")

    if outdated:
        _confirm_backup(backup_done)
        log.info(
            "Upgrading the old database to this version of RomM. This can take "
            "several minutes on a large library."
        )
        databases.upgrade_source()
    log.info("Creating RomM's tables in the new database")
    databases.create_target_schema(target_engine.url)

    with source_engine.connect() as source, target_engine.connect() as target:
        databases.begin_source_read(source)
        with target.begin():
            result = copy_database(source, target)
            log.info("Preparing the new database for use")
            target.exec_driver_sql("ANALYZE")
            log.info("Comparing row counts and sample records")
            report = verify_copy(source, target, result)
            # A RomM started meanwhile may have saved rows the copy didn't see.
            checks.check_unused(source, "old")
    return result, report


def _confirm_backup(backup_done: bool) -> None:
    log.warning(
        "The old database is from an earlier version of RomM and has to be upgraded "
        "first, as starting RomM would do. That is the only change made to it, and it "
        "can't be undone, so back up the old database before you continue."
    )
    if backup_done:
        return
    if not sys.stdin.isatty():
        raise MigrationError(
            "Back up the old database, then run the command again with --backup-done."
        )
    if input("Do you have a backup? Type yes to continue: ").strip().lower() != "yes":
        raise MigrationError("Stopped, because there is no backup yet.")


def _reason(exc: Exception) -> str:
    """Why `exc` stopped the move, without the row values a driver's error can quote."""
    cause = getattr(exc, "orig", None) or exc
    if isinstance(cause, psycopg.Error) and cause.diag.message_primary:
        place = ".".join(filter(None, (cause.diag.table_name, cause.diag.column_name)))
        where = f" (in {place})" if place else ""
        return f"PostgreSQL reported: {cause.diag.message_primary}{where}"
    return str(cause)


def _report_success(result: CopyResult, report: Report, seconds: float) -> None:
    url = databases.target_url()
    for line in report_lines(report):
        log.info(line)
    for name, table in report.rebuilt.items():
        if table.new_rows > table.old_rows:
            log.info(
                f"{name} has more rows than before, because PostgreSQL keeps names "
                "apart that differ only in capital letters or accents."
            )
        elif table.new_rows < table.old_rows:
            log.warning(
                f"{name} has fewer rows than before, so search, filters or collections "
                "may miss some games. No other data is affected. Please report this to "
                "RomM."
            )
    for column, count in sorted(result.cleaned.items()):
        log.warning(
            f"Removed characters PostgreSQL can't store from {count:,} values in {column}"
        )
    if result.unknown_tables:
        log.warning(
            "Not copied, because RomM doesn't use these tables: "
            f"{', '.join(result.unknown_tables)}"
        )
    log.info(
        f"SUCCESS: copied {report.rows:,} rows from {len(report.copied)} tables in "
        f"{seconds:,.0f} seconds. Every row count matches, and so do all "
        f"{report.compared:,} sample records."
    )
    log.info(
        "To switch RomM to the new database, set ROMM_DB_DRIVER=postgresql, "
        f"DB_HOST={url.host}, DB_PORT={url.port}, DB_NAME={url.database}, "
        f"DB_USER={url.username} and DB_PASSWD to the value of TARGET_DB_PASSWD, remove "
        "the TARGET_DB_* settings, and start RomM."
    )
    log.info(
        "Keep the old database until you have checked that everything is there. To go "
        "back, restore the old settings."
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy RomM's MariaDB or MySQL database into a new, empty "
        "PostgreSQL one. Stop RomM first. The TARGET_DB_* settings name the new "
        "database."
    )
    parser.add_argument(
        "--backup-done",
        action="store_true",
        help="confirm that you have a backup of the old database, for running "
        "without a terminal",
    )
    args = parser.parse_args(argv)

    # The log viewer's Redis isn't needed here, and may not be running.
    for handler in log.handlers[:]:
        if isinstance(handler, LogStreamHandler):
            log.removeHandler(handler)
    load_all_models()

    started = time.monotonic()
    try:
        result, report = migrate(backup_done=args.backup_done)
    except Exception as exc:
        if isinstance(exc, (MigrationError, sa.exc.SQLAlchemyError, psycopg.Error)):
            log.error(f"FAILED: {_reason(exc)}")
        else:
            log.exception("FAILED: an unexpected error. Please report it to RomM.")
        log.error(
            "The new database holds none of your data, and the old one still works. "
            "Fix the problem and run the command again."
        )
        return 1
    except KeyboardInterrupt:
        log.error("STOPPED: the new database holds none of your data. Run it again.")
        return 130
    _report_success(result, report, time.monotonic() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
