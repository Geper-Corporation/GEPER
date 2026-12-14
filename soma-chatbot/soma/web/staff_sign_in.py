"""Hospital staff sign-in: Soma uses the GEPER session the staff app already has.

Turned on with SOMA_REQUIRE_GEPER_SESSION=1 (on by default when SOMA_LOCAL_ONLY=1).
Then:

- every /api/ request needs a live GEPER staff session. Soma reads it from the
  GEPER staff cookie (`clinical_session`), which the browser sends because the
  proxy serves Soma on the same host name as GEPER and the staff app
  (README, "Staff sign-in"). Soma checks it with GEPER (`GET /auth/me`) and
  refuses with 401 `geper_sign_in_required` when it is missing or ended;
- Soma's own sign-in form is switched off (409 `sign_in_through_staff_app`):
  there is one sign-in, the staff app's;
- each signed-in person gets their own workspace, keyed by their GEPER
  session, and a change of session never shows the previous person's chat;
- Soma never ends the GEPER session itself, because it belongs to the staff app;
- each /api/ request is written to a usage log (SOMA_USAGE_LOG): when, which
  GEPER user and hospital, what was done, and the result. The log holds no
  question text, answer or patient name.

The hospital separation comes from GEPER: Soma calls GEPER with the person's own
session, so GEPER's own organisation rules decide what Soma can read.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

from ..local_only import local_only

log = logging.getLogger("soma.web.staff_sign_in")

GEPER_STAFF_COOKIE = "clinical_session"
CHECK_SECONDS = 60          # how long one GEPER check of a session is trusted
TIMEOUT = 10
_UUID = re.compile(r"^[0-9a-fA-F-]{36}$")
# Ids in paths (conversation ids, report ids) stay; nothing else that varies is logged.
_SAFE_PATH = re.compile(r"[^A-Za-z0-9/_.\-]")

# Soma's own GEPER sign-in and sign-out. The staff app owns the session in this mode.
OWN_SIGN_IN_PATHS = ("/api/geper/login", "/api/geper/logout")


def required_from_env():
    value = os.environ.get("SOMA_REQUIRE_GEPER_SESSION", "").strip()
    if value in ("0", "1"):
        return value == "1"
    if value:
        raise SystemExit("SOMA_REQUIRE_GEPER_SESSION must be 0 or 1.")
    return local_only()


def session_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


class GeperSessionCheck:
    """Asks GEPER whose session a token is. Remembers each answer for a minute."""

    def __init__(self, geper_url):
        self.base_url = str(geper_url).strip().rstrip("/")
        self._http = requests.Session()
        self._http.trust_env = False
        self._cache = {}
        self._lock = threading.Lock()

    def identity(self, token):
        """{'user_id', 'org_id'} for a live staff session, or None."""
        if not token:
            return None
        key = session_key(token)
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] > now:
                return hit[0]
        identity = self._ask(token)
        with self._lock:
            if len(self._cache) > 1000:
                self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
            if identity:
                self._cache[key] = (identity, now + CHECK_SECONDS)
            else:
                self._cache.pop(key, None)
        return identity

    def _ask(self, token):
        try:
            response = self._http.get(self.base_url + "/auth/me", headers={"Authorization": f"Bearer {token}"},
                                      timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException:
            log.warning("GEPER could not be reached to check a staff session.")
            return None
        if response.status_code != 200:
            return None
        try:
            body = response.json()
            user_id, org_id = str(body["user_id"]), str(body["org_id"])
        except (ValueError, KeyError, TypeError):
            return None
        if not (_UUID.match(user_id) and _UUID.match(org_id)):
            return None
        return {"user_id": user_id, "org_id": org_id}


    def access(self, token):
        """The staff member's own GEPER roles and capabilities (`GET /auth/me/roles`), asked fresh each time.

        {'roles': [...], 'capabilities': [...] or None}, or None when GEPER does not answer.
        """
        if not token:
            return None
        try:
            response = self._http.get(self.base_url + "/auth/me/roles", headers={"Authorization": f"Bearer {token}"},
                                      timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException:
            log.warning("GEPER could not be reached to check a staff member's roles.")
            return None
        if response.status_code != 200:
            return None
        try:
            body = response.json()
            roles = body["roles"]
            capabilities = body.get("capabilities")  # None: an older GEPER that does not send them
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if not isinstance(roles, list) or not isinstance(capabilities, (list, type(None))):
            return None
        return {"roles": [str(r) for r in roles],
                "capabilities": None if capabilities is None else [str(c) for c in capabilities]}

    def roles(self, token):
        """The staff member's own GEPER roles, asked fresh each time. Empty when unknown."""
        return (self.access(token) or {}).get("roles", [])


ADMINISTRATOR = "Administrator"


class UsageLog:
    """Append-only JSON lines. No question text, answers or patient names."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        if path:
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)

    def write(self, identity, method, path, status):
        if not self.path:
            return
        entry = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "user_id": (identity or {}).get("user_id"),
            "org_id": (identity or {}).get("org_id"),
            "method": method,
            "path": _SAFE_PATH.sub("", path)[:200],
            "status": status,
        }
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with self._lock:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(descriptor, line.encode())
            finally:
                os.close(descriptor)


def staff_cookie(headers):
    """The GEPER staff session from the request's Cookie header."""
    for part in (headers.get("cookie") or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == GEPER_STAFF_COOKIE and value:
            return value
    return ""
