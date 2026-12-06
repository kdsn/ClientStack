"""Central business logic shared by the agent API and the admin CLI.

Every change to desired state is written together with its task and an
audit-log entry in a single database transaction.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from whp.common import tasks as T
from whp.common.sanitize import scrub

from .db import transaction

CREDENTIAL_PREFIX = "whp1"
TOKEN_PREFIX = "whpe_"


class CoreError(Exception):
    """A request that cannot be fulfilled; message is safe to show."""

    code = "error"


class NotFound(CoreError):
    code = "not_found"


class Conflict(CoreError):
    code = "conflict"


class Forbidden(CoreError):
    code = "forbidden"


def _hash_secret(secret: str) -> str:
    # Secrets are 256-bit random values, so a fast hash is sufficient.
    return hashlib.sha256(secret.encode()).hexdigest()


def _new_id() -> str:
    return str(uuid.uuid4())


def audit(cur: psycopg.Cursor, actor: str, action: str, target: str | None, result: str,
          detail: dict[str, Any] | None = None) -> None:
    clean = {k: scrub(v, 500) if isinstance(v, str) else v for k, v in (detail or {}).items()}
    cur.execute(
        "INSERT INTO audit_log(actor, action, target, result, detail) VALUES (%s,%s,%s,%s,%s)",
        (actor, action, target, result, Jsonb(clean)),
    )


def audit_failure(conn: psycopg.Connection, actor: str, action: str, target: str | None, error: str) -> None:
    """Record a refused action in its own transaction (the main one rolled back)."""
    with transaction(conn) as cur:
        audit(cur, actor, action, target, "refused", {"error": error})


# --------------------------------------------------------------------------- admins

def set_bootstrap_token(conn: psycopg.Connection) -> str | None:
    """Create the one-time first-admin token if no admin and no token exist."""
    with transaction(conn) as cur:
        if cur.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
            return None
        row = cur.execute("SELECT token_hash, used_at FROM bootstrap WHERE id = 1 FOR UPDATE").fetchone()
        if row and (row["used_at"] or row["token_hash"]):
            return None
        token = "whpb_" + secrets.token_urlsafe(32)
        cur.execute(
            "INSERT INTO bootstrap(id, token_hash) VALUES (1, %s) "
            "ON CONFLICT (id) DO UPDATE SET token_hash = EXCLUDED.token_hash, created_at = now()",
            (_hash_secret(token),),
        )
        audit(cur, "installer", "admin.bootstrap_token.create", None, "ok")
        return token


def create_first_admin(conn: psycopg.Connection, token: str, username: str, password_hash: str,
                       actor: str) -> str:
    with transaction(conn) as cur:
        row = cur.execute("SELECT token_hash, used_at FROM bootstrap WHERE id = 1 FOR UPDATE").fetchone()
        if cur.execute("SELECT 1 FROM admins LIMIT 1").fetchone() or not row or row["used_at"]:
            raise Forbidden("the first administrator has already been created")
        if not row["token_hash"] or not hmac.compare_digest(row["token_hash"], _hash_secret(token)):
            raise Forbidden("invalid bootstrap token")
        admin_id = _new_id()
        cur.execute("INSERT INTO admins(id, username, password_hash) VALUES (%s,%s,%s)",
                    (admin_id, username, password_hash))
        cur.execute("UPDATE bootstrap SET used_at = now(), token_hash = NULL WHERE id = 1")
        audit(cur, actor, "admin.create_first", username, "ok")
        return admin_id


def admin_exists(conn: psycopg.Connection, username: str) -> bool:
    with transaction(conn) as cur:
        return cur.execute("SELECT 1 FROM admins WHERE username = %s", (username,)).fetchone() is not None


# --------------------------------------------------------------------------- customers / domains

def create_customer(conn: psycopg.Connection, actor: str, handle: str, name: str) -> dict[str, Any]:
    T._handle(handle)
    if not name or len(name) > 200:
        raise CoreError("name must be 1-200 characters")
    with transaction(conn) as cur:
        if cur.execute("SELECT 1 FROM customers WHERE handle = %s", (handle,)).fetchone():
            raise Conflict(f"customer {handle} already exists")
        cid = _new_id()
        cur.execute("INSERT INTO customers(id, handle, name) VALUES (%s,%s,%s)", (cid, handle, name))
        audit(cur, actor, "customer.create", handle, "ok", {"customer_id": cid})
        return {"id": cid, "handle": handle, "name": name}


def add_domain(conn: psycopg.Connection, actor: str, customer_handle: str, name: str) -> dict[str, Any]:
    name = name.lower().rstrip(".")
    T._hostname(name)
    with transaction(conn) as cur:
        cust = cur.execute("SELECT * FROM customers WHERE handle = %s", (customer_handle,)).fetchone()
        if not cust:
            raise NotFound(f"customer {customer_handle} not found")
        if cur.execute("SELECT 1 FROM domains WHERE name = %s", (name,)).fetchone():
            raise Conflict(f"domain {name} is already registered")
        did = _new_id()
        cur.execute("INSERT INTO domains(id, customer_id, name) VALUES (%s,%s,%s)", (did, cust["id"], name))
        audit(cur, actor, "domain.create", name, "ok", {"customer": customer_handle, "domain_id": did})
        return {"id": did, "name": name, "customer_id": str(cust["id"])}


# --------------------------------------------------------------------------- servers / enrollment

def issue_enrollment_token(conn: psycopg.Connection, actor: str, server_name: str, roles: list[str],
                           ttl_minutes: int) -> dict[str, Any]:
    roles = sorted(set(roles))
    if not roles or any(r not in T.ROLES for r in roles):
        raise CoreError("roles must be web, mail or web,mail")
    from whp.common.config import NODE_NAME_RE

    if not NODE_NAME_RE.match(server_name):
        raise CoreError("invalid server name")
    with transaction(conn) as cur:
        srv = cur.execute("SELECT status FROM servers WHERE name = %s", (server_name,)).fetchone()
        if srv and srv["status"] == "active":
            raise Conflict(f"server {server_name} is already enrolled; revoke it first to re-enroll")
        # Only one unused token per server name at a time.
        cur.execute("UPDATE enrollment_tokens SET expires_at = now() "
                    "WHERE server_name = %s AND used_at IS NULL AND expires_at > now()", (server_name,))
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        tid = _new_id()
        row = cur.execute(
            "INSERT INTO enrollment_tokens(id, token_hash, server_name, roles, created_by, expires_at) "
            "VALUES (%s,%s,%s,%s,%s, now() + %s) RETURNING expires_at",
            (tid, _hash_secret(token), server_name, roles, actor, timedelta(minutes=ttl_minutes)),
        ).fetchone()
        audit(cur, actor, "enrollment_token.issue", server_name, "ok",
              {"roles": roles, "expires_at": row["expires_at"].isoformat()})
        return {"token": token, "expires_at": row["expires_at"], "roles": roles, "server_name": server_name}


def _new_credential(cur: psycopg.Cursor, server_id: str, state: str) -> str:
    secret = secrets.token_urlsafe(32)
    cred_id = _new_id()
    cur.execute(
        "INSERT INTO server_credentials(id, server_id, secret_hash, state, activated_at) "
        "VALUES (%s,%s,%s,%s, CASE WHEN %s = 'current' THEN now() END)",
        (cred_id, server_id, _hash_secret(secret), state, state),
    )
    return f"{CREDENTIAL_PREFIX}.{cred_id}.{secret}"


def enroll(conn: psycopg.Connection, token: str, hostname: str | None, agent_version: str | None,
           remote: str | None) -> dict[str, Any]:
    with transaction(conn) as cur:
        row = cur.execute(
            "SELECT * FROM enrollment_tokens WHERE token_hash = %s FOR UPDATE", (_hash_secret(token),)
        ).fetchone()
        valid = row is not None and row["used_at"] is None and \
            cur.execute("SELECT %s > now() AS ok", (row["expires_at"],)).fetchone()["ok"]
        if not valid:
            raise Forbidden("enrollment token is invalid, expired or already used")
        existing = cur.execute("SELECT * FROM servers WHERE name = %s FOR UPDATE", (row["server_name"],)).fetchone()
        if existing and existing["status"] == "active":
            raise Conflict("server is already enrolled")
        if existing:
            server_id = existing["id"]
            cur.execute("UPDATE servers SET roles=%s, status='active', hostname=%s, agent_version=%s, "
                        "enrolled_at=now(), revoked_at=NULL WHERE id=%s",
                        (row["roles"], hostname, agent_version, server_id))
        else:
            server_id = _new_id()
            cur.execute("INSERT INTO servers(id, name, roles, hostname, agent_version) VALUES (%s,%s,%s,%s,%s)",
                        (server_id, row["server_name"], row["roles"], hostname, agent_version))
        cur.execute("UPDATE enrollment_tokens SET used_at = now(), server_id = %s WHERE id = %s",
                    (server_id, row["id"]))
        credential = _new_credential(cur, str(server_id), "current")
        audit(cur, f"server:{row['server_name']}", "server.enroll", row["server_name"], "ok",
              {"roles": row["roles"], "remote": remote, "hostname": hostname})
        return {"server_id": str(server_id), "server_name": row["server_name"], "roles": row["roles"],
                "credential": credential}


def authenticate(conn: psycopg.Connection, credential: str) -> dict[str, Any] | None:
    """Return the server row for a valid credential, else None.

    Using a pending (rotated) credential for the first time makes it current
    and revokes the previous one, so a crash during rotation never locks the
    agent out.
    """
    parts = credential.split(".")
    if len(parts) != 3 or parts[0] != CREDENTIAL_PREFIX:
        return None
    try:
        cred_id = str(uuid.UUID(parts[1]))
    except ValueError:
        return None
    with transaction(conn) as cur:
        cred = cur.execute(
            "SELECT c.*, s.status AS server_status FROM server_credentials c JOIN servers s ON s.id = c.server_id "
            "WHERE c.id = %s", (cred_id,)
        ).fetchone()
        if not cred or cred["state"] == "revoked" or cred["server_status"] != "active":
            return None
        if not hmac.compare_digest(cred["secret_hash"], _hash_secret(parts[2])):
            return None
        if cred["state"] == "pending":
            cur.execute("UPDATE server_credentials SET state='revoked', revoked_at=now() "
                        "WHERE server_id=%s AND state='current'", (cred["server_id"],))
            cur.execute("UPDATE server_credentials SET state='current', activated_at=now() WHERE id=%s", (cred_id,))
            audit(cur, "system", "server.credential.activate", str(cred["server_id"]), "ok")
        server = cur.execute("UPDATE servers SET last_seen_at = now() WHERE id = %s RETURNING *",
                             (cred["server_id"],)).fetchone()
        return dict(server)


def rotate_credential(conn: psycopg.Connection, server: dict[str, Any]) -> str:
    with transaction(conn) as cur:
        cur.execute("UPDATE server_credentials SET state='revoked', revoked_at=now() "
                    "WHERE server_id=%s AND state='pending'", (server["id"],))
        cred = _new_credential(cur, str(server["id"]), "pending")
        audit(cur, f"server:{server['name']}", "server.credential.rotate", server["name"], "ok")
        return cred


def revoke_server(conn: psycopg.Connection, actor: str, name: str) -> None:
    with transaction(conn) as cur:
        srv = cur.execute("SELECT * FROM servers WHERE name = %s FOR UPDATE", (name,)).fetchone()
        if not srv:
            raise NotFound(f"server {name} not found")
        cur.execute("UPDATE servers SET status='revoked', revoked_at=now() WHERE id=%s", (srv["id"],))
        cur.execute("UPDATE server_credentials SET state='revoked', revoked_at=now() "
                    "WHERE server_id=%s AND state<>'revoked'", (srv["id"],))
        cur.execute("UPDATE enrollment_tokens SET expires_at = now() WHERE server_name=%s AND used_at IS NULL",
                    (name,))
        active = cur.execute("SELECT count(*) AS n FROM services WHERE server_id=%s", (srv["id"],)).fetchone()["n"]
        audit(cur, actor, "server.revoke", name, "ok", {"services_still_assigned": active})


# --------------------------------------------------------------------------- services and tasks

def _server_for(cur: psycopg.Cursor, name: str, role: str) -> dict[str, Any]:
    srv = cur.execute("SELECT * FROM servers WHERE name = %s", (name,)).fetchone()
    if not srv:
        raise NotFound(f"server {name} not found")
    if srv["status"] != "active":
        raise Conflict(f"server {name} is revoked")
    if role not in srv["roles"]:
        raise Conflict(f"server {name} does not have the {role} role (roles: {','.join(srv['roles'])})")
    return srv


def _domain(cur: psycopg.Cursor, name: str) -> dict[str, Any]:
    d = cur.execute(
        "SELECT d.*, c.handle AS customer_handle FROM domains d JOIN customers c ON c.id = d.customer_id "
        "WHERE d.name = %s", (name.lower().rstrip("."),)
    ).fetchone()
    if not d:
        raise NotFound(f"domain {name} not found")
    return d


def _enqueue(cur: psycopg.Cursor, service: dict[str, Any], task_type: str, payload: dict[str, Any],
             depends_on: str | None = None) -> dict[str, Any]:
    spec = T.TASK_TYPES[task_type]
    payload = T.validate_payload(task_type, spec.version, payload)
    # Older revisions that have not completed are obsolete once a new revision exists.
    cur.execute(
        "UPDATE tasks SET status='superseded', updated_at=now(), lease_expires_at=NULL "
        "WHERE service_id=%s AND status IN ('pending','leased','failed') AND config_revision < %s",
        (service["id"], service["desired_revision"]),
    )
    task_id = _new_id()
    cur.execute(
        "INSERT INTO tasks(id, service_id, server_id, customer_id, type, type_version, config_revision, payload, "
        "depends_on) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (task_id, service["id"], service["server_id"], service["customer_id"], task_type, spec.version,
         service["desired_revision"], Jsonb(payload), depends_on),
    )
    return {"task_id": task_id, "service_id": str(service["id"]), "revision": service["desired_revision"],
            "type": task_type}


def _insert_service(cur: psycopg.Cursor, **cols: Any) -> dict[str, Any]:
    cols.setdefault("id", _new_id())
    cols["spec"] = Jsonb(cols["spec"])
    names = ", ".join(cols)
    marks = ", ".join(["%s"] * len(cols))
    return cur.execute(f"INSERT INTO services({names}) VALUES ({marks}) RETURNING *", tuple(cols.values())).fetchone()


def _wordpress_payload(svc: dict[str, Any], domain: dict[str, Any]) -> dict[str, Any]:
    spec = svc["spec"]
    payload = {
        "instance_id": str(svc["id"]), "site_id": str(svc["site_id"]), "customer_id": str(svc["customer_id"]),
        "customer_handle": domain["customer_handle"], "domain": domain["name"],
        "environment": svc["environment"], "hostname": svc["hostname"],
        "admin_email": spec["admin_email"], "site_title": spec["site_title"], "tls_mode": spec["tls_mode"],
    }
    if spec.get("aliases"):
        payload["aliases"] = spec["aliases"]
    return payload


def assign_wordpress(conn: psycopg.Connection, actor: str, *, domain: str, server: str, environment: str,
                     hostname: str, admin_email: str, site_title: str, tls_mode: str = "letsencrypt",
                     aliases: list[str] | None = None) -> dict[str, Any]:
    T._env(environment)
    with transaction(conn) as cur:
        d = _domain(cur, domain)
        srv = _server_for(cur, server, "web")
        hostname = hostname.lower().rstrip(".")
        if cur.execute("SELECT 1 FROM services WHERE kind='wordpress' AND hostname=%s", (hostname,)).fetchone():
            raise Conflict(f"host name {hostname} is already in use")
        siblings = cur.execute(
            "SELECT site_id, environment FROM services WHERE kind='wordpress' AND domain_id=%s", (d["id"],)
        ).fetchall()
        if any(s["environment"] == environment for s in siblings):
            raise Conflict(f"domain {d['name']} already has a {environment} WordPress instance")
        # Production and staging of one site share site_id; each instance has its own id.
        site_id = str(siblings[0]["site_id"]) if siblings else _new_id()
        spec = {"admin_email": admin_email, "site_title": site_title, "tls_mode": tls_mode,
                "aliases": aliases or []}
        svc = _insert_service(cur, kind="wordpress", customer_id=d["customer_id"], domain_id=d["id"],
                              server_id=srv["id"], site_id=site_id, environment=environment,
                              hostname=hostname, spec=spec)
        task = _enqueue(cur, svc, "wordpress.instance.ensure", _wordpress_payload(svc, d))
        audit(cur, actor, "wordpress.assign", hostname, "ok",
              {"server": server, "environment": environment, "site_id": site_id, **task})
        return {**task, "site_id": site_id, "server": server}


def assign_maildomain(conn: psycopg.Connection, actor: str, *, domain: str, server: str) -> dict[str, Any]:
    with transaction(conn) as cur:
        d = _domain(cur, domain)
        srv = _server_for(cur, server, "mail")
        if cur.execute("SELECT 1 FROM services WHERE kind='maildomain' AND domain_id=%s", (d["id"],)).fetchone():
            raise Conflict(f"mail for {d['name']} is already assigned")
        svc = _insert_service(cur, kind="maildomain", customer_id=d["customer_id"], domain_id=d["id"],
                              server_id=srv["id"], spec={})
        task = _enqueue(cur, svc, "mail.domain.ensure", {
            "maildomain_id": str(svc["id"]), "customer_id": str(d["customer_id"]),
            "customer_handle": d["customer_handle"], "domain": d["name"]})
        audit(cur, actor, "maildomain.assign", d["name"], "ok", {"server": server, **task})
        return {**task, "server": server}


def _mailbox_payload(svc: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    return {
        "mailbox_id": str(svc["id"]), "maildomain_id": str(svc["parent_id"]),
        "customer_id": str(svc["customer_id"]), "customer_handle": d["customer_handle"], "domain": d["name"],
        "local_part": svc["local_part"], "password_hash": svc["spec"]["password_hash"],
    }


def _latest_task(cur: psycopg.Cursor, service_id: Any) -> str | None:
    r = cur.execute("SELECT id FROM tasks WHERE service_id=%s ORDER BY config_revision DESC LIMIT 1",
                    (service_id,)).fetchone()
    return str(r["id"]) if r else None


def add_mailbox(conn: psycopg.Connection, actor: str, *, address: str, password_hash: str) -> dict[str, Any]:
    local, _, domain = address.lower().partition("@")
    T._local_part(local)
    T._password_hash(password_hash)
    with transaction(conn) as cur:
        d = _domain(cur, domain)
        parent = cur.execute("SELECT * FROM services WHERE kind='maildomain' AND domain_id=%s",
                             (d["id"],)).fetchone()
        if not parent:
            raise Conflict(f"mail for {d['name']} is not assigned to a server yet")
        _server_for(cur, cur.execute("SELECT name FROM servers WHERE id=%s",
                                     (parent["server_id"],)).fetchone()["name"], "mail")
        if cur.execute("SELECT 1 FROM services WHERE kind='mailbox' AND domain_id=%s AND local_part=%s",
                       (d["id"], local)).fetchone():
            raise Conflict(f"mailbox {local}@{d['name']} already exists")
        svc = _insert_service(cur, kind="mailbox", customer_id=d["customer_id"], domain_id=d["id"],
                              server_id=parent["server_id"], local_part=local, parent_id=parent["id"],
                              spec={"password_hash": password_hash})
        task = _enqueue(cur, svc, "mail.mailbox.ensure", _mailbox_payload(svc, d),
                        depends_on=_latest_task(cur, parent["id"]))
        audit(cur, actor, "mailbox.create", f"{local}@{d['name']}", "ok", task)
        return task


def set_mailbox_password(conn: psycopg.Connection, actor: str, *, address: str, password_hash: str) -> dict:
    local, _, domain = address.lower().partition("@")
    T._password_hash(password_hash)
    with transaction(conn) as cur:
        d = _domain(cur, domain)
        svc = cur.execute("SELECT * FROM services WHERE kind='mailbox' AND domain_id=%s AND local_part=%s "
                          "FOR UPDATE", (d["id"], local)).fetchone()
        if not svc:
            raise NotFound(f"mailbox {address} not found")
        spec = dict(svc["spec"], password_hash=password_hash)
        svc = cur.execute("UPDATE services SET spec=%s, desired_revision=desired_revision+1, status='pending', "
                          "updated_at=now() WHERE id=%s RETURNING *", (Jsonb(spec), svc["id"])).fetchone()
        task = _enqueue(cur, svc, "mail.mailbox.ensure", _mailbox_payload(svc, d))
        audit(cur, actor, "mailbox.set_password", address, "ok", task)
        return task


def resync_service(conn: psycopg.Connection, actor: str, service_id: str) -> dict[str, Any]:
    """Create a new revision of a service with its current spec (re-applies it)."""
    with transaction(conn) as cur:
        svc = cur.execute("SELECT * FROM services WHERE id=%s FOR UPDATE", (service_id,)).fetchone()
        if not svc:
            raise NotFound("service not found")
        d = cur.execute("SELECT d.*, c.handle AS customer_handle FROM domains d JOIN customers c "
                        "ON c.id=d.customer_id WHERE d.id=%s", (svc["domain_id"],)).fetchone()
        svc = cur.execute("UPDATE services SET desired_revision=desired_revision+1, status='pending', "
                          "updated_at=now() WHERE id=%s RETURNING *", (svc["id"],)).fetchone()
        if svc["kind"] == "wordpress":
            task = _enqueue(cur, svc, "wordpress.instance.ensure", _wordpress_payload(svc, d))
        elif svc["kind"] == "maildomain":
            task = _enqueue(cur, svc, "mail.domain.ensure", {
                "maildomain_id": str(svc["id"]), "customer_id": str(svc["customer_id"]),
                "customer_handle": d["customer_handle"], "domain": d["name"]})
        else:
            task = _enqueue(cur, svc, "mail.mailbox.ensure", _mailbox_payload(svc, d),
                            depends_on=_latest_task(cur, svc["parent_id"]))
        audit(cur, actor, "service.resync", service_id, "ok", task)
        return task


def retry_task(conn: psycopg.Connection, actor: str, task_id: str) -> dict[str, Any]:
    with transaction(conn) as cur:
        t = cur.execute("SELECT t.*, s.desired_revision FROM tasks t JOIN services s ON s.id=t.service_id "
                        "WHERE t.id=%s FOR UPDATE OF t", (task_id,)).fetchone()
        if not t:
            raise NotFound("task not found")
        if t["status"] not in ("failed", "rejected"):
            raise Conflict(f"only failed or rejected tasks can be retried (status: {t['status']})")
        if t["config_revision"] != t["desired_revision"]:
            raise Conflict("task is for an old revision; use `service resync` instead")
        cur.execute("UPDATE tasks SET status='pending', lease_expires_at=NULL, updated_at=now() WHERE id=%s",
                    (task_id,))
        cur.execute("UPDATE services SET status='pending', updated_at=now() WHERE id=%s", (t["service_id"],))
        audit(cur, actor, "task.retry", task_id, "ok", {"previous_error": t["last_error"]})
        return {"task_id": task_id, "status": "pending"}


def _task_view(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": str(t["id"]), "type": t["type"], "version": t["type_version"],
        "revision": t["config_revision"], "service_id": str(t["service_id"]),
        "customer_id": str(t["customer_id"]), "server_id": str(t["server_id"]),
        "attempt": t["attempts"], "payload": t["payload"],
    }


def lease_tasks(conn: psycopg.Connection, server: dict[str, Any], limit: int, lease_seconds: int) -> list[dict]:
    """Hand out this server's deliverable tasks.

    A task is deliverable when it is pending, or leased with an expired lease
    (the agent crashed or lost the connection). Only tasks addressed to the
    authenticated server, for a role it holds, at the service's current
    revision and with completed dependencies are returned.
    """
    out: list[dict] = []
    with transaction(conn) as cur:
        rows = cur.execute(
            "SELECT t.*, s.desired_revision, d.status AS dep_status FROM tasks t "
            "JOIN services s ON s.id = t.service_id LEFT JOIN tasks d ON d.id = t.depends_on "
            "WHERE t.server_id = %s AND (t.status = 'pending' OR (t.status = 'leased' AND t.lease_expires_at < now())) "
            "ORDER BY t.created_at LIMIT %s FOR UPDATE OF t SKIP LOCKED",
            (server["id"], max(1, min(limit, 20))),
        ).fetchall()
        for t in rows:
            if t["config_revision"] < t["desired_revision"]:
                cur.execute("UPDATE tasks SET status='superseded', updated_at=now() WHERE id=%s", (t["id"],))
                continue
            if T.TASK_TYPES.get(t["type"]) is None or T.role_for(t["type"]) not in server["roles"]:
                cur.execute("UPDATE tasks SET status='rejected', last_error=%s, updated_at=now() WHERE id=%s",
                            ("server does not hold the role this task requires", t["id"]))
                continue
            if t["depends_on"] and t["dep_status"] != "succeeded":
                continue
            row = cur.execute(
                "UPDATE tasks SET status='leased', attempts=attempts+1, lease_expires_at=now()+%s, updated_at=now() "
                "WHERE id=%s RETURNING *", (timedelta(seconds=lease_seconds), t["id"])
            ).fetchone()
            out.append(_task_view(row))
        if out:
            audit(cur, f"server:{server['name']}", "task.lease", server["name"], "ok",
                  {"tasks": [t["task_id"] for t in out]})
    return out


_RESULT_KEYS = {"hostname", "tls", "dns_records", "webmail", "notes", "credentials_path", "state", "message"}


def _clean_result(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in result.items():
        if k not in _RESULT_KEYS:
            continue
        clean[k] = json.loads(scrub(json.dumps(v), 4000)) if not isinstance(v, str) else scrub(v, 1000)
    return clean


def report(conn: psycopg.Connection, server: dict[str, Any], task_id: str, *, status: str, revision: int,
           error: str | None, result: Any, lease_seconds: int) -> dict[str, Any]:
    if status not in ("running", "succeeded", "failed", "rejected"):
        raise CoreError("invalid status")
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError:
        raise NotFound("task not found") from None
    actor = f"server:{server['name']}"
    with transaction(conn) as cur:
        t = cur.execute("SELECT t.*, s.desired_revision FROM tasks t JOIN services s ON s.id=t.service_id "
                        "WHERE t.id=%s FOR UPDATE OF t", (task_id,)).fetchone()
        # A node may only see and acknowledge its own tasks; others look absent.
        if not t or str(t["server_id"]) != str(server["id"]):
            raise NotFound("task not found")
        if revision != t["config_revision"]:
            raise Conflict("revision does not match the task")
        if t["status"] == "superseded":
            return {"accepted": False, "superseded": True}
        if t["status"] == "succeeded":
            return {"accepted": True, "duplicate": True}
        if status == "running":
            if t["status"] != "leased":
                raise Conflict(f"task is {t['status']}, not leased")
            cur.execute("UPDATE tasks SET lease_expires_at=now()+%s, updated_at=now() WHERE id=%s",
                        (timedelta(seconds=lease_seconds), task_id))
            return {"accepted": True}
        err = scrub(error, 1000) if error else None
        if status == "succeeded":
            cur.execute("UPDATE tasks SET status='succeeded', result=%s, last_error=NULL, lease_expires_at=NULL, "
                        "completed_at=now(), updated_at=now() WHERE id=%s", (Jsonb(_clean_result(result)), task_id))
            cur.execute("UPDATE services SET applied_revision=GREATEST(applied_revision,%s), last_error=NULL, "
                        "status = CASE WHEN desired_revision <= %s THEN 'active' ELSE status END, updated_at=now() "
                        "WHERE id=%s", (revision, revision, t["service_id"]))
        else:
            cur.execute("UPDATE tasks SET status=%s, last_error=%s, lease_expires_at=NULL, updated_at=now() "
                        "WHERE id=%s", (status, err or "unknown error", task_id))
            cur.execute("UPDATE services SET status='error', last_error=%s, updated_at=now() "
                        "WHERE id=%s AND desired_revision=%s", (err or "unknown error", t["service_id"], revision))
        audit(cur, actor, f"task.{status}", task_id, "ok" if status == "succeeded" else status,
              {"type": t["type"], "revision": revision, "error": err})
        return {"accepted": True}


def heartbeat(conn: psycopg.Connection, server: dict[str, Any], agent_version: str | None,
              hostname: str | None) -> None:
    with transaction(conn) as cur:
        cur.execute("UPDATE servers SET agent_version=COALESCE(%s, agent_version), "
                    "hostname=COALESCE(%s, hostname), last_seen_at=now() WHERE id=%s",
                    (agent_version, hostname, server["id"]))


# --------------------------------------------------------------------------- read models

def list_rows(conn: psycopg.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with transaction(conn) as cur:
        return [dict(r) for r in cur.execute(sql, params).fetchall()]
