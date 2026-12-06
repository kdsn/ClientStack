"""HTTP API used by hosting agents.

Runs under uvicorn on 127.0.0.1 behind nginx, which terminates HTTPS.
Every agent request is authenticated with the server credential, and every
read or status update is scoped to the authenticated server's ID and roles.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Literal

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from whp import __version__
from whp.common.sanitize import scrub

from . import core, db

log = logging.getLogger("whp.central.api")

LEASE_SECONDS = int(os.environ.get("WHP_TASK_LEASE_SECONDS", "600"))


class _Pool:
    """Tiny per-request connection helper (the API is low-volume)."""

    @staticmethod
    def get():
        conn = db.connect()
        try:
            yield conn
        finally:
            conn.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield


app = FastAPI(title="WordPress hosting platform – central", version=__version__, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(core.CoreError)
async def _core_error(_req: Request, exc: core.CoreError) -> JSONResponse:
    status = {"not_found": 404, "conflict": 409, "forbidden": 403}.get(exc.code, 400)
    return JSONResponse({"error": exc.code, "detail": scrub(str(exc), 500)}, status_code=status)


@app.exception_handler(psycopg.Error)
async def _db_error(_req: Request, exc: psycopg.Error) -> JSONResponse:
    log.error("database error: %s", scrub(exc))
    return JSONResponse({"error": "database_error"}, status_code=503)


def _remote(req: Request) -> str | None:
    return req.headers.get("x-real-ip") or (req.client.host if req.client else None)


def current_server(authorization: str = Header(default=""), conn=Depends(_Pool.get)) -> dict[str, Any]:
    scheme, _, credential = authorization.partition(" ")
    server = core.authenticate(conn, credential.strip()) if scheme.lower() == "bearer" else None
    if server is None:
        raise HTTPException(status_code=401, detail="invalid or revoked server credential",
                            headers={"WWW-Authenticate": "Bearer"})
    return server


class EnrollIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    hostname: str | None = Field(default=None, max_length=253)
    agent_version: str | None = Field(default=None, max_length=64)


class HeartbeatIn(BaseModel):
    agent_version: str | None = Field(default=None, max_length=64)
    hostname: str | None = Field(default=None, max_length=253)


class LeaseIn(BaseModel):
    max: int = Field(default=5, ge=1, le=20)


class ReportIn(BaseModel):
    status: Literal["running", "succeeded", "failed", "rejected"]
    revision: int = Field(ge=1)
    error: str | None = Field(default=None, max_length=4000)
    result: dict[str, Any] | None = None


@app.get("/healthz")
def healthz(conn=Depends(_Pool.get)) -> dict[str, Any]:
    pending = db.pending_migrations(conn)
    if pending:
        raise HTTPException(status_code=503, detail={"status": "migrations_pending", "pending": pending})
    return {"status": "ok", "version": __version__}


@app.post("/api/v1/enroll")
def enroll(body: EnrollIn, request: Request, conn=Depends(_Pool.get)) -> dict[str, Any]:
    try:
        return core.enroll(conn, body.token, body.hostname, body.agent_version, _remote(request))
    except core.CoreError as exc:
        core.audit_failure(conn, "anonymous", "server.enroll", None, f"{exc} (from {_remote(request)})")
        raise


@app.post("/api/v1/agent/heartbeat")
def heartbeat(body: HeartbeatIn, server=Depends(current_server), conn=Depends(_Pool.get)) -> dict[str, Any]:
    core.heartbeat(conn, server, body.agent_version, body.hostname)
    return {"server_id": str(server["id"]), "name": server["name"], "roles": server["roles"]}


@app.post("/api/v1/agent/credential/rotate")
def rotate(server=Depends(current_server), conn=Depends(_Pool.get)) -> dict[str, Any]:
    return {"credential": core.rotate_credential(conn, server)}


@app.post("/api/v1/agent/tasks/lease")
def lease(body: LeaseIn, server=Depends(current_server), conn=Depends(_Pool.get)) -> dict[str, Any]:
    return {"tasks": core.lease_tasks(conn, server, body.max, LEASE_SECONDS)}


@app.post("/api/v1/agent/tasks/{task_id}/report")
def report(task_id: str, body: ReportIn, server=Depends(current_server),
           conn=Depends(_Pool.get)) -> dict[str, Any]:
    try:
        return core.report(conn, server, task_id, status=body.status, revision=body.revision, error=body.error,
                           result=body.result, lease_seconds=LEASE_SECONDS)
    except core.NotFound:
        core.audit_failure(conn, f"server:{server['name']}", "task.report", task_id, "task not found for server")
        raise
