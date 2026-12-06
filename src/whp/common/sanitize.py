"""Scrub secrets out of text before it is logged, stored or displayed."""

from __future__ import annotations

import re

_PATTERNS = [
    # Agent credentials and enrollment tokens issued by this platform.
    (re.compile(r"whp[12]\.[A-Za-z0-9_.-]+"), "whp*.***"),
    (re.compile(r"whpe_[A-Za-z0-9_-]+"), "whpe_***"),
    # bcrypt / crypt hashes
    (re.compile(r"\$2[aby]\$\d\d\$[./A-Za-z0-9]{53}"), "$2*$***"),
    (re.compile(r"\$(5|6|y)\$[^\s:]+"), "$*$***"),
    # key=value style secrets
    (re.compile(r"(?i)(password|passwd|pass|secret|token|credential|authorization|bearer)(\s*[=:]\s*|\s+)([^\s,;'\"]+)"),
     r"\1\2***"),
    (re.compile(r"(?i)(IDENTIFIED\s+BY\s+)'[^']*'"), r"\1'***'"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "<private key>"),
]

MAX_LEN = 2000


def scrub(text: object, limit: int = MAX_LEN) -> str:
    s = str(text)
    for pat, repl in _PATTERNS:
        s = pat.sub(repl, s)
    s = "".join(ch if ch == "\n" or ch == "\t" or ord(ch) >= 32 else "?" for ch in s)
    if len(s) > limit:
        s = s[: limit - 3] + "..."
    return s
