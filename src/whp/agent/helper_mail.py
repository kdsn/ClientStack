"""mail.domain.ensure and mail.mailbox.ensure – run as root inside whp-helper.

Postfix accepts mail for virtual domains listed in /etc/postfix/whp/vdomains
and delivers to Dovecot over LMTP. Dovecot authenticates mailboxes from
/etc/dovecot/whp/passwd (bcrypt hashes produced by the central CLI). Each
domain gets its own DKIM key, generated on this node; only the public DNS
record is reported back.
"""

from __future__ import annotations

import os
import re
from typing import Any

from .sysutil import ConfigTransaction, HelperError, ensure_dir, load_json, run, save_json

POSTFIX_DIR = "/etc/postfix/whp"
VDOMAINS = f"{POSTFIX_DIR}/vdomains"
VMAILBOX = f"{POSTFIX_DIR}/vmailbox"
DOVECOT_PASSWD = "/etc/dovecot/whp/passwd"
VMAIL_ROOT = "/var/vmail"
DKIM_DIR = "/etc/opendkim/keys"
DKIM_KEYTABLE = "/etc/opendkim/whp/KeyTable"
DKIM_SIGNINGTABLE = "/etc/opendkim/whp/SigningTable"
DKIM_SELECTOR = "whp"
REGISTRY = "/var/lib/whp/helper/mail.json"

POSTFIX_VALIDATE = [["postfix", "check"]]
POSTFIX_RELOAD = [["postmap", f"hash:{VDOMAINS}"], ["postmap", f"hash:{VMAILBOX}"], ["postfix", "reload"]]


