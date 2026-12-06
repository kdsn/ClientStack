"""Versioned task definitions shared by the central API and the hosting agent.

Only the task types listed in TASK_TYPES exist. Every payload is validated
field by field on the central side (before the task is stored), again by the
agent (before it is accepted) and once more by the privileged helper (before
anything is changed on the system). Unknown fields are rejected.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

SCHEMA_VERSION = 1

ENVIRONMENTS = ("production", "staging")
ROLES = ("web", "mail")
TLS_MODES = ("letsencrypt", "selfsigned")

_HOST_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
HOSTNAME_RE = re.compile(rf"^(?=.{{1,253}}$){_HOST_LABEL}(\.{_HOST_LABEL})+$")
HANDLE_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
LOCAL_PART_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._+-]{0,62}[a-z0-9])?$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}$")
# Dovecot passwd-file scheme written by the central CLI (bcrypt, cost >= 10).
PASSWORD_HASH_RE = re.compile(r"^\{BLF-CRYPT\}\$2[aby]\$(1[0-9]|2[0-9]|3[01])\$[./A-Za-z0-9]{53}$")
TITLE_RE = re.compile(r"^[^\x00-\x1f\x7f<>]{1,120}$")


class ValidationError(ValueError):
    """Raised when a payload does not match its schema."""


def _uuid(v: Any) -> str:
    if not isinstance(v, str):
        raise ValidationError("must be a UUID string")
    try:
        u = uuid.UUID(v)
    except ValueError as exc:
        raise ValidationError("must be a UUID") from exc
    if str(u) != v:
        raise ValidationError("must be a canonical lower-case UUID")
    return v


def _hostname(v: Any) -> str:
    if not isinstance(v, str) or not HOSTNAME_RE.match(v):
        raise ValidationError("must be a lower-case fully qualified host name")
    return v


def _handle(v: Any) -> str:
    if not isinstance(v, str) or not HANDLE_RE.match(v):
        raise ValidationError("must match ^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
    return v


def _env(v: Any) -> str:
    if v not in ENVIRONMENTS:
        raise ValidationError(f"must be one of {ENVIRONMENTS}")
    return v


def _tls(v: Any) -> str:
    if v not in TLS_MODES:
        raise ValidationError(f"must be one of {TLS_MODES}")
    return v


def _email(v: Any) -> str:
    if not isinstance(v, str) or not EMAIL_RE.match(v):
        raise ValidationError("must be an e-mail address")
    return v


def _title(v: Any) -> str:
    if not isinstance(v, str) or not TITLE_RE.match(v):
        raise ValidationError("must be 1-120 printable characters without < or >")
    return v


def _local_part(v: Any) -> str:
    if not isinstance(v, str) or not LOCAL_PART_RE.match(v):
        raise ValidationError("must be a lower-case mailbox local part")
    return v


def _password_hash(v: Any) -> str:
    if not isinstance(v, str) or not PASSWORD_HASH_RE.match(v):
        raise ValidationError("must be a {BLF-CRYPT} bcrypt hash")
    return v


def _aliases(v: Any) -> list[str]:
    if not isinstance(v, list) or len(v) > 10:
        raise ValidationError("must be a list of at most 10 host names")
    return [_hostname(x) for x in v]


@dataclass(frozen=True)
class TaskType:
    name: str
    version: int
    role: str
    fields: dict[str, Callable[[Any], Any]]
    optional: dict[str, Callable[[Any], Any]]
    # Field holding the stable resource ID that the helper keys its work on.
    resource_field: str
    # Fields that must never be logged, displayed or persisted outside the helper.
    secret_fields: tuple[str, ...] = ()


TASK_TYPES: dict[str, TaskType] = {
    t.name: t
    for t in (
        TaskType(
            name="wordpress.instance.ensure",
            version=1,
            role="web",
            fields={
                "instance_id": _uuid,
                "site_id": _uuid,
                "customer_id": _uuid,
                "customer_handle": _handle,
                "domain": _hostname,
                "environment": _env,
                "hostname": _hostname,
                "admin_email": _email,
                "site_title": _title,
                "tls_mode": _tls,
            },
            optional={"aliases": _aliases},
            resource_field="instance_id",
        ),
        TaskType(
            name="mail.domain.ensure",
            version=1,
            role="mail",
            fields={
                "maildomain_id": _uuid,
                "customer_id": _uuid,
                "customer_handle": _handle,
                "domain": _hostname,
            },
            optional={},
            resource_field="maildomain_id",
        ),
        TaskType(
            name="mail.mailbox.ensure",
            version=1,
            role="mail",
            fields={
                "mailbox_id": _uuid,
                "maildomain_id": _uuid,
                "customer_id": _uuid,
                "customer_handle": _handle,
                "domain": _hostname,
                "local_part": _local_part,
                "password_hash": _password_hash,
            },
            optional={},
            resource_field="mailbox_id",
            secret_fields=("password_hash",),
        ),
    )
}


def validate_payload(task_type: str, version: int, payload: Any) -> dict[str, Any]:
    """Return a validated copy of payload or raise ValidationError."""
    spec = TASK_TYPES.get(task_type)
    if spec is None:
        raise ValidationError(f"unknown task type {task_type!r}")
    if version != spec.version:
        raise ValidationError(f"unsupported version {version} for {task_type} (supported: {spec.version})")
    if not isinstance(payload, dict):
        raise ValidationError("payload must be an object")
    unknown = set(payload) - set(spec.fields) - set(spec.optional)
    if unknown:
        raise ValidationError(f"unknown fields: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    for name, check in spec.fields.items():
        if name not in payload:
            raise ValidationError(f"missing field {name!r}")
        try:
            out[name] = check(payload[name])
        except ValidationError as exc:
            raise ValidationError(f"{name}: {exc}") from None
    for name, check in spec.optional.items():
        if name in payload:
            try:
                out[name] = check(payload[name])
            except ValidationError as exc:
                raise ValidationError(f"{name}: {exc}") from None
    if task_type == "wordpress.instance.ensure":
        host = out["hostname"]
        if not (host == out["domain"] or host.endswith("." + out["domain"])):
            raise ValidationError("hostname must be the domain or a sub-domain of it")
    return out


def redact(task_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Copy of payload without secret fields, safe for logs and status pages."""
    spec = TASK_TYPES.get(task_type)
    secret = spec.secret_fields if spec else ()
    return {k: ("***" if k in secret else v) for k, v in payload.items()}


def role_for(task_type: str) -> str:
    return TASK_TYPES[task_type].role


def resource_id(task_type: str, payload: dict[str, Any]) -> str:
    return payload[TASK_TYPES[task_type].resource_field]
