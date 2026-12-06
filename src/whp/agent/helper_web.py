"""wordpress.instance.ensure – runs as root inside whp-helper.

Every step checks what already exists and only adds what is missing, keyed on
the stable instance ID. A run that was interrupted at any point (even after
the resources were created) can therefore simply be run again.

Per instance:
  * system user/group wp<12 hex>     – PHP-FPM process identity and file owner
  * /srv/www/<instance-id>/          – 0750, owner wp…; nginx reads via group
  * MariaDB database + user wp_<12 hex>@localhost with rights on that database only
  * PHP-FPM pool, nginx vhost, certificate, secrets under /etc/whp/secrets/sites/<id>/
  * staging: HTTP basic auth, noindex, mail captured locally and SMTP blocked
"""

from __future__ import annotations

import os
import shutil
from typing import Any

from .sysutil import (ConfigTransaction, HelperError, add_user_to_group, ensure_dir, ensure_system_user,
                      load_json, read_or_create_secret, run, save_json, selfsigned_cert, write_file)

WWW_ROOT = "/srv/www"
SECRETS_ROOT = "/etc/whp/secrets/sites"
REGISTRY = "/var/lib/whp/helper/wordpress.json"
NGINX_SITES = "/etc/nginx/sites-enabled"
HTPASSWD_DIR = "/etc/nginx/whp-htpasswd"
TLS_DIR = "/etc/whp/tls/sites"
ACME_ROOT = "/var/www/whp-acme"
NFT_FILE = "/etc/whp/nft/whp-staging.nft"
POSTFIX_STAGING_USERS = "/etc/postfix/whp/staging_users"
WP_CLI = "/usr/local/bin/wp"
MAILSINK = "/usr/local/sbin/whp-mailsink"


def names(instance_id: str) -> dict[str, str]:
    short = instance_id.replace("-", "")[:12]
    root = f"{WWW_ROOT}/{instance_id}"
    return {
        "short": short,
        "user": f"wp{short}",
        "db": f"wp_{short}",
        "root": root,
        "docroot": f"{root}/htdocs",
        "secrets": f"{SECRETS_ROOT}/{instance_id}",
    }


def _php_version(cfg: dict[str, Any]) -> str:
    return cfg.get("web", {}).get("php_version", "8.5")


def _claim(instance_id: str, p: dict[str, Any]) -> dict[str, Any]:
    """Register the instance and refuse to touch resources owned by another one."""
    reg = load_json(REGISTRY, {})
    for other_id, entry in reg.items():
        if other_id != instance_id and entry["hostname"] == p["hostname"]:
            raise HelperError(f"host name {p['hostname']} belongs to another instance on this node")
    n = names(instance_id)
    for other_id, entry in reg.items():
        if other_id != instance_id and entry["user"] == n["user"]:
            raise HelperError("instance id prefix collides with an existing instance")
    marker = os.path.join(n["root"], ".whp-instance")
    if os.path.isdir(n["root"]):
        try:
            with open(marker, encoding="utf-8") as fh:
                if fh.read().strip() != instance_id:
                    raise HelperError(f"{n['root']} belongs to another instance")
        except FileNotFoundError:
            if os.listdir(n["root"]):
                raise HelperError(f"{n['root']} exists but was not created by the platform") from None
    entry = {"hostname": p["hostname"], "environment": p["environment"], "user": n["user"],
             "customer_id": p["customer_id"], "site_id": p["site_id"]}
    if reg.get(instance_id) != entry:
        reg[instance_id] = entry
        save_json(REGISTRY, reg)
    return reg


def _mysql(sql: str) -> None:
    # Root authenticates over the Unix socket; credentials travel on stdin only.
    run(["mariadb", "--batch", "--protocol=socket"], input=sql)


def _ensure_database(n: dict[str, str]) -> str:
    password = read_or_create_secret(f"{n['secrets']}/db.pass")
    db, user = n["db"], n["db"]
    _mysql(
        f"CREATE DATABASE IF NOT EXISTS `{db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
        f"CREATE USER IF NOT EXISTS '{user}'@'localhost' IDENTIFIED BY '{password}';\n"
        f"ALTER USER '{user}'@'localhost' IDENTIFIED BY '{password}';\n"
        f"GRANT ALL PRIVILEGES ON `{db}`.* TO '{user}'@'localhost';\n"
    )
    return password


