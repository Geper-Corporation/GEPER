"""
clinical/request_context.py
───────────────────────────
QA-OBS-004: WHO (from where) made a change. `audit_log.ip_address` existed, but only the login rows and a few explicit callers ever filled it,
so `patient_created` and every other data-change row had `ip_address = NULL`. This module carries the CLIENT CONTEXT of the current HTTP
request to the one place audit rows are written, so every row written while serving a request records where the request came from.

WHAT IS RECORDED, AND WHAT IS NOT.
  * the client address, exactly as the login path attributes it (`auth_endpoints._effective_client_host`): the socket peer, and
    `X-Forwarded-For` ONLY when the peer is a proxy listed in CLINICAL_TRUSTED_PROXIES (founder decision AUTH-02). From anyone else the header
    is not read, so a caller cannot choose the address it is attributed to. A value that is not an IP address (a unix socket, a test client)
    is recorded as NULL, never guessed.
  * the `User-Agent` header, as untrusted client-supplied text: control characters removed, whitespace collapsed, cut to
    `USER_AGENT_MAX_CHARS` (256, also a CHECK constraint on the column). It identifies a software client, not a person, and is recorded so
    that a stolen-session pattern ("one session, two very different clients") can be seen. It is NEVER used to make a decision.
  * nothing else: no cookies, no tokens, no request body, no query string, no other header.
PRIVACY. An IP address and a client string are personal data. They live only in the append-only audit log (which is already the record of
who did what); they are covered by the audit-retention decision, which is still open and is NOT decided here (docs/AUDIT_LOG_INTEGRITY.md).
Both are part of the row's tamper-evidence digest when present (`geper-audit-row/2`, migration 0034), so they cannot be edited afterwards
without detection.

HOW IT TRAVELS. A global FastAPI dependency (`clinical/client_context_dependency.py::capture_client_context`, kept apart so this module, which the data layer imports, stays free of any web framework; an async one so that it runs in the request's own context and the
threadpool that runs the synchronous endpoints inherits the value) sets a ContextVar; `DataAccess._write_audit_entry` / `_audit` read it when the
caller passed no explicit address. It is a dependency and not middleware, like the origin rule (AUTH-11: no fail-open layer above fail-closed ones).
Outside a request (a worker, a CLI, a test calling DataAccess directly) nothing is set and the columns stay NULL, exactly as before.
"""

from __future__ import annotations

import contextvars
import ipaddress
import re
from typing import Optional, Tuple

USER_AGENT_MAX_CHARS = 256
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SPACES = re.compile(r"\s+")

_client: contextvars.ContextVar[Tuple[Optional[str], Optional[str]]] = contextvars.ContextVar(
    "clinical_request_client", default=(None, None)
)


def sanitize_user_agent(value: Optional[str]) -> Optional[str]:
    """Client-supplied text made safe to store: no control characters, single spaces, at most USER_AGENT_MAX_CHARS characters; None if nothing is left."""
    if not isinstance(value, str):
        return None
    cleaned = _SPACES.sub(" ", _CONTROL.sub(" ", value)).strip()
    cleaned = cleaned[:USER_AGENT_MAX_CHARS].rstrip()
    return cleaned or None


def valid_ip(value: Optional[str]) -> Optional[str]:
    """The canonical text of an IP address, or None for anything else (the column is INET)."""
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def set_client(ip: Optional[str], user_agent: Optional[str]) -> contextvars.Token:
    return _client.set((valid_ip(ip), sanitize_user_agent(user_agent)))


def reset_client(token: contextvars.Token) -> None:
    _client.reset(token)


def current_ip() -> Optional[str]:
    return _client.get()[0]


def current_user_agent() -> Optional[str]:
    return _client.get()[1]
