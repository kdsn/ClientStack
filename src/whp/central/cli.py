"""whpctl – administration CLI for the central server.

Runs on the central server as root (or the `whp` user) and talks to the
database directly through the same core functions as the API, so every change
is stored together with its task and an audit-log entry.

Secrets are never accepted as command-line arguments: passwords are prompted
for, read from a file, or generated and shown once.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import pwd
import secrets
import string
import sys
from datetime import datetime
from typing import Any

from whp.common.sanitize import scrub

from . import core, db

BOOTSTRAP_TOKEN_FILE = "/etc/whp/secrets/bootstrap-admin.token"


def _actor() -> str:
    user = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    admin = os.environ.get("WHP_ADMIN")
    return f"cli:{user}" + (f"/admin:{admin}" if admin else "")


def _bcrypt(password: str) -> str:
    import bcrypt

    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(12)).decode()


def _generate_password(n: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _read_password(args: argparse.Namespace, what: str) -> tuple[str, bool]:
    """Return (password, generated)."""
    if getattr(args, "password_file", None):
        with open(args.password_file, encoding="utf-8") as fh:
            pw = fh.readline().rstrip("\n")
        if len(pw) < 12:
            raise core.CoreError("password must be at least 12 characters")
        return pw, False
    if getattr(args, "generate_password", False) or not sys.stdin.isatty():
        return _generate_password(), True
    pw = getpass.getpass(f"{what} password: ")
    if pw != getpass.getpass("repeat: "):
        raise core.CoreError("passwords do not match")
    if len(pw) < 12:
        raise core.CoreError("password must be at least 12 characters")
    return pw, False


def _fmt(v: Any) -> str:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, list):
        return ",".join(map(str, v))
    return "" if v is None else str(v)


def _table(rows: list[dict[str, Any]], cols: list[str], as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, default=str, indent=2))
        return
    if not rows:
        print("(none)")
        return
    data = [[_fmt(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in data)) for i, c in enumerate(cols)]
    print("  ".join(c.upper().ljust(w) for c, w in zip(cols, widths)))
    for row in data:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)))


def _print(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, default=str, indent=2))


# --------------------------------------------------------------------------- commands

def cmd_migrate(conn, args) -> int:
    if args.check:
        pending = db.pending_migrations(conn)
        print("pending: " + (", ".join(pending) if pending else "none"))
        return 0
    applied = db.migrate(conn)
    print("applied: " + (", ".join(applied) if applied else "none (schema up to date)"))
    return 0


def cmd_admin_bootstrap_token(conn, args) -> int:
    token = core.set_bootstrap_token(conn)
    if token is None:
        print("bootstrap token not created: an administrator or an unused token already exists")
        return 0
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token + "\n")
    print(f"one-time bootstrap token written to {args.out}")
    return 0


def cmd_admin_init(conn, args) -> int:
    with open(args.token_file, encoding="utf-8") as fh:
        token = fh.read().strip()
    pw, generated = _read_password(args, f"administrator {args.username}")
    core.create_first_admin(conn, token, args.username, _bcrypt(pw), _actor())
    try:
        os.unlink(args.token_file)
    except OSError:
        pass
    print(f"administrator {args.username} created; the bootstrap token is used up and was deleted")
    if generated:
        print(f"generated password (shown once): {pw}")
    return 0


def cmd_customer_create(conn, args) -> int:
    _print(core.create_customer(conn, _actor(), args.handle, args.name))
    return 0


def cmd_customer_list(conn, args) -> int:
    _table(core.list_rows(conn, "SELECT id, handle, name, created_at FROM customers ORDER BY created_at"),
           ["id", "handle", "name", "created_at"], args.json)
    return 0


def cmd_domain_add(conn, args) -> int:
    _print(core.add_domain(conn, _actor(), args.customer, args.name))
    return 0


def cmd_domain_list(conn, args) -> int:
    _table(core.list_rows(conn, "SELECT d.name, c.handle AS customer, d.id, d.created_at FROM domains d "
                                "JOIN customers c ON c.id=d.customer_id ORDER BY d.name"),
           ["name", "customer", "id", "created_at"], args.json)
    return 0


def cmd_server_token(conn, args) -> int:
    roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    res = core.issue_enrollment_token(conn, _actor(), args.name, roles, args.ttl)
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(res["token"] + "\n")
        print(f"enrollment token for {args.name} ({','.join(res['roles'])}) written to {args.out}; "
              f"single use, expires {_fmt(res['expires_at'])} UTC")
    else:
        print(res["token"])
        print(f"# single use, roles {','.join(res['roles'])}, expires {_fmt(res['expires_at'])} UTC",
              file=sys.stderr)
    return 0


def cmd_server_list(conn, args) -> int:
    _table(core.list_rows(conn, "SELECT name, roles, status, hostname, agent_version, last_seen_at, id "
                                "FROM servers ORDER BY name"),
           ["name", "roles", "status", "hostname", "agent_version", "last_seen_at", "id"], args.json)
    return 0


def cmd_server_revoke(conn, args) -> int:
    core.revoke_server(conn, _actor(), args.name)
    print(f"server {args.name} revoked: its credentials no longer work and unused tokens are expired")
    return 0


def cmd_wordpress_assign(conn, args) -> int:
    aliases = [a for a in (args.alias or [])]
    _print(core.assign_wordpress(conn, _actor(), domain=args.domain, server=args.server, environment=args.env,
                                 hostname=args.hostname, admin_email=args.admin_email,
                                 site_title=args.title or args.hostname, tls_mode=args.tls, aliases=aliases))
    return 0


def cmd_mail_assign(conn, args) -> int:
    _print(core.assign_maildomain(conn, _actor(), domain=args.domain, server=args.server))
    return 0


def cmd_mailbox_add(conn, args) -> int:
    pw, generated = _read_password(args, args.address)
    res = core.add_mailbox(conn, _actor(), address=args.address, password_hash="{BLF-CRYPT}" + _bcrypt(pw))
    _print(res)
    if generated:
        print(f"generated password for {args.address} (shown once): {pw}")
    return 0


def cmd_mailbox_set_password(conn, args) -> int:
    pw, generated = _read_password(args, args.address)
    _print(core.set_mailbox_password(conn, _actor(), address=args.address,
                                     password_hash="{BLF-CRYPT}" + _bcrypt(pw)))
    if generated:
        print(f"generated password for {args.address} (shown once): {pw}")
    return 0


SERVICE_SQL = (
    "SELECT s.id, s.kind, c.handle AS customer, d.name AS domain, "
    "COALESCE(s.hostname, CASE WHEN s.kind='mailbox' THEN s.local_part || '@' || d.name ELSE d.name END) AS name, "
    "s.environment AS env, v.name AS server, s.desired_revision AS desired, s.applied_revision AS applied, "
    "s.status, s.last_error FROM services s JOIN customers c ON c.id=s.customer_id "
    "JOIN domains d ON d.id=s.domain_id JOIN servers v ON v.id=s.server_id"
)


def cmd_service_list(conn, args) -> int:
    where, params = [], []
    if args.customer:
        where.append("c.handle = %s")
        params.append(args.customer)
    if args.server:
        where.append("v.name = %s")
        params.append(args.server)
    sql = SERVICE_SQL + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY d.name, s.kind, name"
    rows = core.list_rows(conn, sql, tuple(params))
    _table(rows, ["id", "kind", "customer", "name", "env", "server", "desired", "applied", "status", "last_error"],
           args.json)
    return 0


def cmd_service_resync(conn, args) -> int:
    _print(core.resync_service(conn, _actor(), args.id))
    return 0


TASK_SQL = (
    "SELECT t.id, t.type, t.config_revision AS rev, v.name AS server, c.handle AS customer, t.status, "
    "t.attempts, t.updated_at, t.last_error, t.service_id FROM tasks t JOIN servers v ON v.id=t.server_id "
    "JOIN customers c ON c.id=t.customer_id"
)


def cmd_task_list(conn, args) -> int:
    where, params = [], []
    if args.status:
        where.append("t.status = %s")
        params.append(args.status)
    if args.server:
        where.append("v.name = %s")
        params.append(args.server)
    sql = TASK_SQL + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY t.created_at DESC LIMIT %s"
    params.append(args.limit)
    _table(core.list_rows(conn, sql, tuple(params)),
           ["id", "type", "rev", "server", "customer", "status", "attempts", "updated_at", "last_error"], args.json)
    return 0


def cmd_task_show(conn, args) -> int:
    rows = core.list_rows(conn, "SELECT * FROM tasks WHERE id::text = %s", (args.id,))
    if not rows:
        raise core.NotFound("task not found")
    from whp.common.tasks import redact

    row = rows[0]
    row["payload"] = redact(row["type"], row["payload"])
    _print(row)
    return 0


def cmd_task_retry(conn, args) -> int:
    _print(core.retry_task(conn, _actor(), args.id))
    return 0


def cmd_audit(conn, args) -> int:
    rows = core.list_rows(conn, "SELECT at, actor, action, target, result, detail FROM audit_log "
                                "ORDER BY id DESC LIMIT %s", (args.limit,))
    for r in rows:
        r["detail"] = json.dumps(r["detail"], default=str) if r["detail"] else ""
    _table(rows, ["at", "actor", "action", "target", "result", "detail"], args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="whpctl", description="Central administration CLI")
    p.add_argument("--json", action="store_true", help="JSON output for list commands")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(parent, name, func, help_):
        sp = parent.add_parser(name, help=help_)
        sp.set_defaults(func=func)
        return sp

    m = add(sub, "migrate", cmd_migrate, "apply database migrations")
    m.add_argument("--check", action="store_true", help="only list pending migrations")

    adm = sub.add_parser("admin", help="administrators").add_subparsers(dest="sub", required=True)
    a = add(adm, "bootstrap-token", cmd_admin_bootstrap_token, "create the one-time first-admin token (installer)")
    a.add_argument("--out", default=BOOTSTRAP_TOKEN_FILE)
    a = add(adm, "init", cmd_admin_init, "create the first administrator using the one-time token")
    a.add_argument("--username", required=True)
    a.add_argument("--token-file", default=BOOTSTRAP_TOKEN_FILE)
    a.add_argument("--password-file")
    a.add_argument("--generate-password", action="store_true")

    cu = sub.add_parser("customer", help="customers").add_subparsers(dest="sub", required=True)
    a = add(cu, "create", cmd_customer_create, "create a customer")
    a.add_argument("--handle", required=True, help="short id, e.g. kunde1")
    a.add_argument("--name", required=True)
    add(cu, "list", cmd_customer_list, "list customers")

    do = sub.add_parser("domain", help="domains").add_subparsers(dest="sub", required=True)
    a = add(do, "add", cmd_domain_add, "register a domain for a customer")
    a.add_argument("--customer", required=True)
    a.add_argument("--name", required=True)
    add(do, "list", cmd_domain_list, "list domains")

    sv = sub.add_parser("server", help="hosting servers").add_subparsers(dest="sub", required=True)
    a = add(sv, "token", cmd_server_token, "issue a one-time enrollment token bound to a server name and roles")
    a.add_argument("--name", required=True)
    a.add_argument("--roles", required=True, help="web, mail or web,mail")
    a.add_argument("--ttl", type=int, default=int(os.environ.get("WHP_ENROLLMENT_TTL_MINUTES", "30")),
                   help="minutes")
    a.add_argument("--out", help="write the token to this file (mode 0600) instead of stdout")
    add(sv, "list", cmd_server_list, "list servers")
    a = add(sv, "revoke", cmd_server_revoke, "revoke a server identity")
    a.add_argument("name")

    wp = sub.add_parser("wordpress", help="WordPress instances").add_subparsers(dest="sub", required=True)
    a = add(wp, "assign", cmd_wordpress_assign, "create a WordPress instance on a web server")
    a.add_argument("--domain", required=True)
    a.add_argument("--server", required=True)
    a.add_argument("--env", choices=["production", "staging"], default="production")
    a.add_argument("--hostname", required=True)
    a.add_argument("--alias", action="append", help="extra host name (repeatable)")
    a.add_argument("--admin-email", required=True)
    a.add_argument("--title")
    a.add_argument("--tls", choices=["letsencrypt", "selfsigned"], default="letsencrypt")

    ml = sub.add_parser("mail", help="mail domains").add_subparsers(dest="sub", required=True)
    a = add(ml, "assign", cmd_mail_assign, "host mail for a domain on a mail server")
    a.add_argument("--domain", required=True)
    a.add_argument("--server", required=True)

    mb = sub.add_parser("mailbox", help="mailboxes").add_subparsers(dest="sub", required=True)
    for name, func in (("add", cmd_mailbox_add), ("set-password", cmd_mailbox_set_password)):
        a = add(mb, name, func, f"mailbox {name}")
        a.add_argument("address")
        a.add_argument("--password-file", help="read the password from the first line of this file")
        a.add_argument("--generate-password", action="store_true", help="generate and print once")

    se = sub.add_parser("service", help="provisioned services").add_subparsers(dest="sub", required=True)
    a = add(se, "list", cmd_service_list, "list services with status and errors")
    a.add_argument("--customer")
    a.add_argument("--server")
    a = add(se, "resync", cmd_service_resync, "re-apply a service as a new revision")
    a.add_argument("id")

    ta = sub.add_parser("task", help="tasks").add_subparsers(dest="sub", required=True)
    a = add(ta, "list", cmd_task_list, "list tasks")
    a.add_argument("--status")
    a.add_argument("--server")
    a.add_argument("--limit", type=int, default=50)
    a = add(ta, "show", cmd_task_show, "show one task (secrets redacted)")
    a.add_argument("id")
    a = add(ta, "retry", cmd_task_retry, "re-queue a failed task")
    a.add_argument("id")

    a = add(sub, "audit", cmd_audit, "show the audit log")
    a.add_argument("--limit", type=int, default=50)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        print(f"whpctl: cannot connect to the database: {scrub(exc)}", file=sys.stderr)
        return 3
    try:
        return args.func(conn, args)
    except core.CoreError as exc:
        print(f"whpctl: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"whpctl: {exc.filename}: file not found", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
