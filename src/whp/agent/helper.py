"""whp-helper – the only privileged entry point of the hosting agent.

The agent runs as the unprivileged `whp-agent` user and may run exactly one
command as root through sudo:  /usr/local/sbin/whp-helper run <task-type>
The task payload is read as JSON from stdin (never argv), validated again
here against the fixed task schemas, checked against this node's roles in
the root-owned /etc/whp/agent.json, and dispatched to one of three actions.
Output is a single JSON object on stdout. Errors are scrubbed of secrets.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from typing import Any

from whp.common import tasks as T
from whp.common.sanitize import scrub

from . import helper_mail, helper_web
from .sysutil import HelperError

AGENT_CONFIG = "/etc/whp/agent.json"
LOCK_FILE = "/run/whp-helper.lock"
MAX_INPUT = 64 * 1024

ACTIONS = {
    "wordpress.instance.ensure": helper_web.ensure_instance,
    "mail.domain.ensure": helper_mail.ensure_domain,
    "mail.mailbox.ensure": helper_mail.ensure_mailbox,
}


def _out(obj: dict[str, Any], code: int) -> int:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    return code


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.geteuid() != 0:
        return _out({"ok": False, "error": "whp-helper must run as root (via sudo)"}, 2)
    if len(argv) != 2 or argv[0] != "run" or argv[1] not in ACTIONS:
        return _out({"ok": False, "error": f"usage: whp-helper run {{{'|'.join(ACTIONS)}}}"}, 2)
    task_type = argv[1]
    os.umask(0o022)
    try:
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise HelperError("input too large")
        req = json.loads(raw)
        if not isinstance(req, dict) or set(req) != {"version", "payload"}:
            raise HelperError("input must be {\"version\": N, \"payload\": {...}}")
        payload = T.validate_payload(task_type, req["version"], req["payload"])
        with open(AGENT_CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if T.role_for(task_type) not in cfg["node"]["roles"]:
            raise HelperError(f"this node does not have the {T.role_for(task_type)} role")
        with open(LOCK_FILE, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # one privileged change at a time
            result = ACTIONS[task_type](payload, cfg)
        return _out({"ok": True, "result": result}, 0)
    except T.ValidationError as exc:
        return _out({"ok": False, "rejected": True, "error": scrub(f"invalid payload: {exc}")}, 3)
    except HelperError as exc:
        return _out({"ok": False, "error": scrub(str(exc))}, 1)
    except Exception as exc:  # noqa: BLE001 - report, never leak a traceback with data
        return _out({"ok": False, "error": scrub(f"internal error: {type(exc).__name__}: {exc}")}, 1)


if __name__ == "__main__":
    sys.exit(main())
