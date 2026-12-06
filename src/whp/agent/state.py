"""Local agent state (SQLite): tasks seen, resources applied, reports not yet delivered.

The ops page reads this database, so it keeps working while the central is
unreachable. Secret payload fields are never stored here.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from whp.common import tasks as T

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id     TEXT PRIMARY KEY,
    type        TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    resource_id TEXT NOT NULL,
    customer_id TEXT,
    summary     TEXT NOT NULL,
    status      TEXT NOT NULL,
    error       TEXT,
    result      TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    received_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS resources (
    resource_id      TEXT PRIMARY KEY,
    type             TEXT NOT NULL,
    customer_id      TEXT,
    customer_handle  TEXT,
    domain           TEXT,
    name             TEXT,
    environment      TEXT,
    applied_revision INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL,
    result           TEXT,
    updated_at       REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class State:
    def __init__(self, path: str, readonly: bool = False):
        uri = f"file:{path}?mode=ro" if readonly else f"file:{path}"
        self.db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if not readonly:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    # ---- meta
    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    # ---- tasks / resources
    def task(self, task_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()

    def resource(self, resource_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM resources WHERE resource_id=?", (resource_id,)).fetchone()

    def record_task(self, t: dict[str, Any], status: str, error: str | None = None) -> None:
        payload = t.get("payload") or {}
        summary = json.dumps(T.redact(t["type"], payload)) if t["type"] in T.TASK_TYPES else "{}"
        rid = payload.get(T.TASK_TYPES[t["type"]].resource_field, "") if t["type"] in T.TASK_TYPES else ""
        self.db.execute(
            "INSERT INTO tasks(task_id,type,revision,resource_id,customer_id,summary,status,error,attempts,received_at) "
            "VALUES(?,?,?,?,?,?,?,?,1,?) ON CONFLICT(task_id) DO UPDATE SET status=excluded.status, "
            "error=excluded.error, attempts=tasks.attempts+1",
            (t["task_id"], t["type"], t["revision"], rid, payload.get("customer_id"), summary, status, error,
             time.time()))

    def finish_task(self, task_id: str, status: str, error: str | None, result: dict[str, Any] | None) -> None:
        self.db.execute("UPDATE tasks SET status=?, error=?, result=?, finished_at=? WHERE task_id=?",
                        (status, error, json.dumps(result) if result is not None else None, time.time(), task_id))

    def apply_resource(self, t: dict[str, Any], status: str, result: dict[str, Any] | None) -> None:
        p = t["payload"]
        name = p.get("hostname") or (f"{p['local_part']}@{p['domain']}" if "local_part" in p else p.get("domain"))
        rid = T.resource_id(t["type"], p)
        self.db.execute(
            "INSERT INTO resources(resource_id,type,customer_id,customer_handle,domain,name,environment,"
            "applied_revision,status,result,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(resource_id) DO UPDATE SET applied_revision=MAX(resources.applied_revision, "
            "excluded.applied_revision), status=excluded.status, result=excluded.result, "
            "updated_at=excluded.updated_at",
            (rid, t["type"], p.get("customer_id"), p.get("customer_handle"), p.get("domain"), name,
             p.get("environment"), t["revision"] if status == "active" else 0, status,
             json.dumps(result) if result is not None else None, time.time()))

    # ---- outbox
    def queue_report(self, task_id: str, body: dict[str, Any]) -> None:
        self.db.execute("INSERT INTO outbox(task_id, body, created_at) VALUES(?,?,?)",
                        (task_id, json.dumps(body), time.time()))

    def outbox(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM outbox ORDER BY id").fetchall()

    def drop_report(self, row_id: int) -> None:
        self.db.execute("DELETE FROM outbox WHERE id=?", (row_id,))

    # ---- read models for the ops page
    def resources(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM resources ORDER BY customer_handle, domain, type, name").fetchall()

    def recent_tasks(self, limit: int = 100) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM tasks ORDER BY received_at DESC LIMIT ?", (limit,)).fetchall()