def _salts(n: dict[str, str]) -> str:
    keys = ["AUTH_KEY", "SECURE_AUTH_KEY", "LOGGED_IN_KEY", "NONCE_KEY",
            "AUTH_SALT", "SECURE_AUTH_SALT", "LOGGED_IN_SALT", "NONCE_SALT"]
    path = f"{n['secrets']}/salts"
    vals = []
    for k in keys:
        vals.append(f"define('{k}', '{read_or_create_secret(f'{path}/{k}', 64)}');")
    return "\n".join(vals)


def _wp_config(p: dict[str, Any], n: dict[str, str], db_password: str) -> str:
    env = p["environment"]
    return f"""<?php
// Managed by the hosting platform (instance {p['instance_id']}). Changes are overwritten.
define('DB_NAME', '{n['db']}');
define('DB_USER', '{n['db']}');
define('DB_PASSWORD', '{db_password}');
define('DB_HOST', 'localhost');
define('DB_CHARSET', 'utf8mb4');
define('DB_COLLATE', '');
{_salts(n)}
$table_prefix = 'wp_';
define('WP_ENVIRONMENT_TYPE', '{env}');
define('WP_HOME', 'https://{p['hostname']}');
define('WP_SITEURL', 'https://{p['hostname']}');
define('FORCE_SSL_ADMIN', true);
define('DISALLOW_FILE_EDIT', true);
define('FS_METHOD', 'direct');
define('WP_DEBUG', false);
if (isset($_SERVER['HTTP_X_FORWARDED_PROTO']) && $_SERVER['HTTP_X_FORWARDED_PROTO'] === 'https') {{
    $_SERVER['HTTPS'] = 'on';
}}
if (!defined('ABSPATH')) {{
    define('ABSPATH', __DIR__ . '/');
}}
require_once ABSPATH . 'wp-settings.php';
"""


def _fpm_pool(p: dict[str, Any], n: dict[str, str], cfg: dict[str, Any]) -> str:
    root = n["root"]
    lines = [
        f"; Managed by the hosting platform (instance {p['instance_id']}, {p['environment']})",
        f"[whp-{n['short']}]",
        f"user = {n['user']}",
        f"group = {n['user']}",
        f"listen = /run/php/whp-{n['short']}.sock",
        "listen.owner = www-data",
        "listen.group = www-data",
        "listen.mode = 0660",
        "pm = ondemand",
        "pm.max_children = 5",
        "pm.process_idle_timeout = 30s",
        "pm.max_requests = 500",
        f"chdir = {n['docroot']}",
        f"php_admin_value[open_basedir] = {root}/:/usr/share/php/:/dev/urandom",
        f"php_admin_value[upload_tmp_dir] = {root}/tmp",
        f"php_admin_value[session.save_path] = {root}/tmp/sessions",
        f"php_admin_value[sys_temp_dir] = {root}/tmp",
        f"php_admin_value[error_log] = {root}/logs/php-error.log",
        "php_admin_flag[log_errors] = on",
        "php_admin_value[disable_functions] = exec,passthru,shell_exec,system,proc_open,popen,pcntl_exec",
        "php_admin_value[upload_max_filesize] = 64M",
        "php_admin_value[post_max_size] = 64M",
        "php_admin_value[memory_limit] = 256M",
        f"env[TMPDIR] = {root}/tmp",
    ]
    if p["environment"] == "staging":
        if cfg.get("web", {}).get("staging_mail", "capture") == "capture":
            # php_admin_value cannot be overridden by ini_set() or .user.ini.
            lines.append(f"php_admin_value[sendmail_path] = {MAILSINK} {root}/mailsink")
        else:
            lines.append("php_admin_value[sendmail_path] = /bin/false")
    return "\n".join(lines) + "\n"


