"""Minimal HTTPS client for the central API (stdlib only, certificate verified)."""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any


class CentralUnavailable(Exception):
    """Network error, timeout or 5xx: retry later."""


class CentralError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, base_url: str, ca_file: str | None = None, timeout: float = 20):
        self.base = base_url.rstrip("/")
        self.ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.timeout = timeout
        self.credential: str | None = None

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
             credential: str | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "whp-agent")
        cred = credential or self.credential
        if cred:
            req.add_header("Authorization", f"Bearer {cred}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            if exc.code >= 500:
                raise CentralUnavailable(f"HTTP {exc.code}") from None
            raise CentralError(exc.code, payload) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise CentralUnavailable(str(reason)) from None
