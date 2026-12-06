"""whp-agent – hosting node agent (runs as the unprivileged whp-agent user).

Loop:
  1. enroll once with the one-time token (outbound HTTPS), store the server credential
  2. deliver queued status reports (outbox)
  3. lease tasks for this server, validate, apply through whp-helper (sudo), report
  4. rotate the credential when it is older than rotate_days

Hosted sites and mail use only local configuration; if the central is
unreachable the agent just keeps retrying and queues its reports.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from whp import __version__
from whp.common import tasks as T
from whp.common.sanitize import scrub

from .client import CentralError, CentralUnavailable, Client
from .state import State

CONFIG = os.environ.get("WHP_AGENT_CONFIG", "/etc/whp/agent.json")
STATE_DIR = os.environ.get("WHP_AGENT_STATE_DIR", "/var/lib/whp-agent")
HELPER = os.environ.get("WHP_HELPER", "/usr/local/sbin/whp-helper")
ROTATE_DAYS = 30

log = logging.getLogger("whp.agent")


def _write_private(path: str, value: str) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip() or None
    except FileNotFoundError:
        return None


class Agent:
    def __init__(self, cfg: dict[str, Any], state: State, client: Client):
        self.cfg = cfg
        self.state = state
        self.client = client
        self.roles = set(cfg["node"]["roles"])
        self.cred_path = os.path.join(STATE_DIR, "credential")
        self.token_path = os.path.join(STATE_DIR, "enroll.token")
        self.stop = threading.Event()

    # ------------------------------------------------------------ identity
    def credential(self) -> str | None:
        pending = _read(self.cred_path + ".new")
        if pending:
            # A rotation was interrupted: try the new credential first.
            try:
                self.client.call("POST", "/api/v1/agent/heartbeat", {"agent_version": __version__},
                                 credential=pending)
                os.replace(self.cred_path + ".new", self.cred_path)
                self.state.set_meta("credential_rotated_at", str(time.time()))
                log.info("credential rotation completed")
            except CentralError as exc:
                if exc.status == 401:
                    os.unlink(self.cred_path + ".new")
            except CentralUnavailable:
                return _read(self.cred_path)
        return _read(self.cred_path)

    def enroll(self) -> bool:
        token = _read(self.token_path)
        if not token:
            self.state.set_meta("status", "not enrolled: no enrollment token")
            log.warning("not enrolled and no enrollment token at %s", self.token_path)
            return False
        res = self.client.call("POST", "/api/v1/enroll", {
            "token": token, "hostname": self.cfg["node"].get("hostname") or socket.getfqdn(),
            "agent_version": __version__})
        if set(res["roles"]) != self.roles:
            log.error("central granted roles %s but this node is configured for %s", res["roles"], self.roles)
        _write_private(self.cred_path, res["credential"])
        os.unlink(self.token_path)
        self.state.set_meta("server_id", res["server_id"])
        self.state.set_meta("server_name", res["server_name"])
        self.state.set_meta("credential_rotated_at", str(time.time()))
        log.info("enrolled as %s (%s)", res["server_name"], ",".join(res["roles"]))
        return True

    def maybe_rotate(self) -> None:
        last = float(self.state.get_meta("credential_rotated_at") or "0")
        if time.time() - last < ROTATE_DAYS * 86400:
            return
        new = self.client.call("POST", "/api/v1/agent/credential/rotate")["credential"]
        _write_private(self.cred_path + ".new", new)
        self.client.credential = self.credential()

    # ------------------------------------------------------------ reporting
    def report(self, task_id: str, body: dict[str, Any]) -> None:
        try:
            self._send_report(task_id, body)
        except CentralUnavailable as exc:
            log.warning("central unavailable (%s); report for %s queued", scrub(exc), task_id)
            self.state.queue_report(task_id, body)

    def _send_report(self, task_id: str, body: dict[str, Any]) -> None:
        try:
            res = self.client.call("POST", f"/api/v1/agent/tasks/{task_id}/report", body)
            if res.get("superseded"):
                log.info("task %s was superseded by a newer revision", task_id)
        except CentralError as exc:
            # 404/409: the central no longer wants this report (other server, old revision).
            log.warning("report for %s refused: HTTP %s %s", task_id, exc.status, scrub(exc.body))

    def flush_outbox(self) -> None:
        for row in self.state.outbox():
            self._send_report(row["task_id"], json.loads(row["body"]))
            self.state.drop_report(row["id"])

    # ------------------------------------------------------------ tasks
    def run_helper(self, t: dict[str, Any]) -> dict[str, Any]:
        req = json.dumps({"version": t["version"], "payload": t["payload"]})
        try:
            cp = subprocess.run(["sudo", "-n", HELPER, "run", t["type"]], input=req, capture_output=True, text=True,
                                timeout=1800)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "helper timed out"}
        try:
            return json.loads(cp.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "error": scrub(f"helper exited {cp.returncode}: {cp.stderr.strip()[-500:]}")}

    def handle(self, t: dict[str, Any]) -> None:
        tid, rev, ttype = t["task_id"], t["revision"], t["type"]
        local = self.state.task(tid)
        if local and local["status"] == "succeeded" and local["revision"] == rev:
            # Repeated delivery of a task we already completed: just confirm it again.
            log.info("task %s already completed locally; re-confirming", tid)
            self.report(tid, {"status": "succeeded", "revision": rev,
                              "result": json.loads(local["result"] or "{}")})
            return
        try:
            payload = T.validate_payload(ttype, t["version"], t["payload"])
        except T.ValidationError as exc:
            self.state.record_task({**t, "payload": {}}, "rejected", str(exc))
            self.report(tid, {"status": "rejected", "revision": rev, "error": f"invalid task: {exc}"})
            return
        t = {**t, "payload": payload}
        if T.role_for(ttype) not in self.roles:
            msg = f"this node does not have the {T.role_for(ttype)} role"
            self.state.record_task(t, "rejected", msg)
            self.report(tid, {"status": "rejected", "revision": rev, "error": msg})
            return
        res_row = self.state.resource(T.resource_id(ttype, payload))
        if res_row and res_row["applied_revision"] > rev:
            msg = f"stale task: revision {rev} is older than applied revision {res_row['applied_revision']}"
            self.state.record_task(t, "rejected", msg)
            self.report(tid, {"status": "rejected", "revision": rev, "error": msg})
            return

        self.state.record_task(t, "running")
        try:
            self.client.call("POST", f"/api/v1/agent/tasks/{tid}/report", {"status": "running", "revision": rev})
        except (CentralError, CentralUnavailable):
            pass
        log.info("applying %s rev %s (%s)", ttype, rev, tid)
        out = self.run_helper(t)
        if out.get("ok"):
            result = out.get("result") or {}
            self.state.finish_task(tid, "succeeded", None, result)
            self.state.apply_resource(t, "active", result)
            self.report(tid, {"status": "succeeded", "revision": rev, "result": result})
            log.info("task %s succeeded", tid)
        else:
            err = scrub(out.get("error", "unknown error"))
            status = "rejected" if out.get("rejected") else "failed"
            self.state.finish_task(tid, status, err, None)
            if not res_row:
                self.state.apply_resource(t, "error", None)
            self.report(tid, {"status": status, "revision": rev, "error": err})
            log.error("task %s %s: %s", tid, status, err)

    # ------------------------------------------------------------ main loop
    def tick(self) -> None:
        if not self.client.credential:
            self.client.credential = self.credential()
        if not self.client.credential:
            if not self.enroll():
                return
            self.client.credential = self.credential()
        self.client.call("POST", "/api/v1/agent/heartbeat",
                         {"agent_version": __version__, "hostname": self.cfg["node"].get("hostname")})
        self.flush_outbox()
        self.maybe_rotate()
        for t in self.client.call("POST", "/api/v1/agent/tasks/lease", {"max": 5})["tasks"]:
            if self.stop.is_set():
                break
            self.handle(t)

    def run_forever(self) -> None:
        interval = self.cfg["agent"]["poll_interval_seconds"]
        while not self.stop.is_set():
            try:
                self.tick()
                self.state.set_meta("central", "reachable")
                self.state.set_meta("last_contact", str(time.time()))
            except CentralUnavailable as exc:
                self.state.set_meta("central", f"unreachable: {scrub(exc, 200)}")
                log.warning("central unreachable: %s", scrub(exc))
            except CentralError as exc:
                self.state.set_meta("central", f"error: HTTP {exc.status}")
                log.error("central refused request: HTTP %s %s", exc.status, scrub(exc.body))
                if exc.status == 401:
                    self.client.credential = None
                    self.state.set_meta("status", "credential rejected (revoked?)")
            except Exception as exc:  # noqa: BLE001
                log.exception("unexpected error: %s", scrub(exc))
            self.stop.wait(interval)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    with open(CONFIG, encoding="utf-8") as fh:
        cfg = json.load(fh)
    os.umask(0o077)
    state = State(os.path.join(STATE_DIR, "state.db"))
    state.set_meta("node_name", cfg["node"]["name"])
    state.set_meta("roles", ",".join(cfg["node"]["roles"]))
    client = Client(cfg["central"]["url"], cfg["central"].get("ca_file"))
    agent = Agent(cfg, state, client)

    from .opspage import serve

    serve(cfg, os.path.join(STATE_DIR, "state.db"))

    def _stop(*_):
        agent.stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("whp-agent %s starting (node %s, roles %s)", __version__, cfg["node"]["name"],
             ",".join(cfg["node"]["roles"]))
    agent.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
