"""System helpers for the privileged helper: commands, files and config activation."""

from __future__ import annotations

import grp
import json
import os
import pwd
import secrets
import shutil
import string
import subprocess
import tempfile
from typing import Iterable, Sequence

from whp.common.sanitize import scrub

LKG_DIR = "/var/lib/whp/helper/last-known-good"


class HelperError(Exception):
    """A failure whose message is safe to report to the central."""


def run(cmd: Sequence[str], *, input: str | None = None, check: bool = True, timeout: int = 600,
        env: dict[str, str] | None = None, user: str | None = None, cwd: str | None = None
        ) -> subprocess.CompletedProcess:
    """Run a command without a shell. Secrets go through stdin, never argv."""
    argv = list(cmd)
    if user:
        argv = ["runuser", "-u", user, "--", *argv]
    base_env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
    if env:
        base_env.update(env)
    try:
        cp = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout, env=base_env,
                            cwd=cwd)
    except subprocess.TimeoutExpired:
        raise HelperError(f"{argv[0]} timed out after {timeout}s") from None
    except FileNotFoundError:
        raise HelperError(f"command not found: {argv[0]}") from None
    if check and cp.returncode != 0:
        tail = (cp.stderr or cp.stdout or "").strip().splitlines()[-5:]
        raise HelperError(f"{' '.join(argv[:3])} failed ({cp.returncode}): {scrub(' | '.join(tail), 600)}")
    return cp


def random_password(n: int = 32) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def read_or_create_secret(path: str, n: int = 32) -> str:
    """Return the secret stored at path, creating it (0600 root) on first use.

    Re-running a task therefore reuses existing credentials.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    value = random_password(n)
    write_file(path, value + "\n", mode=0o600)
    return value


def ids(user: str | int | None, group: str | int | None) -> tuple[int, int]:
    uid = -1 if user is None else (user if isinstance(user, int) else pwd.getpwnam(user).pw_uid)
    gid = -1 if group is None else (group if isinstance(group, int) else grp.getgrnam(group).gr_gid)
    return uid, gid


def write_file(path: str, content: str | bytes, *, mode: int = 0o644, owner: str | None = None,
               group: str | None = None) -> bool:
    """Atomically write path with the given mode/owner. Returns True if content changed."""
    data = content.encode() if isinstance(content, str) else content
    try:
        with open(path, "rb") as fh:
            same = fh.read() == data
    except FileNotFoundError:
        same = False
    uid, gid = ids(owner, group)
    if same:
        os.chmod(path, mode)
        os.chown(path, uid, gid)
        return False
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".whp-tmp-")
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, uid, gid)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return True


def ensure_dir(path: str, mode: int, owner: str | None = None, group: str | None = None) -> None:
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)
    uid, gid = ids(owner, group)
    os.chown(path, uid, gid)


def user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def ensure_system_user(name: str, home: str, groups: Iterable[str] = ()) -> int:
    if not user_exists(name):
        run(["useradd", "--system", "--user-group", "--home-dir", home, "--no-create-home",
             "--shell", "/usr/sbin/nologin", name])
    for g in groups:
        run(["usermod", "-a", "-G", g, name])
    return pwd.getpwnam(name).pw_uid


def add_user_to_group(user: str, group: str) -> None:
    if user not in grp.getgrnam(group).gr_mem:
        run(["usermod", "-a", "-G", group, user])


def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def save_json(path: str, data, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    write_file(path, json.dumps(data, indent=2, sort_keys=True) + "\n", mode=mode)


class ConfigTransaction:
    """Write several config files, validate, then activate; restore on failure.

    with ConfigTransaction(validate=[["nginx", "-t"]], reload=[["systemctl", "reload", "nginx"]]) as tx:
        tx.write("/etc/nginx/sites-enabled/x.conf", text)

    If validation or reload fails, every file is put back as it was (or
    removed if it was new), the previous configuration is reloaded, and the
    error is raised. After a successful activation a last-known-good copy of
    each file is kept under /var/lib/whp/helper/last-known-good.
    """

    def __init__(self, validate: list[list[str]] | None = None, reload: list[list[str]] | None = None):
        self.validate = validate or []
        self.reload = reload or []
        self._backups: dict[str, bytes | None] = {}
        self._meta: dict[str, tuple[int, int, int]] = {}
        self.changed = False

    def _remember(self, path: str) -> None:
        if path in self._backups:
            return
        try:
            with open(path, "rb") as fh:
                self._backups[path] = fh.read()
            st = os.stat(path)
            self._meta[path] = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        except FileNotFoundError:
            self._backups[path] = None

    def write(self, path: str, content: str | bytes, **kw) -> bool:
        self._remember(path)
        changed = write_file(path, content, **kw)
        self.changed = self.changed or changed
        return changed

    def symlink(self, target: str, path: str) -> None:
        self._remember(path)
        if os.path.islink(path) and os.readlink(path) == target:
            return
        tmp = path + ".whp-new"
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, path)
        self.changed = True

    def remove(self, path: str) -> None:
        if os.path.lexists(path):
            self._remember(path)
            os.unlink(path)
            self.changed = True

    def restore(self) -> None:
        for path, data in self._backups.items():
            if data is None:
                if os.path.lexists(path):
                    os.unlink(path)
            else:
                mode, uid, gid = self._meta[path]
                write_file(path, data, mode=mode)
                os.chown(path, uid, gid)

    def __enter__(self) -> "ConfigTransaction":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self.restore()
            return False
        if not self.changed:
            return False
        try:
            for cmd in self.validate:
                run(cmd)
        except HelperError as err:
            self.restore()
            raise HelperError(f"new configuration rejected, previous configuration kept: {err}") from None
        try:
            for cmd in self.reload:
                run(cmd)
        except HelperError as err:
            self.restore()
            for cmd in self.reload:
                run(cmd, check=False)
            raise HelperError(f"activation failed, previous configuration restored: {err}") from None
        for path, _ in self._backups.items():
            if os.path.isfile(path) and not os.path.islink(path):
                dest = LKG_DIR + path
                os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
                shutil.copy2(path, dest)
        return False


def selfsigned_cert(cert: str, key: str, names: list[str], days: int = 825) -> bool:
    """Create a self-signed certificate for names unless a valid one exists."""
    if os.path.exists(cert) and os.path.exists(key):
        cp = run(["openssl", "x509", "-in", cert, "-noout", "-checkend", "2592000", "-ext", "subjectAltName"],
                 check=False)
        if cp.returncode == 0 and all(f"DNS:{n}" in cp.stdout for n in names):
            return False
    os.makedirs(os.path.dirname(cert), mode=0o755, exist_ok=True)
    san = ",".join(f"DNS:{n}" for n in names)
    tmpkey = key + ".new"
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days), "-subj", f"/CN={names[0]}",
         "-addext", f"subjectAltName={san}", "-keyout", tmpkey, "-out", cert + ".new"])
    os.chmod(tmpkey, 0o600)
    os.replace(tmpkey, key)
    os.replace(cert + ".new", cert)
    return True
