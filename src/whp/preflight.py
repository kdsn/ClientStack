"""Read-only preflight checks for both installers (`--check`).

    python3 -m whp.preflight central|hosting --config FILE [--json]

Nothing on the system is changed. Each check reports one of
  OK      verified
  FAIL    blocks installation (conflict, missing parameter, unsupported OS ...)
  ACTION  needs action outside this server (DNS, PTR, provider port 25 ...)
  INFO    cannot be verified from the server itself; how to test is shown
Exit code: 0 = no FAIL, 1 = at least one FAIL, 2 = usage/config error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import smtplib
import ssl
import subprocess
import sys
import urllib.request
from dataclasses import asdict, dataclass

from whp.common import config as C

SUPPORTED = ("ubuntu", "26.04")
MARKER_DIR = "/etc/whp"
MANAGED = "Managed by the hosting platform"

CONFLICTING_PACKAGES = {
    "common": ["apache2", "lighttpd", "caddy"],
    "mail": ["exim4-daemon-light", "exim4-daemon-heavy", "sendmail-bin", "courier-mta", "opensmtpd"],
    "web": ["mysql-server", "mysql-server-8.0", "mysql-server-8.4", "percona-server-server"],
}

# port -> process names that may own it once this installer manages the node
PORTS = {
    "central": {80: ["nginx"], 443: ["nginx"]},
    "web": {80: ["nginx"], 443: ["nginx"]},
    "mail": {25: ["master", "smtpd"], 587: ["master", "smtpd"], 465: ["master", "smtpd"], 143: ["dovecot", "imap-login"],
             993: ["dovecot", "imap-login"], 110: ["dovecot", "pop3-login"], 995: ["dovecot", "pop3-login"],
             80: ["nginx"], 443: ["nginx"]},
}


@dataclass
class Check:
    status: str
    name: str
    detail: str


class Report:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def add(self, status: str, name: str, detail: str = "") -> None:
        self.checks.append(Check(status, name, detail))

    @property
    def failed(self) -> bool:
        return any(c.status == "FAIL" for c in self.checks)

    def print(self) -> None:
        for c in self.checks:
            line = f"[{c.status:<6}] {c.name}"
            if c.detail:
                line += f": {c.detail}"
            print(line)
        counts = {s: sum(1 for c in self.checks if c.status == s) for s in ("OK", "FAIL", "ACTION", "INFO")}
        print(f"\npreflight: {counts['OK']} ok, {counts['FAIL']} blocking, {counts['ACTION']} need action "
              f"outside this server, {counts['INFO']} to verify externally")


def _cmd(argv: list[str], timeout: int = 15) -> subprocess.CompletedProcess | None:
    if not shutil.which(argv[0]):
        return None
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def installed(pkg: str) -> bool:
    cp = _cmd(["dpkg-query", "-W", "-f=${db:Status-Abbrev}", pkg])
    return bool(cp and cp.returncode == 0 and cp.stdout.startswith("ii"))


def conffile_modified(path: str, pkg: str) -> bool | None:
    """True if a dpkg conffile differs from the packaged version, None if unknown."""
    import hashlib

    cp = _cmd(["dpkg-query", "-W", "-f=${Conffiles}\n", pkg])
    if not cp or cp.returncode != 0:
        return None
    for line in cp.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == path:
            try:
                with open(path, "rb") as fh:
                    return hashlib.md5(fh.read(), usedforsecurity=False).hexdigest() != parts[1]
            except FileNotFoundError:
                return False
    return None


def managed(path: str) -> bool:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return MANAGED in fh.read(4096)
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return False


def listeners() -> dict[int, set[str]]:
    cp = _cmd(["ss", "-Hltnp"])
    out: dict[int, set[str]] = {}
    if not cp:
        return out
    for line in cp.stdout.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        m = re.search(r":(\d+)$", cols[3])
        if not m:
            continue
        procs = set(re.findall(r'\("([^"]+)"', line))
        out.setdefault(int(m.group(1)), set()).update(procs or {"?"})
    return out


def resolve(host: str) -> list[str]:
    try:
        return sorted({ai[4][0] for ai in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except socket.gaierror:
        return []


def tcp_open(host: str, port: int, timeout: float = 8) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            banner = s.recv(200).decode(errors="replace").strip() if port in (25, 587) else ""
            return True, banner[:80]
    except OSError as exc:
        return False, str(exc)


# --------------------------------------------------------------------------- checks

def check_os(r: Report) -> None:
    info = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                k, _, v = line.strip().partition("=")
                info[k] = v.strip('"')
    except FileNotFoundError:
        pass
    if (info.get("ID"), info.get("VERSION_ID")) == SUPPORTED:
        r.add("OK", "operating system", info.get("PRETTY_NAME", ""))
    else:
        r.add("FAIL", "operating system", f"{info.get('PRETTY_NAME', 'unknown')} – only Ubuntu Server 26.04 LTS "
                                          "is supported")
    if os.geteuid() == 0:
        r.add("OK", "privileges", "running as root")
    else:
        r.add("FAIL", "privileges", "run the installer as root (sudo)")
    if os.path.isdir("/run/systemd/system"):
        r.add("OK", "init system", "systemd")
    else:
        r.add("FAIL", "init system", "systemd is required")
    st = os.statvfs("/")
    free_gb = st.f_bavail * st.f_frsize / 1e9
    r.add("OK" if free_gb >= 5 else "FAIL", "disk space", f"{free_gb:.1f} GB free on / (need 5 GB)")


def check_packages(r: Report, groups: list[str]) -> None:
    bad = [p for g in ["common", *groups] for p in CONFLICTING_PACKAGES.get(g, []) if installed(p)]
    if bad:
        r.add("FAIL", "conflicting software", f"installed: {', '.join(bad)} – remove it or use another server")
    else:
        r.add("OK", "conflicting software", "none found")


def check_ports(r: Report, kind: str, groups: list[str], reinstall: bool) -> None:
    wanted: dict[int, list[str]] = {}
    for g in groups:
        for port, procs in PORTS[g].items():
            wanted.setdefault(port, []).extend(procs)
    live = listeners()
    for port in sorted(wanted):
        owners = live.get(port)
        if not owners:
            r.add("OK", f"port {port}/tcp", "free")
        elif reinstall and owners <= set(wanted[port]):
            r.add("OK", f"port {port}/tcp", f"used by managed service {', '.join(sorted(owners))}")
        else:
            r.add("FAIL", f"port {port}/tcp", f"already in use by {', '.join(sorted(owners))}, which this "
                                              f"installer does not manage")


def check_nginx(r: Report) -> None:
    d = "/etc/nginx/sites-enabled"
    if not os.path.isdir(d):
        return
    foreign = [f for f in sorted(os.listdir(d)) if f != "default" and not f.startswith("whp-")
               and not managed(os.path.join(d, f))]
    if foreign:
        r.add("FAIL", "nginx sites", f"{d} contains sites not created by the installer: {', '.join(foreign)}")
    else:
        r.add("OK", "nginx sites", "no unmanaged sites")
    if conffile_modified("/etc/nginx/nginx.conf", "nginx"):
        r.add("FAIL", "nginx.conf", "/etc/nginx/nginx.conf was modified locally; the installer only adds "
                                    "files under conf.d and sites-enabled – restore the packaged file "
                                    "(apt-get install --reinstall -o Dpkg::Options::=--force-confask nginx)")


def check_mail_conflicts(r: Report) -> None:
    main_cf = "/etc/postfix/main.cf"
    if os.path.exists(main_cf) and not managed(main_cf):
        r.add("FAIL", "postfix configuration", f"{main_cf} exists and is not managed by the installer; "
                                               "move it away if this server may be dedicated to hosting")
    else:
        r.add("OK", "postfix configuration", "absent or managed")
    dc = "/etc/dovecot/dovecot.conf"
    if os.path.exists(dc) and not managed(dc) and conffile_modified(dc, "dovecot-core"):
        r.add("FAIL", "dovecot configuration", f"{dc} was changed locally and is not managed by the installer")
    else:
        r.add("OK", "dovecot configuration", "packaged default, absent or managed")
    if os.path.isdir("/etc/dovecot/conf.d") and not managed("/etc/dovecot/dovecot.conf"):
        r.add("INFO", "dovecot conf.d", "the installer replaces dovecot.conf and does not include conf.d")


def check_central_db(r: Report, cfg: dict) -> None:
    marker = os.path.join(MARKER_DIR, "installed-central")
    if not installed("postgresql") or os.path.exists(marker):
        r.add("OK", "database", "PostgreSQL absent or managed by this installer")
        return
    cp = _cmd(["runuser", "-u", "postgres", "--", "psql", "-Atc", "SELECT datname FROM pg_database"])
    dbs = set(cp.stdout.split()) if cp and cp.returncode == 0 else set()
    name = cfg["central"]["database"]["name"]
    if name in dbs:
        r.add("FAIL", "database", f"PostgreSQL database {name!r} exists but was not created by this installer")
    else:
        r.add("OK", "database", f"database {name!r} does not exist yet")


def check_dns(r: Report, host: str, what: str, public_ips: list[str], needed_for: str) -> None:
    addrs = resolve(host)
    if not addrs:
        r.add("ACTION", f"DNS {what}", f"{host} does not resolve – create A/AAAA records at the DNS provider "
                                       f"({needed_for})")
    elif public_ips and not set(public_ips) & set(addrs):
        r.add("ACTION", f"DNS {what}", f"{host} resolves to {', '.join(addrs)}, not to this server "
                                       f"({', '.join(public_ips)})")
    else:
        r.add("OK", f"DNS {what}", f"{host} → {', '.join(addrs)}")


def check_ptr(r: Report, ip: str | None, mail_host: str) -> None:
    if not ip:
        r.add("INFO", "PTR record", "set node.public_ipv4 to let preflight check reverse DNS")
        return
    try:
        name = socket.gethostbyaddr(ip)[0].rstrip(".").lower()
    except OSError:
        name = ""
    if name == mail_host:
        r.add("OK", "PTR record", f"{ip} → {name}")
    else:
        r.add("ACTION", "PTR record", f"{ip} → {name or 'none'}; ask the VPS provider to set reverse DNS to "
                                      f"{mail_host} (needed for direct delivery)")


def check_outbound(r: Report, cfg: dict) -> None:
    ob = cfg["outbound"]
    if ob["mode"] == "direct":
        probe = ob["probe_host"]
        ok, detail = tcp_open(probe, 25)
        if ok:
            r.add("OK", "outbound TCP 25", f"reached {probe}:25 ({detail})")
        else:
            r.add("FAIL", "outbound TCP 25",
                  f"cannot reach {probe}:25 ({detail}). The VPS provider probably blocks outgoing port 25: with "
                  "direct delivery all outgoing mail (mailboxes and WordPress) would stay queued and bounce after "
                  "5 days. Ask the provider to unblock port 25, or set outbound.mode: relay with an authenticated "
                  "SMTP relay on the provider's submission port. Incoming mail on TCP 25 is not affected.")
        return
    host, port, cred = ob["relay_host"], ob["relay_port"], ob["relay_credentials_file"]
    try:
        st = os.stat(cred)
        with open(cred, encoding="utf-8") as fh:
            user, sep, pw = fh.readline().rstrip("\n").partition(":")
        if not sep or not user or not pw:
            r.add("FAIL", "relay credentials", f"{cred} must contain one line username:password")
            return
        if st.st_mode & 0o077:
            r.add("FAIL", "relay credentials", f"{cred} must have mode 0600 (chmod 600 {cred})")
            return
        r.add("OK", "relay credentials", f"{cred} present, mode 0600")
    except FileNotFoundError:
        r.add("FAIL", "relay credentials", f"{cred} not found")
        return
    except PermissionError:
        r.add("FAIL", "relay credentials", f"{cred} not readable (run as root)")
        return
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context())
        else:
            s = smtplib.SMTP(host, port, timeout=15)
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
        s.ehlo()
        s.login(user, pw)
        s.quit()
        r.add("OK", "SMTP relay", f"TLS and authentication to {host}:{port} succeeded")
    except smtplib.SMTPAuthenticationError:
        r.add("FAIL", "SMTP relay", f"{host}:{port} rejected the credentials in {cred}")
    except (OSError, smtplib.SMTPException) as exc:
        r.add("FAIL", "SMTP relay", f"cannot use {host}:{port}: {type(exc).__name__}: {str(exc)[:120]}")


def check_central_reachable(r: Report, cfg: dict) -> None:
    url = cfg["central"]["url"] + "/healthz"
    ca = cfg["central"].get("ca_file")
    if ca and not os.path.exists(ca):
        r.add("FAIL", "central CA file", f"{ca} not found")
        return
    ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    try:
        with urllib.request.urlopen(url, timeout=10, context=ctx) as resp:
            body = json.loads(resp.read())
        r.add("OK", "central API", f"{url} healthy (version {body.get('version')})")
    except Exception as exc:  # noqa: BLE001
        r.add("ACTION", "central API", f"{url} not reachable over verified HTTPS ({str(exc)[:150]}); the agent "
                                       "will keep retrying, but enrollment needs it")


def check_enrollment(r: Report, cfg: dict) -> None:
    if os.path.exists("/var/lib/whp-agent/credential"):
        r.add("OK", "enrollment", "agent already enrolled; existing identity is kept")
        return
    tok = cfg["central"].get("enrollment_token_file")
    if os.path.exists("/var/lib/whp-agent/enroll.token"):
        r.add("OK", "enrollment", "token already handed to the agent")
    elif not tok:
        r.add("FAIL", "enrollment", "central.enrollment_token_file is required for the first installation")
    elif not os.path.exists(tok):
        r.add("FAIL", "enrollment", f"{tok} not found – create it on the central with: whpctl server token "
                                    f"--name {cfg['node']['name']} --roles {','.join(cfg['node']['roles'])} "
                                    f"--out FILE")
    elif os.stat(tok).st_mode & 0o077:
        r.add("FAIL", "enrollment", f"{tok} must have mode 0600")
    else:
        r.add("OK", "enrollment", f"one-time token present in {tok}")


def run_central(cfg: dict) -> Report:
    r = Report()
    check_os(r)
    check_packages(r, [])
    check_ports(r, "central", ["central"], os.path.exists(os.path.join(MARKER_DIR, "installed-central")))
    check_nginx(r)
    check_central_db(r, cfg)
    c = cfg["central"]
    if c["tls"]["mode"] == "letsencrypt":
        check_dns(r, c["hostname"], "central", [], "needed for Let's Encrypt and for the agents")
    else:
        r.add("INFO", "TLS", f"mode {c['tls']['mode']}: copy the certificate to the nodes' central.ca_file")
    return r


def run_hosting(cfg: dict) -> Report:
    r = Report()
    roles = cfg["node"]["roles"]
    check_os(r)
    check_packages(r, roles)
    check_ports(r, "hosting", roles, os.path.exists(os.path.join(MARKER_DIR, "installed-hosting")))
    check_nginx(r)
    if "mail" in roles:
        check_mail_conflicts(r)
    check_central_reachable(r, cfg)
    check_enrollment(r, cfg)
    ips = [ip for ip in (cfg["node"].get("public_ipv4"), cfg["node"].get("public_ipv6")) if ip]
    check_outbound(r, cfg)
    if "mail" in roles:
        m = cfg["mail"]
        check_dns(r, m["hostname"], "mail host", ips, "MX target and TLS certificate")
        check_dns(r, m["webmail_hostname"], "webmail", ips, "Roundcube")
        check_ptr(r, cfg["node"].get("public_ipv4"), m["hostname"])
        if m["inbound_mx"]:
            r.add("INFO", "inbound TCP 25",
                  f"cannot be verified from this server; from an outside host run: nc -vz {m['hostname']} 25 "
                  "(some providers block incoming 25 as well)")
        r.add("INFO", "per-domain DNS", "MX, SPF, DKIM and DMARC records for each mail domain are shown on the "
                                        "ops page and in `whpctl task show` after the domain is provisioned")
    return r


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="whp-preflight")
    ap.add_argument("kind", choices=["central", "hosting"])
    ap.add_argument("--config", required=True)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = C.load(args.kind, args.config)
    except C.ConfigError as exc:
        for e in exc.errors:
            print(f"[FAIL  ] config: {e}")
        return 2
    report = run_central(cfg) if args.kind == "central" else run_hosting(cfg)
    if args.json:
        print(json.dumps([asdict(c) for c in report.checks], indent=2))
    else:
        report.print()
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
