import os
import sys
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

BCRYPT_HASH = "{BLF-CRYPT}$2b$12$" + "a" * 53


@pytest.fixture()
def pg():
    """A fresh, migrated PostgreSQL database per test (needs WHP_TEST_PG)."""
    base = os.environ.get("WHP_TEST_PG")
    if not base:
        pytest.skip("WHP_TEST_PG not set (run scripts/test.sh)")
    import psycopg

    from whp.central import db

    name = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(base + " dbname=postgres", autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    dsn = f"{base} dbname={name}"
    conn = db.connect(dsn)
    db.migrate(conn)
    os.environ["WHP_DATABASE_DSN"] = dsn
    yield conn
    conn.close()
    with psycopg.connect(base + " dbname=postgres", autocommit=True) as admin:
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
