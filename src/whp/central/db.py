"""PostgreSQL access and schema migrations for the central application.

The database is reached over the local Unix socket with peer authentication
(the service runs as the `whp` system user); no database password exists.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from importlib import resources
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

DEFAULT_DSN = "dbname=whp"
MIGRATION_LOCK = 0x5748_5001  # pg_advisory_lock key


def dsn() -> str:
    return os.environ.get("WHP_DATABASE_DSN", DEFAULT_DSN)


def connect(conninfo: str | None = None) -> psycopg.Connection:
    return psycopg.connect(conninfo or dsn(), row_factory=dict_row, autocommit=False)


@contextmanager
def transaction(conn: psycopg.Connection) -> Iterator[psycopg.Cursor]:
    """Run a block in one transaction: commit on success, roll back on error."""
    with conn.transaction():
        with conn.cursor() as cur:
            yield cur


def available_migrations() -> list[tuple[str, str]]:
    files = sorted(
        p for p in resources.files("whp.central.migrations").iterdir() if p.name.endswith(".sql")
    )
    return [(p.name.removesuffix(".sql"), p.read_text(encoding="utf-8")) for p in files]


def migrate(conn: psycopg.Connection, dry_run: bool = False) -> list[str]:
    """Apply pending migrations in order, each in its own transaction.

    A failing migration rolls back completely (PostgreSQL has transactional
    DDL) and stops the run; earlier migrations stay applied. An advisory lock
    keeps two installers from migrating at the same time.
    """
    conn.autocommit = True
    applied_now: list[str] = []
    try:
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        for version, sql in available_migrations():
            if version in done:
                continue
            if dry_run:
                applied_now.append(version)
                continue
            conn.autocommit = False
            with conn.transaction():
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (version,))
            conn.autocommit = True
            applied_now.append(version)
    finally:
        conn.autocommit = True
        conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK,))
        conn.autocommit = False
    return applied_now


def pending_migrations(conn: psycopg.Connection) -> list[str]:
    conn.autocommit = True
    try:
        exists = conn.execute("SELECT to_regclass('schema_migrations') AS t").fetchone()["t"]
        done = set()
        if exists:
            done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    finally:
        conn.autocommit = False
    return [v for v, _ in available_migrations() if v not in done]