def _nginx_vhost(p: dict[str, Any], n: dict[str, str], cert: str, key: str) -> str:
    hosts = " ".join([p["hostname"], *p.get("aliases", [])])
    staging = p["environment"] == "staging"
    auth = ""
    robots = ""
    if staging:
        auth = (f'    auth_basic "Staging {p["hostname"]}";\n'
                f"    auth_basic_user_file {HTPASSWD_DIR}/{p['instance_id']};\n"
                '    add_header X-Robots-Tag "noindex, nofollow, noarchive" always;\n')
        robots = ('    location = /robots.txt {\n        auth_basic off;\n'
                  '        add_header X-Robots-Tag "noindex, nofollow, noarchive" always;\n'
                  '        default_type text/plain;\n        return 200 "User-agent: *\\nDisallow: /\\n";\n    }\n')
    return f"""# Managed by the hosting platform (instance {p['instance_id']}, {p['environment']})
server {{
    listen 80;
{_v6('    listen [::]:80;')}
    server_name {hosts};
    server_tokens off;
    location ^~ /.well-known/acme-challenge/ {{
        root {ACME_ROOT};
        default_type text/plain;
    }}
    location / {{
        return 301 https://$host$request_uri;
    }}
}}

server {{
    listen 443 ssl;
{_v6('    listen [::]:443 ssl;')}
    http2 on;
    server_name {hosts};
    server_tokens off;
    ssl_certificate {cert};
    ssl_certificate_key {key};
    root {n['docroot']};
    index index.php;
    client_max_body_size 64m;
    access_log /var/log/nginx/whp-{n['short']}.access.log;
    error_log /var/log/nginx/whp-{n['short']}.error.log;
    add_header Strict-Transport-Security "max-age=31536000" always;
{auth}{robots}
    location ~ /\\.(?!well-known) {{ deny all; }}
    location ~* ^/(wp-config\\.php|readme\\.html|license\\.txt)$ {{ deny all; }}
    location ~* ^/wp-content/uploads/.*\\.php$ {{ deny all; }}
    location / {{
        try_files $uri $uri/ /index.php?$args;
    }}
    location ~ \\.php$ {{
        include snippets/fastcgi-php.conf;
        fastcgi_param HTTPS on;
        fastcgi_pass unix:/run/php/whp-{n['short']}.sock;
    }}
}}
"""


def _v6(line: str) -> str:
    return line if os.path.exists("/proc/net/if_inet6") else ""


def _htpasswd(p: dict[str, Any], n: dict[str, str]) -> None:
    pw = read_or_create_secret(f"{n['secrets']}/staging-access.pass", 24)
    user = "staging"
    write_file(f"{n['secrets']}/staging-access.user", user + "\n", mode=0o600)
    path = f"{HTPASSWD_DIR}/{p['instance_id']}"
    # Reuse the existing hash if it still matches the stored password.
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            line = fh.read().strip()
        if line.startswith(user + ":"):
            stored = line.split(":", 1)[1]
            salt = stored.split("$")[2] if stored.count("$") >= 3 else ""
            cp = run(["openssl", "passwd", "-6", "-salt", salt, "-stdin"], input=pw + "\n")
            if cp.stdout.strip() == stored:
                return
    hashed = run(["openssl", "passwd", "-6", "-stdin"], input=pw + "\n").stdout.strip()
    ensure_dir(HTPASSWD_DIR, 0o750, "root", "www-data")
    write_file(path, f"{user}:{hashed}\n", mode=0o640, owner="root", group="www-data")


