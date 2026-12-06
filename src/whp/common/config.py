"""Load and validate central.yml and hosting.yml.

The validated, defaulted config is what the installers hand to Ansible, so
these rules are the single source of truth for what a config may contain.
Example files under config/ are tested against this module.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from typing import Any
from urllib.parse import urlparse

from .tasks import EMAIL_RE, HOSTNAME_RE

NODE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$")

# Keys whose values look like secrets. Configs must reference files instead.
_SECRET_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|credential|private_key)$")


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _load_yaml(path: str) -> Any:
    import yaml  # python3-yaml is present on Ubuntu Server (cloud-init dependency)

    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


class _V:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def err(self, path: str, msg: str) -> None:
        self.errors.append(f"{path}: {msg}")

    def section(self, data: Any, path: str, allowed: set[str]) -> dict[str, Any]:
        if data is None:
            return {}
        if not isinstance(data, dict):
            self.err(path, "must be a mapping")
            return {}
        for k in data:
            if k not in allowed:
                self.err(f"{path}.{k}", "unknown key")
            elif _SECRET_KEY_RE.search(str(k)) and not str(k).endswith("_file"):
                self.err(f"{path}.{k}", "secrets must not be stored in the config; use a *_file reference")
        return data

    def hostname(self, value: Any, path: str, required: bool = True) -> str | None:
        if value is None:
            if required:
                self.err(path, "is required")
            return None
        if not isinstance(value, str) or not HOSTNAME_RE.match(value):
            self.err(path, f"must be a lower-case FQDN, got {value!r}")
            return None
        return value

    def email(self, value: Any, path: str, required: bool = True) -> str | None:
        if value is None:
            if required:
                self.err(path, "is required")
            return None
        if not isinstance(value, str) or not EMAIL_RE.match(value):
            self.err(path, "must be an e-mail address")
            return None
        return value

    def choice(self, value: Any, path: str, choices: tuple[str, ...], default: str) -> str:
        if value is None:
            return default
        if value not in choices:
            self.err(path, f"must be one of {', '.join(choices)}")
            return default
        return value

    def boolean(self, value: Any, path: str, default: bool) -> bool:
        if value is None:
            return default
        if not isinstance(value, bool):
            self.err(path, "must be true or false")
            return default
        return value

    def integer(self, value: Any, path: str, default: int, lo: int, hi: int) -> int:
        if value is None:
            return default
        if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
            self.err(path, f"must be an integer between {lo} and {hi}")
            return default
        return value

    def abspath(self, value: Any, path: str, required: bool = False) -> str | None:
        if value is None:
            if required:
                self.err(path, "is required")
            return None
        if not isinstance(value, str) or not value.startswith("/") or "\n" in value or ".." in value.split("/"):
            self.err(path, "must be an absolute path")
            return None
        return value


def _tls(v: _V, data: Any, path: str, allow_provided: bool) -> dict[str, Any]:
    modes = ("letsencrypt", "selfsigned", "provided") if allow_provided else ("letsencrypt", "selfsigned")
    s = v.section(data, path, {"mode", "cert_file", "key_file", "fallback_selfsigned", "acme_email"})
    out = {
        "mode": v.choice(s.get("mode"), f"{path}.mode", modes, "letsencrypt"),
        "fallback_selfsigned": v.boolean(s.get("fallback_selfsigned"), f"{path}.fallback_selfsigned", False),
        "acme_email": v.email(s.get("acme_email"), f"{path}.acme_email", required=False),
    }
    if out["mode"] == "provided":
        out["cert_file"] = v.abspath(s.get("cert_file"), f"{path}.cert_file", required=True)
        out["key_file"] = v.abspath(s.get("key_file"), f"{path}.key_file", required=True)
    elif "cert_file" in s or "key_file" in s:
        v.err(path, "cert_file/key_file are only used with mode: provided")
    return out


def validate_central(data: Any) -> dict[str, Any]:
    v = _V()
    top = v.section(data, "", {"central"})
    c = v.section(top.get("central"), "central", {
        "hostname", "admin_email", "tls", "api_port", "database", "enrollment_token_ttl_minutes",
        "task_lease_seconds", "listen_ipv6",
    })
    db = v.section(c.get("database"), "central.database", {"name", "user"})
    out = {
        "hostname": v.hostname(c.get("hostname"), "central.hostname"),
        "admin_email": v.email(c.get("admin_email"), "central.admin_email"),
        "tls": _tls(v, c.get("tls"), "central.tls", allow_provided=True),
        "api_port": v.integer(c.get("api_port"), "central.api_port", 8710, 1024, 65535),
        "database": {
            "name": db.get("name", "whp"),
            "user": db.get("user", "whp"),
        },
        "enrollment_token_ttl_minutes": v.integer(c.get("enrollment_token_ttl_minutes"),
                                                  "central.enrollment_token_ttl_minutes", 30, 1, 1440),
        "task_lease_seconds": v.integer(c.get("task_lease_seconds"), "central.task_lease_seconds", 600, 30, 86400),
        "listen_ipv6": c.get("listen_ipv6", "auto"),
    }
    for k in ("name", "user"):
        if not re.match(r"^[a-z_][a-z0-9_]{1,30}$", str(out["database"][k])):
            v.err(f"central.database.{k}", "must be a simple lower-case identifier")
    if out["listen_ipv6"] not in ("auto", True, False):
        v.err("central.listen_ipv6", "must be auto, true or false")
    if out["tls"]["mode"] == "letsencrypt" and not out["tls"]["acme_email"]:
        out["tls"]["acme_email"] = out["admin_email"]
    if v.errors:
        raise ConfigError(v.errors)
    return {"central": out}


def validate_hosting(data: Any) -> dict[str, Any]:
    v = _V()
    top = v.section(data, "", {"node", "central", "agent", "web", "mail", "outbound"})
    n = v.section(top.get("node"), "node", {"name", "hostname", "roles", "listen_ipv6", "public_ipv4", "public_ipv6"})
    roles = n.get("roles")
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    if not isinstance(roles, list) or not roles or any(r not in ("web", "mail") for r in roles) \
            or len(set(roles)) != len(roles):
        v.err("node.roles", "must be web, mail or web,mail")
        roles = []
    name = n.get("name")
    if not isinstance(name, str) or not NODE_NAME_RE.match(name):
        v.err("node.name", "must match ^[a-z][a-z0-9-]{0,30}[a-z0-9]$")
    for k in ("public_ipv4", "public_ipv6"):
        if n.get(k) is not None:
            try:
                ip = ipaddress.ip_address(str(n[k]))
                if (k == "public_ipv4") != (ip.version == 4):
                    raise ValueError
            except ValueError:
                v.err(f"node.{k}", "must be an IP address of the right family")
    node = {
        "name": name,
        "hostname": v.hostname(n.get("hostname"), "node.hostname"),
        "roles": sorted(roles),
        "listen_ipv6": n.get("listen_ipv6", "auto"),
        "public_ipv4": n.get("public_ipv4"),
        "public_ipv6": n.get("public_ipv6"),
    }
    if node["listen_ipv6"] not in ("auto", True, False):
        v.err("node.listen_ipv6", "must be auto, true or false")

    c = v.section(top.get("central"), "central", {"url", "ca_file", "enrollment_token_file"})
    url = c.get("url")
    parsed = urlparse(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/") \
            or parsed.query or parsed.username:
        v.err("central.url", "must be an https:// URL without path, e.g. https://central.example.net")
    central = {
        "url": url.rstrip("/") if isinstance(url, str) else None,
        "ca_file": v.abspath(c.get("ca_file"), "central.ca_file"),
        "enrollment_token_file": v.abspath(c.get("enrollment_token_file"), "central.enrollment_token_file"),
    }

    a = v.section(top.get("agent"), "agent", {"poll_interval_seconds", "ops_page_port", "ops_page_listen"})
    agent = {
        "poll_interval_seconds": v.integer(a.get("poll_interval_seconds"), "agent.poll_interval_seconds", 15, 2, 3600),
        "ops_page_port": v.integer(a.get("ops_page_port"), "agent.ops_page_port", 8790, 1024, 65535),
        "ops_page_listen": a.get("ops_page_listen", "127.0.0.1"),
    }
    try:
        ipaddress.ip_address(str(agent["ops_page_listen"]))
    except ValueError:
        v.err("agent.ops_page_listen", "must be an IP address (default 127.0.0.1)")

    out: dict[str, Any] = {"node": node, "central": central, "agent": agent}

    w = v.section(top.get("web"), "web", {"tls", "staging_mail", "wordpress_version", "wordpress_sha256"})
    if "web" in roles:
        out["web"] = {
            "tls": _tls(v, w.get("tls"), "web.tls", allow_provided=False),
            "staging_mail": v.choice(w.get("staging_mail"), "web.staging_mail", ("capture", "disabled"), "capture"),
            "wordpress_version": w.get("wordpress_version"),
            "wordpress_sha256": w.get("wordpress_sha256"),
        }
        if (out["web"]["wordpress_version"] is None) != (out["web"]["wordpress_sha256"] is None):
            v.err("web", "wordpress_version and wordpress_sha256 must be set together")
    elif top.get("web"):
        v.err("web", "section given but node.roles does not include web")

    m = v.section(top.get("mail"), "mail", {
        "hostname", "webmail_hostname", "tls", "submission_465", "inbound_mx",
        "message_size_limit_mb",
    })
    if "mail" in roles:
        out["mail"] = {
            "hostname": v.hostname(m.get("hostname"), "mail.hostname"),
            "webmail_hostname": v.hostname(m.get("webmail_hostname"), "mail.webmail_hostname"),
            "tls": _tls(v, m.get("tls"), "mail.tls", allow_provided=False),
            "submission_465": v.boolean(m.get("submission_465"), "mail.submission_465", True),
            "inbound_mx": v.boolean(m.get("inbound_mx"), "mail.inbound_mx", True),
            "message_size_limit_mb": v.integer(m.get("message_size_limit_mb"), "mail.message_size_limit_mb",
                                               50, 1, 1024),
        }
    elif top.get("mail"):
        v.err("mail", "section given but node.roles does not include mail")

    # Outgoing SMTP is used by the mail role and by WordPress on web nodes.
    o = v.section(top.get("outbound"), "outbound", {"mode", "relay_host", "relay_port", "relay_credentials_file",
                                                            "probe_host"})
    mode = v.choice(o.get("mode"), "outbound.mode", ("direct", "relay"), "direct")
    # Preflight tests TCP 25 against this MX host when mode is direct.
    outbound = {"mode": mode,
                "probe_host": v.hostname(o.get("probe_host") or "gmail-smtp-in.l.google.com", "outbound.probe_host")}
    if mode == "relay":
        outbound["relay_host"] = v.hostname(o.get("relay_host"), "outbound.relay_host")
        outbound["relay_port"] = v.integer(o.get("relay_port"), "outbound.relay_port", 587, 1, 65535)
        outbound["relay_credentials_file"] = v.abspath(o.get("relay_credentials_file"),
                                                       "outbound.relay_credentials_file", required=True)
    elif any(k in o for k in ("relay_host", "relay_port", "relay_credentials_file")):
        v.err("outbound", "relay_* settings require mode: relay")
    out["outbound"] = outbound

    if v.errors:
        raise ConfigError(v.errors)
    return out


def load(kind: str, path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        raise ConfigError([f"{path}: file not found"])
    try:
        data = _load_yaml(path)
    except Exception as exc:  # noqa: BLE001 - report any YAML error
        raise ConfigError([f"{path}: invalid YAML: {exc}"]) from None
    if kind == "central":
        return validate_central(data)
    if kind == "hosting":
        return validate_hosting(data)
    raise ConfigError([f"unknown config kind {kind}"])


def main(argv: list[str] | None = None) -> int:
    """python3 -m whp.common.config central|hosting FILE [--json OUT]"""
    import json

    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) not in (2, 4) or argv[0] not in ("central", "hosting") or (len(argv) == 4 and argv[2] != "--json"):
        print("usage: python3 -m whp.common.config central|hosting FILE [--json OUT]", file=sys.stderr)
        return 2
    try:
        cfg = load(argv[0], argv[1])
    except ConfigError as exc:
        for e in exc.errors:
            print(f"config error: {e}", file=sys.stderr)
        return 1
    if len(argv) == 4:
        fd = os.open(argv[3], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(cfg, fh, indent=2)
    print(f"{argv[1]}: valid {argv[0]} config")
    return 0


if __name__ == "__main__":
    sys.exit(main())
