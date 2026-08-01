"""Idempotent schema creation.

``schema.sql`` is migration ``0001`` and is written entirely with
``CREATE ... IF NOT EXISTS``, so re-running it is a no-op. Later changes go in
``src/kirana/migrations/NNNN_description.sql`` and are applied in filename order.

Applied migrations are recorded in ``schema_migrations`` along with a checksum of
the file. If a file that has already been applied is edited, migrating again
raises rather than silently diverging — a schema that differs from the file that
claims to describe it is worse than an error.

Usage::

    python -m kirana.migrate                  # migrate the default database
    python -m kirana.migrate --seed           # migrate and load seed data
    python -m kirana.migrate --db /tmp/x.db --reset --seed
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

from .db import connect, transaction

__all__ = ["BASELINE", "MigrationError", "migrate", "migration_files"]

PACKAGE_DIR = Path(__file__).resolve().parent
BASELINE = PACKAGE_DIR / "schema.sql"
MIGRATIONS_DIR = PACKAGE_DIR / "migrations"


class MigrationError(RuntimeError):
    pass


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def migration_files() -> list[tuple[str, Path]]:
    """Ordered ``(version, path)`` pairs. Baseline first, then ``migrations/``."""
    files: list[tuple[str, Path]] = [("0001", BASELINE)]
    if MIGRATIONS_DIR.is_dir():
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = path.stem.split("_", 1)[0]
            if version == "0001":
                raise MigrationError("0001 is reserved for schema.sql")
            files.append((version, path))
    return files


def _ensure_bookkeeping(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    TEXT PRIMARY KEY,
            filename   TEXT NOT NULL,
            checksum   TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
        """
    )


def migrate(conn: sqlite3.Connection | None = None, *, path: str | Path | None = None,
            verbose: bool = False) -> list[str]:
    """Apply any outstanding migrations. Returns the versions applied this run."""
    conn = conn or connect(path)
    _ensure_bookkeeping(conn)

    applied: dict[str, str] = {
        row["version"]: row["checksum"]
        for row in conn.execute("SELECT version, checksum FROM schema_migrations")
    }

    newly_applied: list[str] = []
    for version, file_path in migration_files():
        sql = file_path.read_text(encoding="utf-8")
        checksum = _checksum(sql)

        if version in applied:
            if applied[version] != checksum:
                raise MigrationError(
                    f"migration {version} ({file_path.name}) has changed since it was "
                    f"applied (recorded {applied[version]}, file {checksum}). "
                    f"Add a new migration instead of editing an applied one."
                )
            continue

        # executescript() manages its own transaction boundaries in the stdlib
        # driver, so it is run outside `transaction()` rather than fighting it.
        # Every statement in a migration is IF NOT EXISTS, so a migration that
        # fails half way is completed by simply running migrate again.
        conn.executescript(sql)
        with transaction(conn):
            conn.execute(
                "INSERT INTO schema_migrations(version, filename, checksum) VALUES (?,?,?)",
                (version, file_path.name, checksum),
            )
        newly_applied.append(version)
        if verbose:
            print(f"applied {version}  {file_path.name}", file=sys.stderr)

    return newly_applied


def _reset(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create or update the kirana database")
    parser.add_argument("--db", help="database path (default: $KIRANA_DB_PATH or data/kirana.db)")
    parser.add_argument("--reset", action="store_true", help="delete the database first")
    parser.add_argument("--seed", action="store_true", help="load the seed catalogue")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    from .db import db_path as default_db_path

    target = Path(args.db) if args.db else default_db_path()
    if args.reset:
        _reset(target)

    conn = connect(target)
    applied = migrate(conn, verbose=not args.quiet)

    if args.seed:
        from .seed import seed

        counts = seed(conn)
        if not args.quiet:
            print(f"seeded: {counts}", file=sys.stderr)

    if not args.quiet:
        print(f"database ready at {target} (applied: {applied or 'nothing new'})", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