def _certificate(p: dict[str, Any], cfg: dict[str, Any], n: dict[str, str],
                 apply_vhost) -> tuple[str, str, str]:
    """Return (cert, key, tls_state). Brings up the vhost with a self-signed
    certificate first so the ACME HTTP challenge can be answered."""
    hosts = [p["hostname"], *p.get("aliases", [])]
    ss_cert, ss_key = f"{TLS_DIR}/{p['hostname']}.crt", f"{TLS_DIR}/{p['hostname']}.key"
    selfsigned_cert(ss_cert, ss_key, hosts)
    le_cert = f"/etc/letsencrypt/live/{p['hostname']}/fullchain.pem"
    le_key = f"/etc/letsencrypt/live/{p['hostname']}/privkey.pem"
    if p["tls_mode"] == "selfsigned":
        return ss_cert, ss_key, "selfsigned"
    if os.path.exists(le_cert):
        return le_cert, le_key, "letsencrypt"
    apply_vhost(ss_cert, ss_key)
    tls_cfg = cfg.get("web", {}).get("tls", {})
    cmd = ["certbot", "certonly", "--webroot", "-w", ACME_ROOT, "--non-interactive", "--agree-tos",
           "--keep-until-expiring", "--cert-name", p["hostname"]]
    email = tls_cfg.get("acme_email")
    cmd += ["-m", email] if email else ["--register-unsafely-without-email"]
    for h in hosts:
        cmd += ["-d", h]
    cp = run(cmd, check=False, timeout=300)
    if cp.returncode == 0 and os.path.exists(le_cert):
        return le_cert, le_key, "letsencrypt"
    if tls_cfg.get("fallback_selfsigned"):
        return ss_cert, ss_key, "selfsigned-fallback (Let's Encrypt failed; check DNS and port 80, then resync)"
    raise HelperError("Let's Encrypt certificate could not be issued for "
                      f"{', '.join(hosts)}; check DNS A/AAAA records and port 80")


def _wordpress_files(n: dict[str, str], cfg: dict[str, Any]) -> None:
    if os.path.exists(f"{n['docroot']}/wp-includes/version.php"):
        return
    tarball = cfg.get("web", {}).get("wordpress_tarball")
    if not tarball or not os.path.exists(tarball):
        raise HelperError("WordPress release archive missing; re-run install-hosting.sh")
    staging = f"{n['root']}/tmp/core-extract"
    if os.path.exists(staging):
        shutil.rmtree(staging)
    ensure_dir(staging, 0o750, n["user"], n["user"])
    run(["tar", "-xzf", tarball, "-C", staging, "--strip-components=1", "--no-same-owner"], user=n["user"])
    # Move into place without overwriting anything an earlier run left.
    for entry in os.listdir(staging):
        dest = os.path.join(n["docroot"], entry)
        if not os.path.exists(dest):
            os.rename(os.path.join(staging, entry), dest)
    shutil.rmtree(staging, ignore_errors=True)


def _wp(n: dict[str, str], *args: str, input: str | None = None, check: bool = True):
    env = {"HOME": f"{n['root']}/tmp", "WP_CLI_CACHE_DIR": f"{n['root']}/tmp/wp-cli-cache",
           "WP_CLI_DISABLE_AUTO_CHECK_UPDATE": "1"}
    return run([WP_CLI, f"--path={n['docroot']}", "--skip-plugins", "--skip-themes", *args], user=n["user"],
               input=input, check=check, env=env, timeout=300)


def _staging_firewall(reg: dict[str, Any]) -> None:
    """Server-side mail block for the process identities of staging instances.

    * nftables rejects their outgoing SMTP connections (25/465/587/2525), and
    * Postfix refuses local submission from them (authorized_submit_users),
      which also covers WP-CLI and cron, where the FPM pool's
      sendmail_path does not apply.
    """
    import pwd

    staging_users = sorted(e["user"] for e in reg.values() if e["environment"] == "staging" and _exists(e["user"]))
    if os.path.isdir(os.path.dirname(POSTFIX_STAGING_USERS)):
        write_file(POSTFIX_STAGING_USERS, "# Managed by the hosting platform: staging identities may not submit mail.\n"
                   + "".join(f"{u} staging\n" for u in staging_users), mode=0o644)
    uids = sorted(pwd.getpwnam(u).pw_uid for u in staging_users)
    elements = f"elements = {{ {', '.join(map(str, uids))} }}" if uids else ""
    rules = (
        "# Managed by the hosting platform: staging WordPress may not send mail.\n"
        "table inet whp_staging\n"
        "delete table inet whp_staging\n"
        "table inet whp_staging {\n"
        f"  set staging_uids {{ type uid; {elements} }}\n"
        "  chain output {\n"
        "    type filter hook output priority 0; policy accept;\n"
        "    meta skuid @staging_uids tcp dport { 25, 465, 587, 2525 } counter reject with tcp reset\n"
        "  }\n"
        "}\n"
    )
    ensure_dir(os.path.dirname(NFT_FILE), 0o755)
    write_file(NFT_FILE, rules, mode=0o644)
    run(["nft", "-f", NFT_FILE])