def _read_map(path: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    k, _, v = line.partition(" ")
                    entries[k] = v.strip()
    except FileNotFoundError:
        pass
    return entries


def _render_map(entries: dict[str, str], header: str) -> str:
    return f"# {header}\n# Managed by the hosting platform. Changes are overwritten.\n" + "".join(
        f"{k} {v}\n" for k, v in sorted(entries.items()))


def _registry() -> dict[str, Any]:
    return load_json(REGISTRY, {"domains": {}, "mailboxes": {}})


def _dkim(domain: str) -> str:
    keydir = f"{DKIM_DIR}/{domain}"
    private = f"{keydir}/{DKIM_SELECTOR}.private"
    if not os.path.exists(private):
        ensure_dir(keydir, 0o750, "opendkim", "opendkim")
        run(["opendkim-genkey", "-b", "2048", "-h", "sha256", "-d", domain, "-s", DKIM_SELECTOR, "-D", keydir])
        os.chown(private, *_ids("opendkim"))
        os.chmod(private, 0o600)
    with open(f"{keydir}/{DKIM_SELECTOR}.txt", encoding="utf-8") as fh:
        txt = fh.read()
    # opendkim-genkey writes a zone-file fragment; join its quoted strings.
    return "".join(re.findall(r'"([^"]*)"', txt))


def _ids(user: str) -> tuple[int, int]:
    import pwd

    pw = pwd.getpwnam(user)
    return pw.pw_uid, pw.pw_gid


def _dkim_tables(domains: list[str]) -> tuple[str, str]:
    keys = "".join(f"{DKIM_SELECTOR}._domainkey.{d} {d}:{DKIM_SELECTOR}:{DKIM_DIR}/{d}/{DKIM_SELECTOR}.private\n"
                   for d in sorted(domains))
    signing = "".join(f"*@{d} {DKIM_SELECTOR}._domainkey.{d}\n" for d in sorted(domains))
    head = "# Managed by the hosting platform. Changes are overwritten.\n"
    return head + keys, head + signing


def dns_records(domain: str, cfg: dict[str, Any], dkim_value: str) -> list[dict[str, str]]:
    mail_host = cfg["mail"]["hostname"]
    return [
        {"name": domain, "type": "MX", "value": f"10 {mail_host}."},
        {"name": domain, "type": "TXT", "value": f"v=spf1 mx a:{mail_host} -all"},
        {"name": f"{DKIM_SELECTOR}._domainkey.{domain}", "type": "TXT", "value": dkim_value},
        {"name": f"_dmarc.{domain}", "type": "TXT", "value": f"v=DMARC1; p=quarantine; rua=mailto:postmaster@{domain}"},
        {"name": f"autoconfig.{domain}", "type": "CNAME", "value": f"{cfg['mail']['webmail_hostname']}.",
         "optional": "yes"},
    ]


def ensure_domain(p: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    if "mail" not in cfg["node"]["roles"]:
        raise HelperError("this node does not have the mail role")
    domain, mid = p["domain"], p["maildomain_id"]
    reg = _registry()
    for other_id, d in reg["domains"].items():
        if d == domain and other_id != mid:
            raise HelperError(f"mail domain {domain} belongs to another resource on this node")
    reg["domains"][mid] = domain
    save_json(REGISTRY, reg)

    ensure_dir(f"{VMAIL_ROOT}/{domain}", 0o700, "vmail", "vmail")
    dkim_value = _dkim(domain)

    domains = sorted(set(reg["domains"].values()))
    vdomains = {d: "OK" for d in domains}
    keytable, signing = _dkim_tables(domains)
    with ConfigTransaction(validate=[["opendkim", "-n"]], reload=[["systemctl", "reload-or-restart", "opendkim"]]) as tx:
        tx.write(DKIM_KEYTABLE, keytable, mode=0o644)
        tx.write(DKIM_SIGNINGTABLE, signing, mode=0o644)
    with ConfigTransaction(validate=POSTFIX_VALIDATE, reload=POSTFIX_RELOAD) as tx:
        tx.write(VDOMAINS, _render_map(vdomains, "virtual mailbox domains"), mode=0o644)
    return {
        "state": "active",
        "dns_records": dns_records(domain, cfg, dkim_value),
        "webmail": f"https://{cfg['mail']['webmail_hostname']}/",
    }


def ensure_mailbox(p: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    if "mail" not in cfg["node"]["roles"]:
        raise HelperError("this node does not have the mail role")
    reg = _registry()
    if reg["domains"].get(p["maildomain_id"]) != p["domain"]:
        raise HelperError(f"mail domain {p['domain']} is not provisioned on this node yet")
    address = f"{p['local_part']}@{p['domain']}"
    for other_id, a in reg["mailboxes"].items():
        if a == address and other_id != p["mailbox_id"]:
            raise HelperError(f"mailbox {address} belongs to another resource on this node")
    reg["mailboxes"][p["mailbox_id"]] = address
    save_json(REGISTRY, reg)

    # Dovecot passwd-file: user:password:uid:gid:gecos:home:shell:extra
    users = {}
    try:
        with open(DOVECOT_PASSWD, encoding="utf-8") as fh:
            for line in fh:
                if line.strip() and not line.startswith("#"):
                    users[line.split(":", 1)[0]] = line.rstrip("\n")
    except FileNotFoundError:
        pass
    known = set(reg["mailboxes"].values())
    users = {u: line for u, line in users.items() if u in known}
    users[address] = f"{address}:{p['password_hash']}::::::"
    passwd = "# Managed by the hosting platform. Changes are overwritten.\n" + "".join(
        users[u] + "\n" for u in sorted(users))

    vmailbox = {a: f"{a.split('@')[1]}/{a.split('@')[0]}/" for a in sorted(known)}
    ensure_dir(f"{VMAIL_ROOT}/{p['domain']}", 0o700, "vmail", "vmail")
    with ConfigTransaction(validate=[["doveconf", "-n"]]) as tx:
        tx.write(DOVECOT_PASSWD, passwd, mode=0o640, owner="root", group="dovecot")
    with ConfigTransaction(validate=POSTFIX_VALIDATE, reload=POSTFIX_RELOAD) as tx:
        tx.write(VMAILBOX, _render_map(vmailbox, "virtual mailboxes"), mode=0o644)
    return {"state": "active", "webmail": f"https://{cfg['mail']['webmail_hostname']}/",
            "hostname": cfg["mail"]["hostname"]}
