"""Read-only operations page served by the agent (127.0.0.1 by default).

Shows accounts, domains, services, task status and DNS records from the
local agent state. No secrets are shown and nothing can be changed here.
Access remotely with:  ssh -L 8790:127.0.0.1:8790 admin@node   →  http://127.0.0.1:8790/
"""

from __future__ import annotations

import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from whp import __version__

from .state import State

CSS = """body{font:14px/1.4 system-ui,sans-serif;margin:1.5rem;color:#222}h1{font-size:1.3rem}
h2{font-size:1.05rem;margin-top:1.6rem;border-bottom:1px solid #ddd}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #eee;padding:.3rem .5rem;text-align:left;vertical-align:top}
th{background:#f6f6f6}.ok{color:#176f2c}.bad{color:#b00020}.muted{color:#777}code{font-size:12px}"""


def _ts(v) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(v))) if v else ""


def _cls(status: str) -> str:
    return "ok" if status in ("active", "succeeded", "reachable") else (
        "bad" if status in ("error", "failed", "rejected") or status.startswith("unreachable") else "muted")


def render(state: State) -> str:
    e = html.escape
    meta = {k: state.get_meta(k) or "" for k in ("node_name", "roles", "server_id", "central", "last_contact",
                                                  "status")}
    resources = state.resources()
    tasks = state.recent_tasks(50)
    accounts: dict[str, set[str]] = {}
    for r in resources:
        accounts.setdefault(r["customer_handle"] or "?", set()).add(r["domain"] or "")
    out = [f"<!doctype html><html><head><meta charset=utf-8><title>{e(meta['node_name'])} – drift</title>"
           f"<meta http-equiv=refresh content=30><style>{CSS}</style></head><body>",
           f"<h1>Node {e(meta['node_name'])} <span class=muted>({e(meta['roles'])})</span></h1>",
           f"<p>Agent {e(__version__)} · server id <code>{e(meta['server_id'] or 'not enrolled')}</code> · "
           f"central: <span class={_cls(meta['central'])}>{e(meta['central'] or 'unknown')}</span>"
           f" · last contact {e(_ts(meta['last_contact']))}</p>"]
    if meta["status"]:
        out.append(f"<p class=bad>{e(meta['status'])}</p>")
    out.append("<h2>Konti</h2><table><tr><th>Kunde</th><th>Domæner</th></tr>")
    for handle, domains in sorted(accounts.items()):
        out.append(f"<tr><td>{e(handle)}</td><td>{e(', '.join(sorted(domains)))}</td></tr>")
    out.append("</table><h2>Tjenester</h2><table><tr><th>Type</th><th>Navn</th><th>Miljø</th><th>Domæne</th>"
               "<th>Revision</th><th>Status</th><th>Detaljer</th></tr>")
    dns_blocks = []
    for r in resources:
        result = json.loads(r["result"]) if r["result"] else {}
        detail = ", ".join(f"{k}: {v}" for k, v in result.items() if k in ("tls", "webmail", "notes", "state") and v)
        out.append(f"<tr><td>{e(r['type'])}</td><td>{e(r['name'] or '')}</td><td>{e(r['environment'] or '')}</td>"
                   f"<td>{e(r['domain'] or '')}</td><td>{r['applied_revision']}</td>"
                   f"<td class={_cls(r['status'])}>{e(r['status'])}</td><td>{e(detail)}</td></tr>")
        if result.get("dns_records"):
            dns_blocks.append((r["domain"], result["dns_records"]))
    out.append("</table><h2>Opgaver</h2><table><tr><th>Modtaget</th><th>Type</th><th>Rev</th><th>Status</th>"
               "<th>Fejl</th><th>Opgave-id</th></tr>")
    for t in tasks:
        out.append(f"<tr><td>{e(_ts(t['received_at']))}</td><td>{e(t['type'])}</td><td>{t['revision']}</td>"
                   f"<td class={_cls(t['status'])}>{e(t['status'])}</td><td>{e(t['error'] or '')}</td>"
                   f"<td><code>{e(t['task_id'])}</code></td></tr>")
    out.append("</table>")
    if dns_blocks:
        out.append("<h2>DNS-poster der skal oprettes hos DNS-udbyderen</h2>")
        for domain, recs in dns_blocks:
            out.append(f"<h3>{e(domain)}</h3><table><tr><th>Navn</th><th>Type</th><th>Værdi</th></tr>")
            for rec in recs:
                out.append(f"<tr><td>{e(rec.get('name', ''))}</td><td>{e(rec.get('type', ''))}</td>"
                           f"<td><code>{e(rec.get('value', ''))}</code></td></tr>")
            out.append("</table>")
    out.append("<p class=muted>Skrivebeskyttet driftsside. Hemmeligheder vises ikke.</p></body></html>")
    return "".join(out)


def serve(cfg: dict, db_path: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "whp-ops"
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802
            state = State(db_path, readonly=True)
            try:
                if self.path == "/healthz":
                    body, ctype = json.dumps({"status": "ok", "central": state.get_meta("central")}), \
                        "application/json"
                elif self.path in ("/", "/index.html"):
                    body, ctype = render(state), "text/html; charset=utf-8"
                elif self.path == "/api/state.json":
                    body = json.dumps({"resources": [dict(r) for r in state.resources()],
                                       "tasks": [dict(t) for t in state.recent_tasks(100)]}, default=str)
                    ctype = "application/json"
                else:
                    self.send_error(404)
                    return
            finally:
                state.db.close()
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            self.send_error(405, "read-only")

        do_PUT = do_DELETE = do_PATCH = do_POST

        def log_message(self, fmt: str, *args) -> None:
            pass

    httpd = ThreadingHTTPServer((cfg["agent"]["ops_page_listen"], cfg["agent"]["ops_page_port"]), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="ops-page").start()
    return httpd