def _exists(user: str) -> bool:
    import pwd

    try:
        pwd.getpwnam(user)
        return True
    except KeyError:
        return False


def ensure_instance(p: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    if "web" not in cfg["node"]["roles"]:
        raise HelperError("this node does not have the web role")
    n = names(p["instance_id"])
    reg = _claim(p["instance_id"], p)
    php = _php_version(cfg)

    # 1. identity and directories
    ensure_dir(WWW_ROOT, 0o755)
    ensure_system_user(n["user"], n["root"])
    ensure_dir(n["root"], 0o750, n["user"], n["user"])
    write_file(f"{n['root']}/.whp-instance", p["instance_id"] + "\n", mode=0o444, owner="root", group="root")
    for sub, mode in (("htdocs", 0o750), ("logs", 0o750), ("tmp", 0o700), ("tmp/sessions", 0o700),
                      ("mailsink", 0o700)):
        ensure_dir(f"{n['root']}/{sub}", mode, n["user"], n["user"])
    add_user_to_group("www-data", n["user"])  # nginx reads static files through the group
    ensure_dir(n["secrets"], 0o700, "root", "root")
    ensure_dir(TLS_DIR, 0o755)
    ensure_dir(ACME_ROOT, 0o755)

    # 2. database
    db_password = _ensure_database(n)

    # 3. WordPress core files and configuration
    _wordpress_files(n, cfg)
    write_file(f"{n['docroot']}/wp-config.php", _wp_config(p, n, db_password), mode=0o600,
               owner=n["user"], group=n["user"])
    if p["environment"] == "staging":
        _htpasswd(p, n)

    # 4. PHP-FPM pool
    with ConfigTransaction(validate=[[f"php-fpm{php}", "-t"]],
                           reload=[["systemctl", "reload", f"php{php}-fpm"]]) as tx:
        tx.write(f"/etc/php/{php}/fpm/pool.d/whp-{n['short']}.conf", _fpm_pool(p, n, cfg), mode=0o644)

    # 5. nginx vhost and certificate
    vhost_path = f"{NGINX_SITES}/whp-{p['instance_id']}.conf"

    def apply_vhost(cert: str, key: str) -> None:
        with ConfigTransaction(validate=[["nginx", "-t"]], reload=[["systemctl", "reload", "nginx"]]) as tx:
            tx.write(vhost_path, _nginx_vhost(p, n, cert, key), mode=0o644)

    cert, key, tls_state = _certificate(p, cfg, n, apply_vhost)
    apply_vhost(cert, key)

    # 6. install WordPress (admin password generated here, passed on stdin)
    if _wp(n, "core", "is-installed", check=False).returncode != 0:
        admin_pw = read_or_create_secret(f"{n['secrets']}/wp-admin.pass", 24)
        write_file(f"{n['secrets']}/wp-admin.user", "admin\n", mode=0o600)
        _wp(n, "core", "install", f"--url=https://{p['hostname']}", f"--title={p['site_title']}",
            "--admin_user=admin", f"--admin_email={p['admin_email']}", "--skip-email",
            "--prompt=admin_password", input=admin_pw + "\n")
    _wp(n, "option", "update", "blog_public", "0" if p["environment"] == "staging" else "1")

    # 7. staging enforcement on the server
    _staging_firewall(reg)

    return {
        "hostname": p["hostname"],
        "tls": tls_state,
        "state": "installed",
        "credentials_path": n["secrets"],
        "notes": ("staging: basic auth, noindex, outgoing mail captured in "
                  f"{n['root']}/mailsink and SMTP blocked") if p["environment"] == "staging" else "",
    }

