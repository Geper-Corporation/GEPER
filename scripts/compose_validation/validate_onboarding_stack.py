#!/usr/bin/env python3
"""
scripts/compose_validation/validate_onboarding_stack.py
───────────────────────────────────────────────────────
Executes the hospital-onboarding acceptance scenarios A to H over HTTP against a RUNNING Compose stack (docker-compose.clinical.yml, profiles with-db + platform;
migration 0024, the platform service and the tenant service). Synthetic data only. Standard library only (no httpx, no pyotp: RFC 6238 is computed here).

    python3 validate_onboarding_stack.py \\
        --tenant   http://127.0.0.1:18100 \\
        --platform http://127.0.0.1:18101 \\
        --material /path/bootstrap_material.json \\
        --db-container geper-onb-wp6b-clinical-db-1 \\
        --containers geper-onb-wp6b-clinical-api-1,geper-onb-wp6b-clinical-platform-1 \\
        --evidence /path/to/evidence_dir

THE BOOTSTRAP MATERIAL is a JSON file written by the caller after it ran `python -m clinical.platform_bootstrap` twice (two custodians):
    {"operators": [{"email": "...", "operator_id": "...", "activation_code": "..."}, {...}]}
It is read, never printed, and holds the only secrets this script is given.

WHAT IS PRINTED. One line per request (`REQ`: method, path, the NAMES of the body fields, and the HTTP status; never a secret value) and one line per check
(`PASS` / `FAIL`, an id, what was asserted). Every secret the script generates or receives (passwords, one-time tokens, activation codes, TOTP secrets, session
tokens) is registered and replaced by `<secret-N>` in anything printed. The values are written ONLY to `--secrets-out` (default: a mode-600 file next to the
evidence directory, to be deleted by the caller), which the log-leak check (`--containers`) greps `docker logs` for.

SAFETY. Base URLs must be loopback (127.0.0.1, ::1, localhost); a non-loopback URL is refused. Nothing here touches a real hospital: every name is labelled
synthetic. SQL is run ONLY (a) read-only, as the database owner through `docker exec`, to check which organisation owns a row and that another organisation's
rows did not change, and (b) in the three places the script says so (planting a report chain no HTTP route can create, and moving an invitation's expiry into the past,
because the minimum lifetime is one hour).

Exit code: 0 when every check passed, 1 when any failed, 2 on a harness error.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets as _secrets
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

# ── output and bookkeeping ────────────────────────────────────────────────────────────────────────────────────────────────

SECRETS: List[str] = []
RESULTS: List[Dict[str, Any]] = []
REQUEST_LOG: List[Dict[str, Any]] = []
FINDINGS: List[Dict[str, Any]] = []
_PASS = _FAIL = 0
_SECRET_FIELDS = {
    "password",
    "new_password",
    "current_password",
    "totp_code",
    "token",
    "activation_code",
    "activation_token",
    "ticket",
    "enrolment_code",
    "secret",
    "backup_codes",
    "provisioning_uri",
}


def reg(value: Optional[str]) -> Optional[str]:
    """Register a secret value so it never appears in printed output; returns it unchanged."""
    if value and len(value) >= 6 and value not in SECRETS:
        SECRETS.append(value)
    return value


def scrub(text: str) -> str:
    for index, value in enumerate(SECRETS):
        if value in text:
            text = text.replace(value, f"<secret-{index}>")
    return text


def out(line: str = "") -> None:
    print(scrub(line), flush=True)


def check(check_id: str, ok: bool, what: str, detail: str = "") -> bool:
    global _PASS, _FAIL
    if ok:
        _PASS += 1
    else:
        _FAIL += 1
    RESULTS.append({"id": check_id, "ok": bool(ok), "what": what, "detail": scrub(detail)})
    out(
        f"{'PASS' if ok else 'FAIL'}  [{check_id}] {what}"
        + (f"  ({detail})" if detail and not ok else (f"  [{detail}]" if detail else ""))
    )
    return bool(ok)


def finding(check_id: str, severity: str, summary: str, request: str, observed: str, expected: str) -> None:
    FINDINGS.append(
        {
            "id": check_id,
            "severity": severity,
            "summary": summary,
            "request": request,
            "observed": scrub(observed),
            "expected": expected,
        }
    )


def section(title: str) -> None:
    out()
    out(f"== {title}")


# ── TOTP (RFC 6238, HMAC-SHA1, 6 digits, 30 s), standard library only ─────────────────────────────────────────────────────


def _hotp(secret_b32: str, counter: int) -> str:
    padded = secret_b32.strip().replace(" ", "").upper()
    padded += "=" * (-len(padded) % 8)
    digest = hmac.new(base64.b32decode(padded), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{value:06d}"


class TotpClock:
    """
    Hands out a code for a given authenticator secret that the server will accept: the server tolerates one step either side of its own clock and refuses any
    step not strictly greater than the last one it accepted for that account (replay guard). So each account's codes are issued with strictly rising steps,
    and when the next step is further than one ahead of the clock this waits (bounded, at most ~31 s) for the clock to catch up.
    """

    def __init__(self) -> None:
        self.last: Dict[str, int] = {}
        self.waits = 0

    def code(self, secret_b32: str) -> str:
        now_step = int(time.time()) // 30
        step = max(now_step, self.last.get(secret_b32, -1) + 1)
        if step > now_step + 1:
            # the server's clock must reach step - 1 for `step` to be inside its window
            target = (step - 1) * 30 + 0.4
            delay = target - time.time()
            if delay > 0:
                self.waits += 1
                time.sleep(min(delay, 32))
        self.last[secret_b32] = step
        return _hotp(secret_b32, step)

    def note_used(self, secret_b32: str, code: str) -> None:
        """A code the server consumed that this class did not hand out (not used: every code comes from `code`)."""
        raise NotImplementedError


TOTP = TotpClock()

# ── HTTP ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _loopback(url: str) -> Tuple[str, int]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or not parsed.port:
        raise SystemExit(f"refusing {url!r}: only an http://127.0.0.1:PORT (loopback) base URL is accepted")
    return parsed.hostname, parsed.port


class Pacer:
    """Keeps this script under the services' own per-source throttle (10 per minute per process, per route class): a sliding window of `limit` per `window`."""

    def __init__(self, limit: int = 9, window: float = 60.0) -> None:
        self.limit, self.window, self.stamps = limit, window, []  # type: ignore[var-annotated]
        self.slept = 0.0

    def wait(self) -> None:
        now = time.time()
        self.stamps = [t for t in self.stamps if now - t < self.window]
        if len(self.stamps) >= self.limit:
            delay = self.window - (now - self.stamps[0]) + 0.5
            if delay > 0:
                self.slept += delay
                time.sleep(delay)
        self.stamps.append(time.time())


class Resp:
    def __init__(self, status: int, headers: Dict[str, str], raw: bytes, set_cookies: List[str]) -> None:
        self.status, self.headers, self.raw, self.set_cookies = status, headers, raw, set_cookies
        self.text = raw.decode("utf-8", "replace")
        try:
            self.json: Any = json.loads(self.text) if self.text else None
        except ValueError:
            self.json = None

    def detail(self) -> str:
        return str(self.json.get("detail")) if isinstance(self.json, dict) and "detail" in self.json else ""


PACERS: Dict[str, Pacer] = {}


def _pacer_key(base: str, path: str) -> Optional[str]:
    if path.startswith("/platform/auth/login") or path.startswith("/platform/auth/activate/"):
        return base + "#platform-unauth"
    if path in ("/auth/login", "/portal/login") or path.startswith("/auth/enrol-second-factor/"):
        return base + "#login"
    if path.startswith("/auth/activate/") or path == "/auth/password-reset/complete":
        return base + "#activation"
    return None


class Client:
    """One principal's HTTP session: a base URL and a cookie jar. Redacts every secret in what it prints."""

    def __init__(self, base: str, name: str) -> None:
        self.base, self.name = base.rstrip("/"), name
        self.host, self.port = _loopback(self.base)
        self.jar: Dict[str, str] = {}
        self.last: Optional[Resp] = None

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        headers: Optional[Dict[str, str]] = None,
        quiet: bool = False,
        send_cookies: bool = True,
        raw_body: Optional[bytes] = None,
    ) -> Resp:
        key = _pacer_key(self.base, path)
        if key:
            PACERS.setdefault(key, Pacer()).wait()
        # a value given as a callable (an authenticator code) is computed NOW, after any pacing sleep: a code made before a 60 s wait would be stale
        shown_body = body
        if isinstance(body, dict):
            body = {k: (v() if callable(v) else v) for k, v in body.items()}
        for attempt in (1, 2):
            response = self._once(method, path, body, headers or {}, send_cookies, raw_body)
            if response.status == 429 and attempt == 1:
                retry = int(response.headers.get("retry-after", "30") or 30)
                out(f"INFO  429 from {method} {path}: waiting {min(retry, 65)}s (Retry-After) and retrying once")
                time.sleep(min(retry, 65) + 1)
                continue
            break
        self.last = response
        if not quiet:
            fields = ""
            if isinstance(shown_body, dict):
                shown = []
                for k, v in shown_body.items():
                    shown.append(k if (k in _SECRET_FIELDS or callable(v)) else f"{k}={json.dumps(v)[:60]}")
                fields = " {" + ", ".join(shown) + "}"
            shown_detail = (
                response.detail()
                if response.detail() and not response.detail().startswith("[")
                else ("(validation error list)" if response.detail() else "")
            )
            out(
                f"REQ   {self.name:<10} {method} {path}{fields} -> {response.status}"
                + (f" {shown_detail}" if shown_detail else "")
            )
        extra = sorted(k for k in response.headers if k not in ("date", "content-length", "content-type", "server"))
        REQUEST_LOG.append(
            {
                "as": self.name,
                "base": self.base,
                "method": method,
                "path": re.sub(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "{id}", path.split("?")[0]
                ),
                "fields": sorted(body) if isinstance(body, dict) else None,
                "status": response.status,
                "headers": extra,
                "cache_control": response.headers.get("cache-control"),
                "server_header": response.headers.get("server"),
            }
        )
        return response

    def _once(
        self, method: str, path: str, body: Any, headers: Dict[str, str], send_cookies: bool, raw_body: Optional[bytes]
    ) -> Resp:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=60)
        try:
            payload = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
            sent = {"Accept": "application/json", **headers}
            if payload is not None:
                sent.setdefault("Content-Type", "application/json")
            if send_cookies and self.jar:
                sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
            connection.request(method, path, body=payload, headers=sent)
            raw = connection.getresponse()
            data = raw.read()
            set_cookies = raw.msg.get_all("Set-Cookie") or []
            response = Resp(raw.status, {k.lower(): v for k, v in raw.getheaders()}, data, set_cookies)
        finally:
            connection.close()
        for cookie in response.set_cookies:
            name, _, rest = cookie.partition("=")
            value = rest.split(";", 1)[0]
            if "max-age=0" in cookie.lower() or value in ("", '""'):
                self.jar.pop(name, None)
            else:
                self.jar[name] = reg(value) or value
        return response

    def get(self, path: str, **kw: Any) -> Resp:
        return self.request("GET", path, None, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> Resp:
        return self.request("POST", path, {} if body is None else body, **kw)

    def patch(self, path: str, body: Any, **kw: Any) -> Resp:
        return self.request("PATCH", path, body, **kw)

    def delete(self, path: str, body: Any = None, **kw: Any) -> Resp:
        return self.request("DELETE", path, body, **kw)


# ── database (owner, read-mostly, through docker exec) ────────────────────────────────────────────────────────────────────

DB_CONTAINER: Optional[str] = None


def psql(sql: str, *, who: str = "postgres") -> str:
    if not DB_CONTAINER:
        raise RuntimeError("no --db-container given")
    done = subprocess.run(
        [
            "docker",
            "exec",
            DB_CONTAINER,
            "psql",
            "-U",
            who,
            "-d",
            "clinical",
            "-v",
            "ON_ERROR_STOP=1",
            "-X",
            "-q",
            "-tA",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(f"psql failed: {scrub(done.stderr.strip())[:300]}")
    return done.stdout.strip()


def new_password() -> str:
    return reg("Wp6b-" + _secrets.token_urlsafe(15) + "-x9")  # type: ignore[return-value]


def uid() -> str:
    return str(uuid.uuid4())


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# the world the scenarios build
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

UNIFORM_401 = {"detail": "Authentication failed."}
RUN = _secrets.token_hex(3)
SYNTH = "synthetic.invalid"


class Operator:
    def __init__(self, label: str, email: str, operator_id: str, code: str, platform_url: str) -> None:
        self.label, self.email, self.operator_id, self.activation_code = label, email, operator_id, reg(code)
        self.password = new_password()
        self.secret: Optional[str] = None
        self.client = Client(platform_url, label)

    def totp(self) -> str:
        assert self.secret
        return reg(TOTP.code(self.secret)) or ""


class Person:
    """A tenant account: an activated staff member (or administrator) of one hospital, with its own session."""

    def __init__(self, org: "Org", label: str, email: str, roles: List[str], tenant_url: str) -> None:
        self.org, self.label, self.email, self.roles = org, label, email, roles
        self.password = new_password()
        self.secret: Optional[str] = None
        self.user_id: Optional[str] = None
        self.client = Client(tenant_url, f"{org.key}.{label}")
        self.token: Optional[str] = None

    def totp(self) -> str:
        assert self.secret
        return reg(TOTP.code(self.secret)) or ""


class Org:
    def __init__(self, key: str, name: str, code: str) -> None:
        self.key, self.name, self.code = key, name, code
        self.org_id: Optional[str] = None
        self.people: Dict[str, Person] = {}
        self.updated_at: Optional[str] = None


class World:
    def __init__(self, args: argparse.Namespace, material: Dict[str, Any]) -> None:
        self.args = args
        self.tenant_url, self.platform_url = args.tenant.rstrip("/"), args.platform.rstrip("/")
        self.ops = [
            Operator(f"op{i + 1}", o["email"], o["operator_id"], o["activation_code"], self.platform_url)
            for i, o in enumerate(material["operators"])
        ]
        self.anon = Client(self.tenant_url, "anon")
        self.panon = Client(self.platform_url, "p-anon")
        self.orgs: Dict[str, Org] = {}
        self.markers: Dict[
            str, List[str]
        ] = {}  # org key -> strings that must never appear in another organisation's responses

    def org(self, key: str, name: str, code: str) -> Org:
        self.orgs[key] = Org(key, name, code)
        return self.orgs[key]


def email_for(org: Org, label: str) -> str:
    return f"{label}.{org.key.lower()}.{RUN}@{SYNTH}"


def expect_uniform_401(check_id: str, what: str, r: Resp) -> bool:
    return check(check_id, r.status == 401 and r.json == UNIFORM_401, what, f"status {r.status} body {r.text[:120]}")


# ── tenant person helpers ──────────────────────────────────────────────────────────────────────────────────────────────────


def activate_person(
    w: World, person: Person, token: str, *, full_name: Optional[str] = None, inspect_first: bool = False
) -> bool:
    """(inspect ->) begin -> complete, as the invitee. Leaves the person logged in. Returns True when a session was opened."""
    person.token = reg(token)
    c = person.client
    if inspect_first:
        r = c.post("/auth/activate/inspect", {"token": token})
        if r.status != 200:
            return False
    full = full_name or f"Synthetic {person.label} ({person.org.key})"
    r = c.post("/auth/activate/begin", {"token": token, "password": person.password, "full_name": full})
    if r.status != 200 or not r.json:
        return False
    person.secret = reg(r.json["secret"])
    reg(r.json["ticket"])
    for code in r.json.get("backup_codes", []):
        reg(code)
    r = c.post(
        "/auth/activate/complete",
        {
            "token": token,
            "password": person.password,
            "full_name": full,
            "ticket": r.json["ticket"],
            "totp_code": person.totp,
        },
    )
    return r.status == 204


def tenant_login(
    person: Person,
    *,
    org_id: Optional[str] = None,
    password: Optional[str] = None,
    code: Optional[str] = None,
    client: Optional[Client] = None,
    with_code: bool = True,
) -> Resp:
    body: Dict[str, Any] = {"email": person.email, "password": password if password is not None else person.password}
    if with_code:
        body["totp_code"] = code if code is not None else person.totp
    if org_id:
        body["org_id"] = org_id
    return (client or person.client).post("/auth/login", body)


def whoami(person: Person) -> Resp:
    return person.client.get("/auth/me", quiet=True)


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO A: operator bootstrap, operator login, two hospitals, initial-administrator invitations
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def cookie_attrs_ok(r: Resp, name: str) -> Tuple[bool, str]:
    mine = [c for c in r.set_cookies if c.startswith(name + "=")]
    if len(mine) != 1:
        return False, f"{len(mine)} Set-Cookie headers named {name}"
    low = mine[0].lower()
    parts = [p.strip() for p in low.split(";")]
    ok = (
        "httponly" in parts
        and "secure" in parts
        and "samesite=strict" in parts
        and "path=/" in parts
        and not any(p.startswith("domain=") for p in parts)
    )
    return ok, "attributes: " + "; ".join(parts[1:])


def operator_activate(w: World, op: Operator) -> None:
    c = op.client
    r = c.post(
        "/platform/auth/activate/begin",
        {"email": op.email, "activation_code": op.activation_code, "password": "password1234"},
    )
    check(
        f"A.{op.label}.1",
        r.status == 422 and r.detail() == "password_policy_refused",
        f"{op.label}: a weak password is refused at activation (AUTH-14 policy)",
        f"{r.status} {r.detail()}",
    )
    r = c.post(
        "/platform/auth/activate/begin", {"email": op.email, "activation_code": "x" * 30, "password": op.password}
    )
    check(f"A.{op.label}.2", r.status == 401, f"{op.label}: a wrong activation code is the generic 401", str(r.status))
    r = c.post(
        "/platform/auth/activate/begin",
        {"email": op.email, "activation_code": op.activation_code, "password": op.password},
    )
    ok = (
        r.status == 200
        and all(k in (r.json or {}) for k in ("secret", "provisioning_uri", "backup_codes", "ticket"))
        and len(r.json["backup_codes"]) == 8
    )
    check(
        f"A.{op.label}.3",
        ok,
        f"{op.label}: activate/begin returns secret, provisioning URI, 8 backup codes and a sealed ticket; Cache-Control: {r.headers.get('cache-control')}",
        f"{r.status}",
    )
    check(
        f"A.{op.label}.3b",
        r.headers.get("cache-control") == "no-store",
        f"{op.label}: the one-time-secret response carries Cache-Control: no-store",
    )
    if not ok:
        raise SystemExit("operator activation failed; cannot continue")
    op.secret = reg(r.json["secret"])
    reg(r.json["ticket"])
    for b in r.json["backup_codes"]:
        reg(b)
    r = c.post(
        "/platform/auth/activate/complete",
        {
            "email": op.email,
            "activation_code": op.activation_code,
            "password": op.password,
            "ticket": r.json["ticket"],
            "totp_code": "000000",
        },
    )
    check(
        f"A.{op.label}.4",
        r.status == 401,
        f"{op.label}: activate/complete with a wrong first authenticator code is refused (401)",
        str(r.status),
    )
    begin = c.post(
        "/platform/auth/activate/begin",
        {"email": op.email, "activation_code": op.activation_code, "password": op.password},
    )
    # the unfinished activation stored nothing, so the code still works and a fresh ticket is issued (and the first secret is discarded)
    check(
        f"A.{op.label}.4b",
        begin.status == 200,
        f"{op.label}: nothing was stored by the refused completion (begin still works with the same code)",
        str(begin.status),
    )
    op.secret = reg(begin.json["secret"])
    reg(begin.json["ticket"])
    r = c.post(
        "/platform/auth/activate/complete",
        {
            "email": op.email,
            "activation_code": op.activation_code,
            "password": op.password,
            "ticket": begin.json["ticket"],
            "totp_code": op.totp,
        },
    )
    ok_c, why = cookie_attrs_ok(r, "__Host-platform_session")
    check(
        f"A.{op.label}.5",
        r.status == 204 and ok_c,
        f"{op.label}: activation completes: 204 + __Host-platform_session (HttpOnly, Secure, SameSite=Strict, Path=/, no Domain)",
        f"{r.status} {why}",
    )
    r = c.post(
        "/platform/auth/activate/begin",
        {"email": op.email, "activation_code": op.activation_code, "password": op.password},
    )
    check(
        f"A.{op.label}.6",
        r.status == 401,
        f"{op.label}: the activation code is single use (replay -> 401)",
        str(r.status),
    )
    r = c.get("/platform/auth/me")
    check(
        f"A.{op.label}.7",
        r.status == 200 and r.json.get("role") == "support_admin" and r.json.get("email") == op.email,
        f"{op.label}: /platform/auth/me names the support admin",
        r.text[:100],
    )


def operator_login(op: Operator, *, fresh: bool = True) -> Resp:
    c = Client(op.client.base, op.label) if fresh else op.client
    r = c.post("/platform/auth/login", {"email": op.email, "password": op.password, "totp_code": op.totp})
    if fresh and r.status == 204:
        op.client = c
    return r


def scenario_a(w: World) -> None:
    section("SCENARIO A: operator bootstrap, operator login, hospitals A and B, initial-administrator invitations")
    op1, op2 = w.ops[0], w.ops[1]
    r = w.panon.get("/platform/auth/me")
    check(
        "A.0", r.status == 401 and r.json == UNIFORM_401, "no cookie: /platform/auth/me is the generic 401", r.text[:80]
    )
    for op in w.ops:
        operator_activate(w, op)
    # login
    r = w.panon.post(
        "/platform/auth/login", {"email": op1.email, "password": "wrong-" + op1.password, "totp_code": "123456"}
    )
    wrong_pw = r
    r2 = w.panon.post(
        "/platform/auth/login",
        {"email": "nobody." + RUN + "@" + SYNTH, "password": new_password(), "totp_code": "123456"},
    )
    check(
        "A.8",
        wrong_pw.status == 401 and r2.status == 401 and wrong_pw.json == r2.json == UNIFORM_401,
        "operator login: wrong password and unknown e-mail give the identical 401 body",
        f"{wrong_pw.status}/{r2.status}",
    )
    r = w.panon.post("/platform/auth/login", {"email": op1.email, "password": op1.password})
    check(
        "A.9",
        r.status == 422,
        "operator login without a totp_code field is refused (422): there is no password-only path",
        str(r.status),
    )
    echoed = r.status == 422 and isinstance(r.json, dict) and "input" in r.text and op1.password in r.text
    if echoed:
        out(
            "FINDING  [A.9f] the platform app's 422 for a malformed request ECHOES the request body (`input`), including the caller's password; the tenant app's token/login routes do not (NoEchoRoute)"
        )
        finding(
            "A.9f",
            "low",
            "Platform app 422 echoes the request body, including password, activation code and TOTP code",
            "POST /platform/auth/login {email, password} (totp_code omitted)",
            "422 body contains `input` = the whole request body with the password",
            "no echo of caller-supplied secrets (as the tenant routes after WP4: clinical/route_classes.py NoEchoRoute, not applied to clinical/platform_endpoints.py)",
        )
    else:
        check("A.9f", True, "the platform 422 for a malformed login does not echo the request body")
    r = operator_login(op1)
    ok_c, why = cookie_attrs_ok(r, "__Host-platform_session")
    check(
        "A.10",
        r.status == 204 and ok_c,
        "operator login with password + authenticator code: 204 + cookie",
        f"{r.status} {why}",
    )
    r = operator_login(op2)
    check("A.11", r.status == 204, "second custodian logs in", str(r.status))
    r = op1.client.get("/platform/operators")
    emails = sorted(o["email"] for o in (r.json or []))
    check(
        "A.12",
        r.status == 200
        and emails == sorted([op1.email, op2.email])
        and all(o["status"] == "active" for o in r.json)
        and not any(k in json.dumps(r.json) for k in ("password_hash", "totp_secret", "backup")),
        "GET /platform/operators: exactly the two custodians, both active, no credential field",
        r.text[:150],
    )

    def register(org: Org, op: Operator, extra: Optional[Dict[str, Any]] = None) -> Optional[Resp]:
        body = {
            "name": org.name,
            "org_code": org.code,
            "address_line1": "1 Synthetic Road",
            "city": "Syntheticville",
            "country": "ZZ",
            "phone": "+00 000 0000",
            "general_email": f"office.{org.key.lower()}.{RUN}@{SYNTH}",
            "external_reference": f"SYNTHETIC-{org.key}-{RUN}",
            "authorised_contact": {
                "name": f"Synthetic Contact {org.key}",
                "email": f"contact.{org.key.lower()}.{RUN}@{SYNTH}",
                "phone": "+00 000 0001",
            },
            "deployment": {"label": "wp6b scratch stack", "notes": "synthetic; not a hospital"},
        }
        body.update(extra or {})
        r = op.client.post("/platform/organisations", body)
        if r.status == 201:
            org.org_id = r.json["org_id"]
            org.updated_at = r.json["updated_at"]
        return r

    A = w.org("A", f"Synthetic Hospital A (WP6b {RUN})", f"wp6b-a-{RUN}")
    B = w.org("B", f"Synthetic Hospital B (WP6b {RUN})", f"wp6b-b-{RUN}")
    r = register(A, op1)
    check(
        "A.13",
        r.status == 201
        and r.json["status"] == "pending"
        and r.json["created_by_operator_email"] == op1.email
        and r.json["registration_channel"] == "platform_operator",
        "operator 1 registers Hospital A: 201, status pending, created_by_operator_email = operator 1",
        f"{r.status} {r.text[:120]}",
    )
    r = register(w.org("DUP", A.name, f"wp6b-dup-{RUN}"), op2)
    check(
        "A.14",
        r.status == 409 and r.detail() == "organisation_name_in_use",
        "a second registration with Hospital A's name is refused: 409 organisation_name_in_use",
        f"{r.status} {r.detail()}",
    )
    del w.orgs["DUP"]
    r = register(B, op2)
    check(
        "A.15",
        r.status == 201 and r.json["created_by_operator_email"] == op2.email,
        "operator 2 registers Hospital B",
        f"{r.status}",
    )
    r = op1.client.get(f"/platform/organisations/{A.org_id}")
    check(
        "A.16",
        r.status == 200
        and r.json["name"] == A.name
        and r.json["authorised_contact"]["name"].startswith("Synthetic")
        and r.json["initial_administrator_invitation"] is None,
        "GET /platform/organisations/{A}: the profile as registered, no invitation yet",
        r.text[:120],
    )
    r = op1.client.get("/platform/organisations?q=" + urllib.parse.quote(f"WP6b {RUN}"))
    check(
        "A.17",
        r.status == 200
        and sorted(i["name"] for i in r.json["items"]) == sorted([A.name, B.name])
        and not any(k in r.text for k in ("patient", "users", "staff")),
        "GET /platform/organisations?q=: lists both hospitals, no staff or patient field",
        f"{r.status}",
    )

    # invitations (step-up)
    def invite(org: Org, op: Operator, email: str) -> Resp:
        return op.client.post(
            f"/platform/organisations/{org.org_id}/initial-administrator-invitations",
            {"email": email, "expires_in_hours": 72, "totp_code": op.totp()},
        )

    admin_a = Person(A, "admin", email_for(A, "admin"), ["Administrator"], w.tenant_url)
    admin_b = Person(B, "admin", email_for(B, "admin"), ["Administrator"], w.tenant_url)
    A.people["admin"], B.people["admin"] = admin_a, admin_b
    r = op1.client.post(
        f"/platform/organisations/{A.org_id}/initial-administrator-invitations",
        {"email": admin_a.email, "expires_in_hours": 72},
    )
    check(
        "A.18",
        r.status == 422,
        "initial-administrator invitation without a fresh authenticator code is refused (422, no step-up field)",
        str(r.status),
    )
    r = op1.client.post(
        f"/platform/organisations/{A.org_id}/initial-administrator-invitations",
        {"email": admin_a.email, "expires_in_hours": 72, "totp_code": "000000"},
    )
    check(
        "A.19",
        r.status == 403 and r.detail() == "step_up_failed",
        "a wrong authenticator code is 403 step_up_failed",
        f"{r.status} {r.detail()}",
    )
    r = invite(A, op1, admin_a.email)
    check(
        "A.20",
        r.status == 201 and len(r.json.get("activation_token", "")) == 43,
        "operator 1 invites Hospital A's initial administrator: 201, a 43-character one-time token",
        f"{r.status}",
    )
    admin_a.token = reg(r.json["activation_token"]) if r.status == 201 else None
    r = invite(B, op2, admin_b.email)
    check("A.21", r.status == 201, "operator 2 invites Hospital B's initial administrator", str(r.status))
    admin_b.token = reg(r.json["activation_token"]) if r.status == 201 else None
    r = op1.client.get(f"/platform/organisations/{B.org_id}/initial-administrator-invitations")
    check(
        "A.22",
        r.status == 200
        and len(r.json) == 1
        and "activation_token" not in r.text
        and "token_hash" not in r.text
        and r.json[0]["created_by_operator_email"] == op2.email,
        "listing B's invitations (as operator 1) shows who created it and never a token or hash",
        r.text[:150],
    )
    # audit
    r = op1.client.get("/platform/audit?limit=200")
    actions = {(i["action"], i["org_id"]) for i in r.json["items"]} if r.status == 200 else set()
    names_ok = (
        {i["operator_email"] for i in r.json["items"] if i["action"] == "organisation_registered"}
        == {op1.email, op2.email}
        if r.status == 200
        else False
    )
    check(
        "A.23",
        r.status == 200
        and ("organisation_registered", A.org_id) in actions
        and ("organisation_registered", B.org_id) in actions
        and ("initial_administrator_invited", A.org_id) in actions
        and names_ok,
        "GET /platform/audit: organisation_registered and initial_administrator_invited rows, each naming the operator",
        f"{r.status}",
    )
    leaked = [s for s in SECRETS if len(s) > 20 and s in r.text]
    check(
        "A.24",
        not leaked,
        "the platform audit trail carries no token, code, password or secret",
        f"{len(leaked)} secret values found",
    )
    rows = psql(
        "select actor_role||'/'||(user_id is not null)::text||'/'||coalesce(details->>'actor_kind','') from audit_log where action in ('organisation_registered','initial_administrator_invited') order by log_id"
    )
    check(
        "A.25",
        set(rows.splitlines()) == {"PlatformOperator/true/platform_operator"},
        "database check: those audit rows have actor_role PlatformOperator, a real user_id, details.actor_kind platform_operator",
        rows.replace("\n", " "),
    )
    # separation of planes
    r = op1.client.get("/admin/users")
    check(
        "A.26", r.status == 404, "the platform service serves no tenant route (GET /admin/users -> 404)", str(r.status)
    )
    t = Client(w.tenant_url, "op1-cookie-on-tenant")
    t.jar["clinical_session"] = op1.client.jar.get("__Host-platform_session", "")
    r = t.get("/auth/me")
    check(
        "A.27",
        r.status == 401 and r.json == UNIFORM_401,
        "an operator session token presented as a tenant session is the generic 401",
        str(r.status),
    )
    p = Client(w.platform_url, "tenant-cookie-on-platform")
    p.jar["__Host-platform_session"] = reg(secrets_token())
    r = p.get("/platform/auth/me")
    check(
        "A.28",
        r.status == 401 and r.json == UNIFORM_401,
        "a random/foreign token as the platform cookie is the generic 401",
        str(r.status),
    )
    # database-level: the platform role holds no tenant privilege
    probes = {
        "patients": "select count(*) from patients",
        "users": "select count(*) from users",
        "sessions": "select count(*) from sessions",
        "role_assignments": "select count(*) from role_assignments",
        "reports": "select count(*) from reports",
        "bind_tenant_by_hash": "select bind_tenant_by_hash('\\x00'::bytea)",
    }
    denied = []
    for name, sql in probes.items():
        try:
            psql(sql, who="clinical_platform")
            denied.append(f"{name}: ALLOWED")
        except RuntimeError as exc:
            if "permission denied" not in str(exc) and "does not exist" not in str(exc):
                denied.append(f"{name}: {exc}")
    check(
        "A.29",
        not denied,
        "database check as clinical_platform: SELECT on patients, users, sessions, role_assignments, reports and EXECUTE on bind_tenant_by_hash are refused (42501)",
        "; ".join(denied),
    )


def secrets_token() -> str:
    return _secrets.token_urlsafe(32)


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO B: Hospital A's invitation is inspected          SCENARIO C: the administrator activates
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def user_count(org: Org) -> int:
    return int(psql(f"select count(*) from users where org_id = '{org.org_id}'"))


def org_status(w: World, org: Org) -> str:
    r = w.ops[0].client.get(f"/platform/organisations/{org.org_id}")
    return (r.json or {}).get("status", f"http {r.status}")


def scenario_b(w: World) -> None:
    section("SCENARIO B: the invitation of Hospital A's administrator is inspected")
    A = w.orgs["A"]
    admin = A.people["admin"]
    r = w.anon.post("/auth/activate/inspect", {"token": admin.token})
    keys = sorted((r.json or {}).keys())
    check(
        "B.1",
        r.status == 200
        and r.json["org_name"] == A.name
        and r.json["email"] == admin.email
        and r.json["purpose"] == "initial_administrator"
        and r.json["roles"] == ["Administrator"],
        "inspect: organisation name, the invited e-mail, purpose initial_administrator, roles [Administrator]",
        f"{r.status} keys={keys}",
    )
    check(
        "B.2",
        "org_id" not in r.json and "invitation_id" not in r.json and "token" not in r.text,
        "inspect reveals no organisation id, no invitation id and no token",
        f"keys={keys}",
    )
    check(
        "B.3",
        r.headers.get("cache-control") == "no-store",
        "inspect response carries Cache-Control: no-store",
        str(r.headers.get("cache-control")),
    )
    bad1 = w.anon.post("/auth/activate/inspect", {"token": secrets_token()})
    bad2 = w.anon.post("/auth/activate/inspect", {"token": "not-a-token"})
    bad3 = w.anon.post("/auth/activate/inspect", {"token": "x" * 43})
    same = bad1.status == bad2.status == bad3.status == 400 and bad1.raw == bad2.raw == bad3.raw
    check(
        "B.4",
        same and bad1.json == {"detail": "invalid_or_expired_invitation"},
        "an unknown, a malformed and a wrongly shaped token give the byte-identical 400 invalid_or_expired_invitation",
        f"{bad1.status}/{bad2.status}/{bad3.status} {bad1.text}",
    )
    r = w.ops[0].client.get(f"/platform/organisations/{A.org_id}/initial-administrator-invitations")
    check(
        "B.5",
        r.status == 200
        and r.json[0]["status"] == "pending"
        and r.json[0]["state"] == "pending"
        and r.json[0]["proposed_roles"] == ["Administrator"],
        "operator view of the same invitation: pending, proposed role Administrator",
        r.text[:140],
    )


def op1_email_absent(w: World, text: str) -> bool:
    return not any(op.email in text for op in w.ops)


def scenario_c(w: World) -> None:
    section("SCENARIO C: the administrator activates (weak password refused, success), MFA enrolled, session, gates")
    A = w.orgs["A"]
    admin = A.people["admin"]
    c = admin.client
    before = user_count(A)
    r = c.post(
        "/auth/activate/begin", {"token": admin.token, "password": "password1234", "full_name": "Synthetic Admin A"}
    )
    check(
        "C.1",
        r.status == 422 and r.detail() == "password_policy_refused" and bool((r.json or {}).get("message")),
        "activate/begin with a weak password: 422 password_policy_refused (+ message naming the rule)",
        f"{r.status} {r.text[:120]}",
    )
    local = admin.email.split("@")[0]
    r = c.post("/auth/activate/begin", {"token": admin.token, "password": local, "full_name": "Synthetic Admin A"})
    check(
        "C.2",
        r.status == 422 and r.detail() == "password_policy_refused",
        "a password equal to the e-mail's local part (14 characters) is refused: the AUTH-14 identity rule (equality after normalisation, not containment)",
        f"{r.status} {r.text[:100]}",
    )
    r = c.post("/auth/activate/begin", {"token": admin.token, "password": A.name, "full_name": "Synthetic Admin A"})
    check(
        "C.2b",
        r.status == 422 and r.detail() == "password_policy_refused",
        "a password equal to the organisation's name is refused",
        f"{r.status}",
    )
    r = c.post(
        "/auth/activate/begin", {"token": admin.token, "password": admin.password, "full_name": "Synthetic Admin A"}
    )
    ok = r.status == 200 and len(r.json.get("backup_codes", [])) == 8 and r.json.get("org_name") == A.name
    check(
        "C.3",
        ok,
        "activate/begin with a strong password: 200, secret + provisioning URI + 8 backup codes + sealed ticket",
        f"{r.status}",
    )
    check(
        "C.3b", r.headers.get("cache-control") == "no-store", "the secret-bearing response is Cache-Control: no-store"
    )
    admin.secret = reg(r.json["secret"])
    ticket = reg(r.json["ticket"])
    for b in r.json["backup_codes"]:
        reg(b)
    check(
        "C.4",
        user_count(A) == before,
        "database check: activate/begin stored nothing (no user row yet)",
        f"users {before} -> {user_count(A)}",
    )
    r = c.post(
        "/auth/activate/complete",
        {
            "token": admin.token,
            "password": admin.password,
            "full_name": "Synthetic Admin A",
            "ticket": ticket,
            "totp_code": "000000",
        },
    )
    check(
        "C.5",
        r.status == 400 and r.detail() == "invalid_or_expired_invitation" and user_count(A) == before,
        "a wrong first authenticator code: the one generic 400, still no user row",
        f"{r.status} {r.detail()}",
    )
    r = c.post(
        "/auth/activate/complete",
        {
            "token": admin.token,
            "password": admin.password,
            "full_name": "Synthetic Admin A",
            "ticket": ticket,
            "totp_code": admin.totp,
        },
    )
    ok_c, why = cookie_attrs_ok(r, "clinical_session")
    check(
        "C.6",
        r.status == 204 and ok_c and r.headers.get("cache-control") == "no-store",
        "activate/complete: 204 + clinical_session cookie (HttpOnly, Secure, SameSite=Strict, Path=/), no-store",
        f"{r.status} {why}",
    )
    row = psql(
        f"select u.password_reset_required, u.totp_secret is not null, u.disabled, (select string_agg(role, ',') from role_assignments ra where ra.user_id = u.user_id and ra.revoked_at is null), "
        f"(select count(*) from totp_backup_codes b where b.user_id = u.user_id) from users u where u.org_id = '{A.org_id}'"
    )
    check(
        "C.7",
        row == "f|t|f|Administrator|8",
        "database check: one user, password_reset_required false, factor enrolled, role Administrator (from the invitation), 8 backup-code hashes",
        row,
    )
    admin.user_id = psql(f"select user_id from users where org_id = '{A.org_id}'")
    check(
        "C.8",
        org_status(w, A) == "active",
        "the initial administrator's activation flipped Hospital A from pending to active (operator view)",
        org_status(w, A),
    )
    for step, path, body in (
        ("inspect", "/auth/activate/inspect", {"token": admin.token}),
        ("begin", "/auth/activate/begin", {"token": admin.token, "password": admin.password}),
    ):
        r = w.anon.post(path, body)
        check(
            f"C.9{step[0]}",
            r.status == 400 and r.detail() == "invalid_or_expired_invitation",
            f"replaying the token at activate/{step} after use: 400 generic",
            f"{r.status}",
        )
    r = whoami(admin)
    check(
        "C.10",
        r.status == 200 and r.json == {"user_id": admin.user_id, "org_id": A.org_id},
        "the activation session works: GET /auth/me answers with the session's own user_id and org_id",
        r.text[:120],
    )
    r = admin.client.get(f"/admin/users/{admin.user_id}")
    check(
        "C.10b",
        r.status == 200
        and "Administrator" in json.dumps(r.json)
        and r.json.get("mfa_enrolled") is True
        and "totp_secret" not in r.text
        and "password_hash" not in r.text,
        "GET /admin/users/{id}: role Administrator, mfa_enrolled true, no credential field",
        r.text[:160],
    )
    r = admin.client.get("/admin/organisation")
    check(
        "C.11",
        r.status == 200
        and r.json["name"] == A.name
        and r.json["org_code"] == A.code
        and r.json["status"] == "active"
        and "deployment" not in r.text
        and "created_by" not in r.text
        and op1_email_absent(w, r.text),
        "GET /admin/organisation: the profile (name, org_code, status active), no deployment metadata, no operator identity or e-mail",
        r.text[:160],
    )
    # login: MFA respected
    fresh = Client(w.tenant_url, "A.admin-login")
    r = tenant_login(admin, client=fresh, password="wrong-" + admin.password)
    wrong = r
    expect_uniform_401("C.12", "login with a wrong password: the uniform 401", wrong)
    r = tenant_login(admin, client=Client(w.tenant_url, "A.admin-nocode"), with_code=False)
    expect_uniform_401(
        "C.13",
        "login with the right password and NO authenticator code: the uniform 401 (MFA required, nothing leaked)",
        r,
    )
    r = tenant_login(admin, client=Client(w.tenant_url, "A.admin-badcode"), code="000000")
    check(
        "C.14",
        r.status == 401 and r.raw == wrong.raw,
        "login with the right password and a wrong code: the byte-identical uniform 401",
        f"{r.status}",
    )
    r = tenant_login(admin, client=fresh)
    ok_c, why = cookie_attrs_ok(r, "clinical_session")
    check(
        "C.15", r.status == 204 and ok_c, "login with password + authenticator code: 204 + cookie", f"{r.status} {why}"
    )
    admin.client = fresh


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO D: the administrator invites staff; staff activate; roles assigned and removed; deactivation and reactivation
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

BASIS = "Synthetic basis: board-certified (fictional) clinical geneticist, licence SYN-0001"


def invite_staff(
    admin: Person,
    person: Person,
    *,
    with_code: Optional[bool] = None,
    basis: Optional[str] = None,
    expires: Optional[int] = None,
) -> Resp:
    body: Dict[str, Any] = {"email": person.email, "roles": person.roles}
    if expires:
        body["expires_in_hours"] = expires
    if "Approver" in person.roles:
        body["approver_basis"] = basis or BASIS
        if with_code is not False:
            body["totp_code"] = admin.totp()
    r = admin.client.post("/admin/invitations", body)
    if r.status == 201:
        person.token = reg(r.json["activation_token"])
    return r


def staff_person(w: World, org: Org, label: str, roles: List[str]) -> Person:
    p = Person(org, label, email_for(org, label), roles, w.tenant_url)
    org.people[label] = p
    return p


def user_id_of(person: Person) -> str:
    return psql(f"select user_id from users where org_id = '{person.org.org_id}' and email = '{person.email}'")


def enc(role: str) -> str:
    return urllib.parse.quote(role)


def scenario_d(w: World) -> None:
    section(
        "SCENARIO D: administrator invites staff (Interpreter, Approver with step-up, Auditor, ...), they activate, roles, deactivation"
    )
    A = w.orgs["A"]
    admin = A.people["admin"]
    ad = admin.client
    plan = [
        ("interp", ["Interpreter"]),
        ("appr", ["Approver"]),
        ("aud", ["Auditor"]),
        ("orderer", ["Orderer"]),
        ("lab", ["Lab technician"]),
        ("both", ["Interpreter", "Approver"]),
        ("locker", ["Interpreter"]),
    ]
    people = {label: staff_person(w, A, label, roles) for label, roles in plan}
    r = invite_staff(admin, people["interp"])
    check(
        "D.1",
        r.status == 201
        and r.json["purpose"] == "staff_member"
        and r.json["roles"] == ["Interpreter"]
        and len(r.json["activation_token"]) == 43
        and r.headers.get("cache-control") == "no-store",
        "invite an Interpreter: 201, purpose staff_member, roles from the request, one-time token, no-store",
        f"{r.status}",
    )
    r = ad.post("/admin/invitations", {"email": people["appr"].email, "roles": ["Approver"], "approver_basis": BASIS})
    check(
        "D.2",
        r.status == 403 and r.detail() == "step_up_failed",
        "invite an Approver WITHOUT the administrator's fresh authenticator code: 403 step_up_failed (D5)",
        f"{r.status} {r.detail()}",
    )
    r = ad.post("/admin/invitations", {"email": people["appr"].email, "roles": ["Approver"], "totp_code": "000000"})
    check(
        "D.3",
        r.status in (403, 422),
        "invite an Approver with no basis and a wrong code: refused",
        f"{r.status} {r.detail()}",
    )
    r = invite_staff(admin, people["appr"])
    check(
        "D.4",
        r.status == 201 and r.json["roles"] == ["Approver"],
        "invite an Approver with a basis and a fresh code: 201",
        f"{r.status} {r.detail()}",
    )
    for label in ("aud", "orderer", "lab", "locker"):
        r = invite_staff(admin, people[label])
        check(f"D.5.{label}", r.status == 201, f"invite {people[label].roles[0]}", str(r.status))
    r = invite_staff(admin, people["both"])
    check(
        "D.5.both",
        r.status == 201 and sorted(r.json["roles"]) == ["Approver", "Interpreter"],
        "invite one person with Interpreter AND Approver (Approver part confirmed by a fresh code)",
        f"{r.status}",
    )
    r = invite_staff(admin, Person(A, "dup", people["interp"].email, ["Orderer"], w.tenant_url))
    check(
        "D.6",
        r.status == 409 and r.detail() == "invitation_already_pending",
        "a second pending invitation for the same e-mail is refused: 409 invitation_already_pending",
        f"{r.status} {r.detail()}",
    )
    r = invite_staff(admin, Person(A, "sys", email_for(A, "sys"), ["System"], w.tenant_url))
    check(
        "D.7",
        r.status in (400, 422) and r.status != 201,
        "an invitation carrying the System role is refused",
        f"{r.status} {r.detail()}",
    )
    r = ad.post("/admin/invitations", {"email": admin.email, "roles": ["Orderer"]})
    check(
        "D.8",
        r.status == 409 and r.detail() == "user_email_in_use",
        "inviting an address that is already a user of the organisation: 409 user_email_in_use",
        f"{r.status} {r.detail()}",
    )
    r = ad.get("/admin/invitations?status=pending&limit=50")
    items = (r.json or {}).get("items", [])
    check(
        "D.9",
        r.status == 200
        and len(items) == 7
        and not any(k in r.text for k in ("activation_token", "token_hash", '"token"'))
        and r.json["total"] == 7,
        "GET /admin/invitations?status=pending: the 7 pending invitations, never a token or hash",
        f"{r.status} total={(r.json or {}).get('total')}",
    )
    r = ad.get("/admin/staff?limit=50")
    kinds = sorted({(i["kind"], i["state"]) for i in (r.json or {}).get("items", [])})
    check(
        "D.10",
        r.status == 200 and ("invitation", "invited") in kinds and ("user", "active") in kinds,
        "GET /admin/staff: one directory with invited people and the active administrator",
        str(kinds),
    )
    # activation
    for label, person in people.items():
        ok = activate_person(w, person, person.token)
        check(f"D.11.{label}", ok, f"{label} ({'+'.join(person.roles)}) activates: inspect, begin, complete -> session")
        person.user_id = user_id_of(person)
    for label, person in people.items():
        r = ad.get(f"/admin/users/{person.user_id}")
        held = sorted(
            x for x in re.findall(r'"(Interpreter|Approver|Auditor|Orderer|Lab technician|Administrator)"', r.text)
        )
        check(
            f"D.12.{label}",
            r.status == 200 and sorted(set(held)) == sorted(person.roles),
            f"{label}: the roles on the account are exactly the invited roles (taken from the invitation row)",
            f"{r.status} {sorted(set(held))}",
        )
    rows = psql(
        f"select role, count(*) from role_assignments where org_id='{A.org_id}' and revoked_at is null group by 1 order by 1"
    )
    check(
        "D.13",
        rows == "Administrator|1\nApprover|2\nAuditor|1\nInterpreter|3\nLab technician|1\nOrderer|1",
        "database check: active role assignments by role",
        rows.replace("\n", "; "),
    )
    r = ad.get("/admin/staff?state=active&limit=50")
    check(
        "D.14",
        r.status == 200 and (r.json or {}).get("total") == 8 and all(i["kind"] == "user" for i in r.json["items"]),
        "GET /admin/staff?state=active: 8 users (administrator + 7 staff), no invitation rows left",
        f"{r.status} total={(r.json or {}).get('total')}",
    )
    # a staff member's own session is limited to their own role
    r = people["interp"].client.get("/admin/users")
    check(
        "D.15",
        r.status == 403 and r.json == {"detail": "Not permitted."},
        "an Interpreter session on an Administrator route: 403 Not permitted.",
        f"{r.status}",
    )
    # role assignment and removal
    interp = people["interp"]
    r = ad.post(f"/admin/users/{interp.user_id}/roles", {"role": "Lab technician"})
    check(
        "D.16",
        r.status == 201 and "assignment_id" in r.json,
        "administrator assigns Lab technician to the Interpreter: 201",
        f"{r.status} {r.text[:80]}",
    )
    r = ad.get(f"/admin/users/{interp.user_id}")
    check("D.17", "Lab technician" in r.text and "Interpreter" in r.text, "the account now holds both roles", "")
    r = ad.delete(f"/admin/users/{interp.user_id}/roles/{enc('Lab technician')}")
    check(
        "D.18",
        r.status == 200 and r.json.get("revoked") == 1,
        "administrator removes the role again: 200 {revoked: 1}",
        f"{r.status} {r.text[:60]}",
    )
    r = ad.get(f"/admin/users/{interp.user_id}")
    check("D.19", "Lab technician" not in r.text, "the role is gone from the account", "")
    r = ad.post(f"/admin/users/{interp.user_id}/roles", {"role": "Approver", "basis": BASIS})
    check(
        "D.20",
        r.status == 403 and r.detail() == "step_up_failed",
        "granting Approver without a fresh authenticator code: 403 step_up_failed",
        f"{r.status} {r.detail()}",
    )
    r = ad.post(f"/admin/users/{interp.user_id}/roles", {"role": "System"})
    check(
        "D.21",
        r.status in (400, 403, 422),
        "assigning the machine role System through the API is refused",
        f"{r.status}",
    )
    # deactivation and reactivation
    aud = people["aud"]
    before = whoami(aud)
    r = ad.post(f"/admin/users/{aud.user_id}/disabled", {"disabled": True})
    check("D.22", before.status == 200 and r.status == 204, "administrator deactivates the Auditor: 204", f"{r.status}")
    r = whoami(aud)
    check(
        "D.23",
        r.status == 401 and r.json == UNIFORM_401,
        "the Auditor's existing session is refused IMMEDIATELY (uniform 401)",
        f"{r.status}",
    )
    r = tenant_login(aud, client=Client(w.tenant_url, "A.aud-login"))
    unknown = w.anon.post(
        "/auth/login", {"email": f"nobody.{RUN}@{SYNTH}", "password": new_password(), "totp_code": "123456"}
    )
    check(
        "D.24",
        r.status == 401 and r.raw == unknown.raw,
        "a deactivated user's login (right password, right code) is the byte-identical uniform 401 an unknown address gets",
        f"{r.status}",
    )
    r = ad.post(f"/admin/users/{aud.user_id}/disabled", {"disabled": False})
    check("D.25", r.status == 204, "administrator reactivates the Auditor: 204", f"{r.status}")
    r = whoami(aud)
    check("D.26", r.status == 401, "reactivation does not revive the old session", f"{r.status}")
    fresh = Client(w.tenant_url, "A.aud")
    r = tenant_login(aud, client=fresh)
    ok_login = r.status == 204
    check("D.27", ok_login, "the reactivated Auditor logs in again (new session)", f"{r.status}")
    if ok_login:
        aud.client = fresh
    # D6: last administrator
    r = ad.post(f"/admin/users/{admin.user_id}/disabled", {"disabled": True})
    check(
        "D.28",
        r.status == 409 and r.detail() == "last_administrator",
        "an administrator cannot deactivate the last active Administrator (themselves): 409 last_administrator (D6)",
        f"{r.status} {r.detail()}",
    )
    r = ad.delete(f"/admin/users/{admin.user_id}/roles/Administrator", {"totp_code": admin.totp()})
    check(
        "D.29",
        r.status == 409 and r.detail() == "last_administrator",
        "an administrator cannot strip the Administrator role from the last Administrator: 409 last_administrator",
        f"{r.status} {r.detail()}",
    )
    r = ad.delete(f"/admin/users/{admin.user_id}/roles/Administrator", {})
    check(
        "D.30",
        r.status in (403, 409),
        "revoking Administrator without a fresh code is refused (403 step_up_failed, or 409 when the rule fires first)",
        f"{r.status} {r.detail()}",
    )
    # identity, password-reset invitation (D5)
    lab = people["lab"]
    r = ad.patch(
        f"/admin/users/{lab.user_id}",
        {"full_name": "Synthetic Lab Person", "registration_number": "SYN-LAB-1", "hospital": A.name},
    )
    check(
        "D.31",
        r.status == 204,
        "administrator records the printed identity of a staff member: PATCH /admin/users/{id} -> 204",
        f"{r.status}",
    )
    r = ad.post(f"/admin/users/{lab.user_id}/password-reset-invitation", {})
    check(
        "D.32",
        r.status in (403, 422),
        "a password-reset invitation without a fresh code is refused (D5)",
        f"{r.status} {r.detail()}",
    )
    r = ad.post(f"/admin/users/{lab.user_id}/password-reset-invitation", {"totp_code": admin.totp()})
    check(
        "D.33",
        r.status == 201
        and r.json["purpose"] == "password_reset"
        and len(r.json["activation_token"]) == 43
        and r.headers.get("cache-control") == "no-store",
        "password-reset invitation (fresh code): 201, purpose password_reset, one-time token, no-store",
        f"{r.status} {r.detail()}",
    )
    rtoken = reg(r.json["activation_token"]) if r.status == 201 else ""
    r = w.anon.post("/auth/activate/inspect", {"token": rtoken})
    check(
        "D.34",
        r.status == 200 and r.json["purpose"] == "password_reset",
        "inspect names the purpose password_reset",
        f"{r.status}",
    )
    r = w.anon.post("/auth/password-reset/complete", {"token": rtoken, "new_password": "password1234"})
    check(
        "D.35",
        r.status == 422 and r.detail() == "password_policy_refused",
        "the new password goes through the AUTH-14 policy (weak -> 422)",
        f"{r.status} {r.detail()}",
    )
    old_password = lab.password
    lab.password = new_password()
    r = w.anon.post("/auth/password-reset/complete", {"token": rtoken, "new_password": lab.password})
    check(
        "D.36",
        r.status == 204 and "set-cookie" not in r.headers and r.headers.get("cache-control") == "no-store",
        "password reset completes: 204, NO session opened, no-store",
        f"{r.status}",
    )
    r = whoami(lab)
    check("D.37", r.status == 401, "the person's old session ended with the reset", f"{r.status}")
    r = tenant_login(lab, password=old_password, client=Client(w.tenant_url, "A.lab-old"))
    check("D.38", r.status == 401, "the old password no longer works", f"{r.status}")
    fresh = Client(w.tenant_url, "A.lab")
    r = tenant_login(lab, client=fresh)
    check("D.39", r.status == 204, "the new password plus the UNCHANGED authenticator logs in", f"{r.status}")
    if r.status == 204:
        lab.client = fresh
    r = w.anon.post("/auth/password-reset/complete", {"token": rtoken, "new_password": new_password()})
    check(
        "D.40",
        r.status == 400 and r.detail() == "invalid_or_expired_invitation",
        "the reset token is single use (replay -> 400 generic)",
        f"{r.status}",
    )


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# invitation lifecycle: revocation, resend (rotation), expiry, replay, for staff invitations and for initial-administrator invitations
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_x(w: World) -> None:
    section("INVITATIONS: revoke, resend/rotate, expiry, replay (staff and initial-administrator invitations)")
    A = w.orgs["A"]
    admin = A.people["admin"]
    ad = admin.client
    # staff: revoke
    t1 = staff_person(w, A, "x-revoke", ["Orderer"])
    r = invite_staff(admin, t1)
    inv1 = r.json["invitation_id"]
    r = ad.post(f"/admin/invitations/{inv1}/revocation", {})
    check("X.1", r.status == 204, "administrator revokes a pending invitation: 204", f"{r.status}")
    r = w.anon.post("/auth/activate/inspect", {"token": t1.token})
    check(
        "X.2",
        r.status == 400 and r.detail() == "invalid_or_expired_invitation",
        "a revoked invitation's token: the generic 400",
        f"{r.status}",
    )
    r = ad.post(f"/admin/invitations/{inv1}/revocation", {})
    check(
        "X.3",
        r.status == 409 and r.detail() == "invitation_not_open",
        "revoking it again: 409 invitation_not_open",
        f"{r.status} {r.detail()}",
    )
    r = ad.post(f"/admin/invitations/{inv1}/resend", {})
    check(
        "X.4",
        r.status == 409 and r.detail() == "invitation_not_open",
        "resending a revoked invitation: 409 invitation_not_open",
        f"{r.status} {r.detail()}",
    )
    r = invite_staff(admin, t1)
    check(
        "X.5",
        r.status == 201,
        "after the revocation a NEW invitation for the same address can be issued",
        f"{r.status} {r.detail()}",
    )
    # staff: resend rotates
    old_token = t1.token
    inv2 = r.json["invitation_id"]
    r = ad.post(f"/admin/invitations/{inv2}/resend", {"expires_in_hours": 48})
    check(
        "X.6",
        r.status == 200 and r.json["activation_token"] != old_token and r.headers.get("cache-control") == "no-store",
        "resend: 200, a NEW token, no-store",
        f"{r.status}",
    )
    t1.token = reg(r.json["activation_token"])
    r = w.anon.post("/auth/activate/inspect", {"token": old_token})
    check("X.7", r.status == 400, "the token before the resend is dead at once", f"{r.status}")
    r = w.anon.post("/auth/activate/inspect", {"token": t1.token})
    check("X.8", r.status == 200, "the token after the resend inspects", f"{r.status}")
    rows = psql(f"select resend_count, status from staff_invitations where invitation_id = '{inv2}'")
    check("X.9", rows == "1|pending", "database check: resend_count 1, still pending", rows)
    # staff: expiry (SQL moves the expiry into the past because the minimum lifetime is one hour)
    out("NOTE  planting an expiry in the past with owner SQL (the shortest invitation lifetime is one hour)")
    try:
        psql(
            f"update staff_invitations set expires_at = now() - interval '2 minutes', last_sent_at = now() - interval '3 hours', created_at = now() - interval '3 hours' where invitation_id = '{inv2}'"
        )
        planted = True
    except RuntimeError as exc:
        planted = False
        out(f"NOTE  could not plant the expiry: {exc}")
    if planted:
        r = w.anon.post("/auth/activate/inspect", {"token": t1.token})
        check(
            "X.10",
            r.status == 400 and r.detail() == "invalid_or_expired_invitation",
            "an expired invitation's token: the generic 400 (same body as unknown)",
            f"{r.status}",
        )
        r = ad.get("/admin/invitations?status=expired&limit=50")
        check(
            "X.11",
            r.status == 200 and any(i["invitation_id"] == inv2 for i in r.json["items"]),
            "GET /admin/invitations?status=expired lists it (expiry is derived, not stored)",
            f"{r.status}",
        )
        r = ad.post(f"/admin/invitations/{inv2}/resend", {})
        check(
            "X.12",
            r.status in (200, 409),
            "resend of an expired invitation is answered (200 rotates it, or 409 invitation_not_open)",
            f"{r.status} {r.detail()}",
        )
        out(f"NOTE  resend of an EXPIRED staff invitation answered {r.status} {r.detail()}")
        if r.status == 200:
            t1.token = reg(r.json["activation_token"])
            r = w.anon.post("/auth/activate/inspect", {"token": t1.token})
            check(
                "X.12b", r.status == 200, "the rotated token of the formerly expired invitation inspects", f"{r.status}"
            )
    # initial-administrator invitations (operator side), on a THIRD hospital
    op1, op2 = w.ops
    N1 = w.org("N1", f"Synthetic Hospital N1 (WP6b {RUN})", f"wp6b-n1-{RUN}")
    r = op1.client.post("/platform/organisations", {"name": N1.name, "org_code": N1.code, "country": "ZZ"})
    N1.org_id = r.json["org_id"] if r.status == 201 else None
    check(
        "X.20",
        r.status == 201 and N1.org_id is not None,
        "register a third synthetic hospital for the invitation lifecycle (minimal profile: name only + code + country)",
        f"{r.status}",
    )
    adm = Person(N1, "admin", email_for(N1, "admin"), ["Administrator"], w.tenant_url)
    N1.people["admin"] = adm
    r = op1.client.post(
        f"/platform/organisations/{N1.org_id}/initial-administrator-invitations",
        {"email": adm.email, "totp_code": op1.totp()},
    )
    first = reg(r.json["activation_token"]) if r.status == 201 else ""
    inv = r.json.get("invitation_id")
    r = op1.client.post(
        f"/platform/organisations/{N1.org_id}/initial-administrator-invitations",
        {"email": adm.email, "totp_code": op1.totp()},
    )
    check(
        "X.21",
        r.status == 409 and r.detail() == "invitation_already_pending",
        "a second pending initial-administrator invitation for the same e-mail: 409 invitation_already_pending",
        f"{r.status} {r.detail()}",
    )
    r = op1.client.post(f"/platform/organisations/{N1.org_id}/initial-administrator-invitations/{inv}/revocation", {})
    check("X.22", r.status == 204, "operator revokes it: 204", f"{r.status}")
    r = w.anon.post("/auth/activate/inspect", {"token": first})
    check("X.23", r.status == 400, "the revoked token: the generic 400", f"{r.status}")
    r = op1.client.post(f"/platform/organisations/{N1.org_id}/initial-administrator-invitations/{inv}/revocation", {})
    check(
        "X.24",
        r.status == 409 and r.detail() == "invitation_not_open",
        "revoking again: 409 invitation_not_open",
        f"{r.status} {r.detail()}",
    )
    r = op1.client.post(
        f"/platform/organisations/{N1.org_id}/initial-administrator-invitations",
        {"email": adm.email, "totp_code": op1.totp()},
    )
    inv_b = r.json.get("invitation_id")
    tok_b = reg(r.json["activation_token"]) if r.status == 201 else ""
    check("X.25", r.status == 201, "a fresh invitation after the revocation: 201", f"{r.status} {r.detail()}")
    r = op1.client.post(
        f"/platform/organisations/{N1.org_id}/initial-administrator-invitations/{inv_b}/resend",
        {"expires_in_hours": 24, "totp_code": op1.totp()},
    )
    tok_c = reg(r.json["activation_token"]) if r.status == 200 else ""
    check(
        "X.26",
        r.status == 200 and tok_c and tok_c != tok_b,
        "operator resends (rotation, fresh code): 200 and a new token",
        f"{r.status} {r.detail()}",
    )
    r = w.anon.post("/auth/activate/inspect", {"token": tok_b})
    check("X.27", r.status == 400, "the pre-rotation token is dead", f"{r.status}")
    # expiry of an initial-administrator invitation
    try:
        psql(
            f"update staff_invitations set expires_at = now() - interval '2 minutes', last_sent_at = now() - interval '3 hours', created_at = now() - interval '3 hours' where invitation_id = '{inv_b}'"
        )
        r = w.anon.post("/auth/activate/inspect", {"token": tok_c})
        check(
            "X.28",
            r.status == 400 and r.detail() == "invalid_or_expired_invitation",
            "expired initial-administrator invitation: the generic 400",
            f"{r.status}",
        )
        r = op1.client.get(f"/platform/organisations/{N1.org_id}/initial-administrator-invitations")
        check(
            "X.29",
            r.status == 200 and any(i["invitation_id"] == inv_b and i["state"] == "expired" for i in r.json),
            "operator listing shows state=expired for it",
            r.text[:100],
        )
    except RuntimeError as exc:
        check("X.28", False, "could not plant an expiry", str(exc))
    # a final invitation for N1, activated (used later by the multi-organisation login cases)
    r = op1.client.post(
        f"/platform/organisations/{N1.org_id}/initial-administrator-invitations",
        {"email": adm.email, "totp_code": op1.totp()},
    )
    check(
        "X.30",
        r.status in (201, 409),
        "after the expiry a new invitation is issued (or the expired one still blocks it: 409)",
        f"{r.status} {r.detail()}",
    )
    if r.status == 201:
        adm.token = reg(r.json["activation_token"])
        w.shared_n1 = True
    else:
        w.shared_n1 = False
        finding(
            "X.30",
            "medium",
            "An EXPIRED initial-administrator invitation blocks a new invitation for the same address (409) and cannot be resent",
            "POST /platform/organisations/{org}/initial-administrator-invitations after expires_at passed",
            f"{r.status} {r.detail()}",
            "a new invitation (the partial unique index should count only unexpired pending rows) or a documented resend",
        )


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SETUP of the clinical worlds: Hospital B's administrator and staff, the test catalogue, patients / consents / orders / samples
# through the REAL clinical API in both hospitals, and (owner SQL, because no HTTP route can create them) a run -> VCF -> interpretation -> report chain
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class Data:
    """Identifiers of one hospital's clinical objects (all created through the API except the planted chain)."""

    def __init__(self) -> None:
        self.ids: Dict[str, str] = {}
        self.markers: List[str] = []


def plant_chain(org: Org, tag: str, d: Data, preparer: Person) -> None:
    # planted (owner SQL): run -> vcf -> interpretation -> report (under_review, prepared by `preparer`), a claim, a legal hold, a retraction + notification, an exception
    oid, uid_ = org.org_id, preparer.user_id
    legal = org.people[
        "aud"
    ]  # holds `Legal and Privacy` (granted through the API in create_clinic_data): the legal-hold trigger demands that actor and the actor context
    ids = {
        k: uid()
        for k in (
            "run",
            "vcf",
            "interp",
            "report",
            "claim",
            "hold",
            "retraction",
            "notification",
            "exception",
            "report2",
        )
    }
    sql = f"""
    insert into sequencing_runs (org_id, id, sample_id, created_at, created_by) values ('{oid}', '{ids["run"]}', '{d.ids["sample_id"]}', now(), '{uid_}');
    insert into vcfs (org_id, id, sequencing_run_id, vcf_path, content_hash, created_at, created_by) values ('{oid}', '{ids["vcf"]}', '{ids["run"]}', '/tmp/synthetic.vcf', '{"0" * 64}', now(), '{uid_}');
    insert into interpretations (org_id, id, vcf_id, run_document, submission_key, created_at, created_by) values ('{oid}', '{ids["interp"]}', '{ids["vcf"]}', '{{"variants": []}}', 'sub-{ids["interp"]}', now(), '{uid_}');
    insert into reports (org_id, id, interpretation_id, created_at, created_by, state) values ('{oid}', '{ids["report"]}', '{ids["interp"]}', now(), '{uid_}', 'under_review');
    insert into reports (org_id, id, interpretation_id, created_at, created_by, state, approver_id, approved_at, content_hash) values ('{oid}', '{ids["report2"]}', '{ids["interp"]}', now(), '{uid_}', 'approved', '{uid_}', now(), '{"1" * 64}');
    insert into reviewer_claims (org_id, id, interpretation_id, report_id, variant_key, claim_type, classification, actor_id, timestamp, reason) values ('{oid}', '{ids["claim"]}', '{ids["interp"]}', '{ids["report"]}', 'synthetic-variant', 'accept', 'VUS', '{uid_}', now(), 'synthetic');
    select set_config('clinical.actor_id', '{legal.user_id}', true);
    insert into report_legal_hold_events (org_id, id, hold_id, report_id, event, actor_id, recorded_at, reason, scope) values ('{oid}', '{uid()}', '{ids["hold"]}', '{ids["report"]}', 'placed', '{legal.user_id}', now(), 'synthetic', 'synthetic scope');
    insert into report_retractions (org_id, id, report_id, retracted_at, retracted_by, reason, retracted_from_state) values ('{oid}', '{ids["retraction"]}', '{ids["report2"]}', now(), '{uid_}', 'synthetic', 'approved');
    insert into retraction_notifications (org_id, id, retraction_id, consumer, reason_for_retraction, status, created_at, created_by) values ('{oid}', '{ids["notification"]}', '{ids["retraction"]}', 'synthetic-consumer', 'synthetic', 'notification_owed', now(), '{uid_}');
    insert into exceptions (id, org_id, order_id, category, reason_code, error_message, status, owner, created_at) values ('{ids["exception"]}', '{oid}', '{d.ids["order_id"]}', 'synthetic', 'synthetic_reason', 'synthetic message', 'open', 'orderer', now());
    """
    try:
        psql(sql)
        planted = True
    except RuntimeError as exc:
        planted = False
        out(f"NOTE  planting the chain failed: {exc}")
    check(
        f"S.{tag}.chain",
        planted,
        f"Hospital {tag}: owner SQL plants run, VCF, interpretation, 2 reports, claim, legal hold, retraction, notification and exception (no HTTP route creates these)",
    )
    d.ids.update(
        {
            "run_id": ids["run"],
            "vcf_id": ids["vcf"],
            "interpretation_id": ids["interp"],
            "report_id": ids["report"],
            "report2_id": ids["report2"],
            "claim_id": ids["claim"],
            "hold_id": ids["hold"],
            "retraction_id": ids["retraction"],
            "notification_id": ids["notification"],
            "exception_id": ids["exception"],
        }
    )


def create_clinic_data(w: World, org: Org, tag: str, preparer: Person) -> Data:
    d = Data()
    adm, orderer, lab = org.people["admin"], org.people["orderer"], org.people["lab"]
    r = adm.client.post(
        "/admin/tests", {"name": f"Synthetic panel {tag} {RUN}", "assembly": "GRCh38", "genes": ["BRCA1", "BRCA2"]}
    )
    check(
        f"S.{tag}.test",
        r.status == 201,
        f"Hospital {tag}: administrator creates a catalogue test",
        f"{r.status} {r.text[:100]}",
    )
    d.ids["test_id"] = (r.json or {}).get("test_id") or (r.json or {}).get("id", "")
    name = f"Synthetic-{tag}-Patient-{RUN}"
    r = orderer.client.post("/clinic/patients", {"name": name, "dob": "1990-01-01", "sex": "F"})
    check(
        f"S.{tag}.patient",
        r.status == 201,
        f"Hospital {tag}: orderer registers a patient",
        f"{r.status} {r.text[:100]}",
    )
    d.ids["patient_id"] = (r.json or {}).get("patient_id") or (r.json or {}).get("id", "")
    d.markers.append(name)
    r = orderer.client.post(f"/clinic/patients/{d.ids['patient_id']}/consents", {"scope": "testing"})
    check(f"S.{tag}.consent", r.status == 201, f"Hospital {tag}: orderer records consent", f"{r.status} {r.text[:100]}")
    d.ids["consent_id"] = (r.json or {}).get("consent_id") or (r.json or {}).get("id", "")
    r = orderer.client.post(
        "/clinic/orders",
        {
            "patient_id": d.ids["patient_id"],
            "test_id": d.ids["test_id"],
            "consent_id": d.ids["consent_id"],
            "required_scope": "testing",
            "clinical_indication": f"synthetic {tag}",
        },
    )
    check(f"S.{tag}.order", r.status == 201, f"Hospital {tag}: orderer creates an order", f"{r.status} {r.text[:100]}")
    d.ids["order_id"] = (r.json or {}).get("order_id") or (r.json or {}).get("id", "")
    r = orderer.client.post(f"/clinic/orders/{d.ids['order_id']}/placement", {})
    check(
        f"S.{tag}.place",
        r.status in (200, 204),
        f"Hospital {tag}: orderer places the order",
        f"{r.status} {r.text[:100]}",
    )
    r = lab.client.post(f"/lab/orders/{d.ids['order_id']}/samples", {"sample_type": "blood"})
    check(
        f"S.{tag}.sample",
        r.status == 201,
        f"Hospital {tag}: lab technician receives the sample",
        f"{r.status} {r.text[:100]}",
    )
    d.ids["sample_id"] = (r.json or {}).get("sample_id") or (r.json or {}).get("id", "")
    r = lab.client.post(f"/lab/samples/{d.ids['sample_id']}/qc", {"qc_status": "passed"})
    check(
        f"S.{tag}.qc",
        r.status in (200, 204),
        f"Hospital {tag}: lab technician records QC passed",
        f"{r.status} {r.text[:100]}",
    )
    r = adm.client.post(f"/admin/users/{org.people['aud'].user_id}/roles", {"role": "Legal and Privacy"})
    check(
        f"S.{tag}.legal",
        r.status == 201,
        f"Hospital {tag}: the administrator grants the Auditor the Legal and Privacy role (the planted legal hold needs a holder)",
        f"{r.status} {r.detail()}",
    )
    plant_chain(org, tag, d, preparer)
    return d


def scenario_s(w: World) -> None:
    section(
        "SETUP: Hospital B's administrator and staff activate; catalogue, patients, orders, samples, planted report chains"
    )
    A, B = w.orgs["A"], w.orgs["B"]
    adm_b = B.people["admin"]
    ok = activate_person(w, adm_b, adm_b.token)
    check("S.B.1", ok, "Hospital B's initial administrator activates (inspect, begin, complete)")
    adm_b.user_id = user_id_of(adm_b)
    check("S.B.2", org_status(w, B) == "active", "Hospital B is active", org_status(w, B))
    plan = [
        ("interp", ["Interpreter"]),
        ("appr", ["Approver"]),
        ("aud", ["Auditor"]),
        ("orderer", ["Orderer"]),
        ("lab", ["Lab technician"]),
        ("extra", ["Orderer"]),
    ]
    for label, roles in plan:
        person = staff_person(w, B, label, roles)
        r = invite_staff(adm_b, person)
        if r.status != 201:
            check(f"S.B.inv.{label}", False, f"invite B {label}", f"{r.status} {r.detail()}")
            continue
        if label == "extra":
            w.b_pending_invitation = r.json[
                "invitation_id"
            ]  # stays pending: a target for the cross-organisation invitation routes
            continue
        ok = activate_person(w, person, person.token)
        person.user_id = user_id_of(person)
        check(
            f"S.B.act.{label}",
            ok and bool(person.user_id),
            f"Hospital B {label} ({'+'.join(roles)}) is invited and activates",
        )
    A.data = create_clinic_data(w, A, "A", A.people["both"])
    B.data = create_clinic_data(w, B, "B", B.people["interp"])
    A.data.markers += [A.name, A.code] + [p.email for p in A.people.values()]
    B.data.markers += [B.name, B.code] + [p.email for p in B.people.values()]
    # a patient login (portal) in Hospital B, for the /admin/patient-logins routes
    r = adm_b.client.post(
        f"/admin/patients/{B.data.ids['patient_id']}/logins",
        {"email": f"patient.b.{RUN}@{SYNTH}", "password": new_password()},
    )
    check(
        "S.B.pl",
        r.status == 201,
        "Hospital B's administrator enrols a patient portal login",
        f"{r.status} {r.text[:100]}",
    )
    B.data.ids["patient_login_id"] = (r.json or {}).get("patient_login_id") or (r.json or {}).get("id", "") or ""
    adm_a = A.people["admin"]
    r = adm_a.client.post(
        f"/admin/patients/{A.data.ids['patient_id']}/logins",
        {"email": f"patient.a.{RUN}@{SYNTH}", "password": new_password()},
    )
    A.data.ids["patient_login_id"] = (r.json or {}).get("patient_login_id") or (r.json or {}).get("id", "") or ""
    B.data.ids["pending_invitation_id"] = getattr(w, "b_pending_invitation", "")
    A.data.ids["pending_invitation_id"] = psql(
        f"select invitation_id from staff_invitations where org_id='{A.org_id}' and status='pending' order by created_at limit 1"
    )
    for org in (A, B):
        for p in org.people.values():
            if p.user_id:
                org.data.ids[f"user_{p.label}"] = p.user_id


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO E: Interpreter / Approver separation, no self-approval, no self-granting Approver, no cross-organisation role assignment
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


# the planted interpretation's run document is {"variants": []}; its RPT-01 binding hash is the SHA-256 of its canonical form
DOC_SHA = hashlib.sha256(b'{"variants":[]}').hexdigest()


def scenario_e(w: World) -> None:
    section("SCENARIO E: Interpreter / Approver separation (real report chain planted in Hospital A)")
    A, B = w.orgs["A"], w.orgs["B"]
    admin, interp, appr, both = A.people["admin"], A.people["interp"], A.people["appr"], A.people["both"]
    rid = A.data.ids["report_id"]
    state = lambda: psql(f"select state||'|'||coalesce(approver_id::text,'') from reports where id = '{rid}'")  # noqa: E731
    check("E.0", state() == "under_review|", "the planted report is under_review with no approver", state())
    r = interp.client.post(f"/review/reports/{rid}/approval", {"document_sha256": DOC_SHA})
    check(
        "E.1",
        r.status == 403 and state() == "under_review|",
        "an Interpreter (no Approver role) cannot approve: 403, the report is untouched",
        f"{r.status} {r.text[:80]}",
    )
    r = admin.client.post(f"/review/reports/{rid}/approval", {"document_sha256": DOC_SHA})
    check(
        "E.2",
        r.status == 403 and state() == "under_review|",
        "an Administrator cannot approve either: 403",
        f"{r.status}",
    )
    r = both.client.post(f"/review/reports/{rid}/approval", {"document_sha256": DOC_SHA})
    check(
        "E.3",
        r.status == 403 and state() == "under_review|",
        "a person holding Interpreter AND Approver cannot approve the report they prepared (two-person rule): 403, report untouched",
        f"{r.status} {r.text[:120]}",
    )
    doc = appr.client.get(f"/review/reports/{rid}/document")  # the approval must return the claims_digest read here
    digest = doc.json.get("claims_digest") if doc.status == 200 and isinstance(doc.json, dict) else None
    r = appr.client.post(f"/review/reports/{rid}/approval", {"document_sha256": DOC_SHA, "claims_digest": digest})
    st = state()
    out(f"NOTE  separate Approver's approval answered {r.status} {r.text[:160]}; state now {st}")
    check(
        "E.4",
        r.status in (200, 204) and st == f"approved|{appr.user_id}",
        "a separately invited Approver approves: success, and the row names THEM as approver",
        f"{r.status} {st}",
    )
    # self-grant and step-up
    r = admin.client.post(
        f"/admin/users/{admin.user_id}/roles", {"role": "Approver", "basis": BASIS, "totp_code": admin.totp()}
    )
    check(
        "E.5",
        r.status == 403 and r.detail() != "step_up_failed",
        "an Administrator cannot grant THEMSELVES Approver, even with a valid fresh code: 403 naming the rule",
        f"{r.status} {r.detail()}",
    )
    held = psql(f"select count(*) from role_assignments where user_id = '{admin.user_id}' and role = 'Approver'")
    check("E.6", held == "0", "database check: no Approver assignment exists for the Administrator", held)
    r = admin.client.post(f"/admin/users/{A.people['lab'].user_id}/roles", {"role": "Approver", "basis": BASIS})
    check(
        "E.7",
        r.status == 403 and r.detail() == "step_up_failed",
        "granting Approver to another person without a fresh code: 403 step_up_failed",
        f"{r.status} {r.detail()}",
    )
    r = admin.client.post(
        f"/admin/users/{A.people['lab'].user_id}/roles", {"role": "Approver", "totp_code": admin.totp()}
    )
    check(
        "E.8",
        r.status in (400, 422),
        "granting Approver with a code but no basis is refused (400/422, basis required)",
        f"{r.status} {r.detail()}",
    )
    # cross-organisation assignment
    victim = B.people["orderer"].user_id
    before = psql(f"select count(*) from role_assignments where user_id = '{victim}'")
    r1 = admin.client.post(f"/admin/users/{victim}/roles", {"role": "Auditor"})
    r2 = admin.client.delete(f"/admin/users/{victim}/roles/Orderer", {})
    r3 = admin.client.post(
        f"/admin/users/{victim}/roles", {"role": "Approver", "basis": BASIS, "totp_code": admin.totp()}
    )
    after = psql(f"select count(*) from role_assignments where user_id = '{victim}' and revoked_at is null")
    check(
        "E.9",
        {r1.status, r2.status, r3.status} <= {403, 404} and r1.status == 404 and after == "1" and before == "1",
        "Hospital A's administrator cannot assign or revoke a role of a Hospital B user: 404 each time, B's assignments unchanged",
        f"{r1.status}/{r2.status}/{r3.status} B rows {before}->{after}",
    )
    r = admin.client.post(
        "/admin/invitations", {"email": f"x.{RUN}@{SYNTH}", "roles": ["Administrator"], "totp_code": None}
    )
    out(f"NOTE  an Administrator inviting another Administrator answered {r.status} {r.detail()}")
    # the invitation row, not the invitee, chooses the roles: activation accepts no role field
    t = staff_person(w, A, "e-extra", ["Orderer"])
    r = invite_staff(admin, t)
    r2 = w.anon.post("/auth/activate/begin", {"token": t.token, "password": new_password(), "roles": ["Administrator"]})
    check(
        "E.10",
        r2.status == 422,
        "an activation request that tries to carry a `roles` field is refused (extra fields forbidden)",
        f"{r2.status}",
    )
    r = w.anon.post("/auth/activate/inspect", {"token": t.token, "org_id": B.org_id})
    check(
        "E.11",
        r.status == 422,
        "an activation request that tries to name an organisation is refused (extra fields forbidden)",
        f"{r.status}",
    )
    r = admin.client.post(
        "/admin/invitations", {"email": f"x2.{RUN}@{SYNTH}", "roles": ["Orderer"], "org_id": B.org_id}
    )
    check(
        "E.12",
        r.status == 422,
        "an invitation request that tries to name an organisation is refused (extra fields forbidden)",
        f"{r.status}",
    )
    r = admin.client.post(
        "/admin/invitations", {"email": f"x3.{RUN}@{SYNTH}", "roles": ["Orderer"], "created_by": admin.user_id}
    )
    check(
        "E.13",
        r.status == 422,
        "an invitation request that tries to name the inviting actor is refused (extra fields forbidden)",
        f"{r.status}",
    )


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO F: cross-organisation isolation over HTTP, every tenant route family that names an object, both directions
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

H64 = "0" * 64

# (method, path template, body factory). A template's {name} is replaced from the VICTIM organisation's identifiers. Every route of the served tenant app that
# carries a path parameter is here (scripts/compose_validation/generate_role_permission_matrix.py --check-isolation-coverage proves it against the real app).
ID_ROUTES: List[Tuple[str, str, Any]] = [
    ("GET", "/admin/users/{user_orderer}", None),
    (
        "PATCH",
        "/admin/users/{user_orderer}",
        lambda p, d: {"full_name": "Hijacked", "registration_number": "X-1", "hospital": "Hijacked"},
    ),
    ("POST", "/admin/users/{user_orderer}/disabled", lambda p, d: {"disabled": True}),
    ("POST", "/admin/users/{user_orderer}/roles", lambda p, d: {"role": "Auditor"}),
    (
        "POST",
        "/admin/users/{user_orderer}/roles",
        lambda p, d: {"role": "Approver", "basis": BASIS, "totp_code": fresh_or_none(p)},
    ),
    ("DELETE", "/admin/users/{user_orderer}/roles/Orderer", lambda p, d: {}),
    ("DELETE", "/admin/users/{user_admin}/roles/Administrator", lambda p, d: {"totp_code": fresh_or_none(p)}),
    ("POST", "/admin/users/{user_orderer}/password", lambda p, d: {"password": "Wp6b-Hijack-" + _secrets.token_hex(6)}),
    ("POST", "/admin/users/{user_orderer}/password-reset-invitation", lambda p, d: {"totp_code": fresh_code(p)}),
    ("POST", "/admin/users/{user_orderer}/unlock", lambda p, d: {}),
    ("POST", "/admin/users/{user_orderer}/mfa-enrolment-code", lambda p, d: {}),
    ("POST", "/admin/users/{user_orderer}/mfa-recovery/request", lambda p, d: {}),
    ("POST", "/admin/users/{user_orderer}/mfa-recovery/approve", lambda p, d: {}),
    ("POST", "/admin/users/{user_orderer}/totp", lambda p, d: {}),
    ("POST", "/admin/invitations/{pending_invitation_id}/resend", lambda p, d: {}),
    ("POST", "/admin/invitations/{pending_invitation_id}/revocation", lambda p, d: {}),
    ("POST", "/admin/patient-logins/{patient_login_id}/disabled", lambda p, d: {"disabled": True}),
    (
        "POST",
        "/admin/patient-logins/{patient_login_id}/password",
        lambda p, d: {"password": "Wp6b-Hijack-" + _secrets.token_hex(6)},
    ),
    ("POST", "/admin/patient-logins/{patient_login_id}/unlock", lambda p, d: {}),
    (
        "POST",
        "/admin/patients/{patient_id}/logins",
        lambda p, d: {
            "email": f"hijack.{_secrets.token_hex(3)}@{SYNTH}",
            "password": "Wp6b-Hijack-" + _secrets.token_hex(6),
        },
    ),
    ("POST", "/admin/reports/{report2_id}/retraction", lambda p, d: {"reason": "hijack"}),
    ("POST", "/admin/tests/{test_id}/retirement", lambda p, d: {}),
    ("GET", "/clinic/consents/{consent_id}", None),
    ("POST", "/clinic/consents/{consent_id}/withdrawal", lambda p, d: {}),
    ("GET", "/clinic/orders/{order_id}", None),
    ("POST", "/clinic/orders/{order_id}/cancellation", lambda p, d: {}),
    ("POST", "/clinic/orders/{order_id}/placement", lambda p, d: {}),
    ("GET", "/clinic/patients/{patient_id}", None),
    ("GET", "/clinic/patients/{patient_id}/consents", None),
    ("POST", "/clinic/patients/{patient_id}/consents", lambda p, d: {"scope": "testing"}),
    ("GET", "/clinic/patients/{patient_id}/genome/chromosomes", None),
    ("GET", "/clinic/patients/{patient_id}/genome/chromosomes/1", None),
    ("GET", "/clinic/patients/{patient_id}/genome/map", None),
    ("GET", "/clinic/patients/{patient_id}/genome/map/1", None),
    ("GET", "/exceptions/orders/{order_id}", None),
    (
        "PATCH",
        "/exceptions/{exception_id}",
        lambda p, d: {"resolution_action": "retry_check", "resolution_note": "hijack"},
    ),
    ("POST", "/lab/orders/{order_id}/samples", lambda p, d: {"sample_type": "blood"}),
    ("GET", "/lab/samples/{sample_id}", None),
    ("POST", "/lab/samples/{sample_id}/qc", lambda p, d: {"qc_status": "failed", "qc_reason": "hijack"}),
    ("POST", "/review/claims/{claim_id}/acknowledgement", lambda p, d: {"note": "hijack"}),
    ("POST", "/review/claims/{claim_id}/resolution", lambda p, d: {"outcome": "claim_upheld", "note": "hijack"}),
    ("POST", "/review/legal-holds/{hold_id}/release-request", lambda p, d: {"reason": "hijack"}),
    ("POST", "/review/legal-holds/{hold_id}/release-review", lambda p, d: {"authorise": True, "reason": "hijack"}),
    ("GET", "/review/reports/{report_id}", None),
    ("POST", "/review/reports/{report_id}/approval", lambda p, d: {}),
    (
        "POST",
        "/review/reports/{report_id}/concurrence",
        lambda p, d: {"interpretation_id": d["interpretation_id"], "reason": "hijack"},
    ),
    (
        "POST",
        "/review/reports/{report_id}/disagreement",
        lambda p, d: {
            "interpretation_id": d["interpretation_id"],
            "variant_key": "v",
            "new_classification": "VUS",
            "reason": "hijack",
        },
    ),
    ("GET", "/review/reports/{report_id}/disagreements", None),
    ("POST", "/review/reports/{report_id}/final-report", lambda p, d: {}),
    ("GET", "/review/reports/{report_id}/final-report-record", None),
    ("GET", "/review/reports/{report_id}/final-report/results_json", None),
    ("GET", "/review/reports/{report_id}/final-report/full_pdf", None),
    ("POST", "/review/reports/{report_id}/legal-holds", lambda p, d: {"reason": "hijack", "scope": "hijack"}),
    (
        "POST",
        "/review/reports/{report_id}/presented-artifacts",
        lambda p, d: {
            "document_sha256": H64,
            "results_json_sha256": H64,
            "full_pdf_sha256": H64,
            "short_pdf_sha256": H64,
        },
    ),
    ("POST", "/review/reports/{report_id}/presented-artifacts/verification", lambda p, d: {}),
    ("POST", "/review/reports/{report_id}/release", lambda p, d: {"consumer": "hijack"}),
    ("GET", "/review/reports/{report_id}/retracted-final-report/results_json", None),
    ("POST", "/review/reports/{report_id}/return", lambda p, d: {"reason": "hijack", "required_corrections": "hijack"}),
    ("GET", "/review/reports/{report_id}/review-history", None),
    ("GET", "/review/reports/{report_id}/revision", None),
    ("GET", "/review/reports/{report_id}/signoff-state", None),
    ("POST", "/review/reports/{report_id}/submission", lambda p, d: {}),
    (
        "POST",
        "/review/retraction-notifications/{notification_id}/events",
        lambda p, d: {"event": "delivered", "note": "hijack"},
    ),
    (
        "POST",
        "/review/retractions/{retraction_id}/review-assignment",
        lambda p, d: {"assignee_id": uid(), "note": "hijack"},
    ),
    (
        "POST",
        "/review/retractions/{retraction_id}/review-completion",
        lambda p, d: {"outcome": "confirmed", "note": "hijack"},
    ),
    ("GET", "/review/retractions/{retraction_id}/review-history", None),
]

# collection routes: no object id in the path, the organisation comes from the session. A principal of one organisation must never see the other's rows.
LIST_ROUTES: List[Tuple[str, str]] = [
    ("admin", "/admin/users"),
    ("admin", "/admin/staff?limit=200"),
    ("admin", "/admin/invitations?limit=200"),
    ("admin", "/admin/organisation"),
    ("admin", "/admin/activity?limit=200"),
    ("aud", "/admin/audit?limit=500"),
    ("orderer", "/clinic/patients"),
    ("orderer", "/clinic/orders"),
    ("orderer", "/clinic/tests"),
    ("lab", "/lab/samples"),
    ("interp", "/exceptions/worklist?owner=orderer"),
    ("appr", "/review/retraction-notifications"),
    ("appr", "/review/retraction-reviews"),
    ("aud", "/review/legal-holds"),
    ("appr", "/review/final-artifacts/reconciliation"),
]

_FRESH_FN: Dict[str, Any] = {}


def fresh_code(principal: Person) -> str:
    return principal.totp() if principal.secret and principal.label == "admin" else "000000"


def fresh_or_none(principal: Person) -> Optional[str]:
    """A real code for the one principal that is an Administrator (so the request reaches the object lookup); nothing for the others (no wrong code is ever sent)."""
    return principal.totp() if principal.secret and principal.label == "admin" else None


def table_snapshot(org: Org) -> Dict[str, str]:
    names = psql(
        "select table_name from information_schema.columns where table_schema = 'public' and column_name = 'org_id' group by 1 order by 1"
    ).split()
    snap = {}
    for t in names:
        snap[t] = psql(
            f"select count(*) || ':' || coalesce(md5(string_agg(x::text, '|' order by x::text)), '-') from {t} x where org_id = '{org.org_id}'"
        )
    return snap


def snapshot_diff(a: Dict[str, str], b: Dict[str, str]) -> List[str]:
    return [f"{t}: {a.get(t)} -> {b.get(t)}" for t in sorted(set(a) | set(b)) if a.get(t) != b.get(t)]


def substitute(template: str, ids: Dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ids.get(m.group(1), m.group(0)), template)


def leaks(text: str, markers: List[str]) -> List[str]:
    return [m for m in markers if m and m in text]


def run_matrix(w: World, attackers: List[Person], victim: Org, tag: str) -> None:
    ids = dict(victim.data.ids)
    ids["user_admin"] = victim.people["admin"].user_id or ""
    before = table_snapshot(victim)
    rows: List[Tuple[str, str, str, int]] = []
    odd: List[str] = []
    indistinguishable: List[str] = []
    leaked: List[str] = []
    for method, template, body_fn in ID_ROUTES:
        path = substitute(template, ids)
        statuses = {}
        for person in attackers:
            body = body_fn(person, ids) if body_fn else None
            r = person.client.request(method, path, body, quiet=True)
            statuses.setdefault(r.status, []).append(person.label)
            rows.append((method, template, person.label, r.status))
            if r.status not in (403, 404):
                # not a refusal: acceptable ONLY if the answer is byte-identical to the answer for an identifier that does not exist (nothing of the other hospital is
                # revealed, not even that the object exists), the criterion the tenant tests use for a route that reads before it checks existence
                invented = substitute(
                    template, {k: (uid() if re.fullmatch(r"[0-9a-f-]{36}", v or "") else v) for k, v in ids.items()}
                )
                r2 = person.client.request(method, invented, body_fn(person, ids) if body_fn else None, quiet=True)
                uuid_re = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                same_shape = re.sub(uuid_re, "<id>", r.text) == re.sub(uuid_re, "<id>", r2.text)
                if r2.status == r.status and same_shape:
                    indistinguishable.append(f"{person.org.key}.{person.label} {method} {template} -> {r.status}")
                else:
                    odd.append(
                        f"{person.org.key}.{person.label} {method} {template} -> {r.status} {scrub(r.text[:100])} (differs from the answer for an invented id: {r2.status})"
                    )
            # an identifier the caller itself put in the path or body may be echoed back in a refusal ("order X not found"): that is the caller's own text, not a leak;
            # every OTHER identifier of the victim hospital, and every name, address and code, must be absent
            sent = path + json.dumps(body) if body else path
            lk = leaks(r.text, victim.data.markers + [v for v in ids.values() if v and v not in sent])
            if lk:
                leaked.append(f"{person.org.key}.{person.label} {method} {template}: {lk[:2]}")
        out(f"ROUTE {method:<6} {template:<62} " + "  ".join(f"{k}x{len(v)}" for k, v in sorted(statuses.items())))
    after = table_snapshot(victim)
    n = len(rows)
    check(
        f"F.{tag}.1",
        not odd,
        f"{tag}: {n} requests ({len(ID_ROUTES)} routes x {len(attackers)} principals) naming the OTHER hospital's objects: every one was refused with 403 or 404"
        + (f", or answered byte-identically to an invented id ({len(indistinguishable)})" if indistinguishable else ""),
        "; ".join(odd[:4]),
    )
    for line in sorted(set(x.split(" ", 1)[1] for x in indistinguishable)):
        out(f"INFO  {tag}: answered like an invented id (no refusal, nothing revealed): {line}")
    check(
        f"F.{tag}.2",
        not leaked,
        f"{tag}: no refusal body contains the other hospital's names, e-mails or identifiers",
        "; ".join(leaked[:3]),
    )
    d = snapshot_diff(before, after)
    check(
        f"F.{tag}.3",
        not d,
        f"{tag}: database check: after those {n} requests EVERY org-scoped table's rows for the victim hospital are byte-identical (count + md5 over {len(before)} tables)",
        "; ".join(d[:4]),
    )
    only404 = {t for (m, t, p, st) in rows if st == 404}
    out(
        f"INFO  {tag}: {len(only404)} of {len(ID_ROUTES)} routes answered 404 for at least one principal; the rest 403 (role gate first)"
    )


def scenario_f(w: World) -> None:
    section(
        "SCENARIO F: cross-organisation isolation, every id-carrying tenant route, both directions, plus list routes and positive controls"
    )
    A, B = w.orgs["A"], w.orgs["B"]
    a_people = [A.people[k] for k in ("admin", "interp", "appr", "aud", "orderer", "lab", "both")]
    b_people = [B.people[k] for k in ("admin", "interp", "appr", "aud", "orderer", "lab")]
    # positive controls first: each principal reaches its OWN hospital's data
    pc = [
        ("admin", f"/admin/users/{A.people['orderer'].user_id}"),
        ("orderer", f"/clinic/patients/{A.data.ids['patient_id']}"),
        ("orderer", f"/clinic/orders/{A.data.ids['order_id']}"),
        ("orderer", f"/clinic/consents/{A.data.ids['consent_id']}"),
        ("orderer", f"/clinic/patients/{A.data.ids['patient_id']}/consents"),
        ("lab", f"/lab/samples/{A.data.ids['sample_id']}"),
        ("appr", f"/review/reports/{A.data.ids['report_id']}"),
        ("interp", f"/exceptions/orders/{A.data.ids['order_id']}"),
    ]
    bad = []
    for who, path in pc:
        r = A.people[who].client.get(path)
        if r.status != 200:
            bad.append(f"A.{who} GET {path} -> {r.status}")
        r = B.people[who].client.get(
            path.replace(A.data.ids["patient_id"], B.data.ids["patient_id"])
            .replace(A.data.ids["order_id"], B.data.ids["order_id"])
            .replace(A.data.ids["consent_id"], B.data.ids["consent_id"])
            .replace(A.data.ids["sample_id"], B.data.ids["sample_id"])
            .replace(A.data.ids["report_id"], B.data.ids["report_id"])
            .replace(A.people["orderer"].user_id or "-", B.people["orderer"].user_id or "-")
        )
        if r.status != 200:
            bad.append(f"B.{who} GET (own) {path} -> {r.status}")
    check(
        "F.0",
        not bad,
        "positive control: each hospital's principals reach their OWN patient, order, consent, sample, report, exceptions and user (200)",
        "; ".join(bad),
    )
    # collection routes
    for org, other in ((A, B), (B, A)):
        problems, ok200, via403 = [], 0, 0
        for who, path in LIST_ROUTES:
            r = org.people[who].client.get(path, quiet=True)
            if r.status == 403:
                via403 += 1  # the role the route needs is not held by this principal (the Legal and Privacy list): nothing to read
                continue
            if r.status != 200:
                problems.append(f"{who} {path} -> {r.status}")
                continue
            ok200 += 1
            # the audit trail and the activity view record the caller's OWN refused attempts, including the target id the caller supplied: those ids are not a leak
            # of the other hospital (the caller sent them); names, e-mail addresses, the organisation's name and code are checked everywhere, ids everywhere else
            markers = other.data.markers + (
                []
                if path.startswith(("/admin/audit", "/admin/activity"))
                else [v for v in other.data.ids.values() if v]
            )
            lk = leaks(r.text, markers)
            if lk:
                problems.append(f"{who} {path} contains {lk[:2]}")
        check(
            f"F.L.{org.key}",
            not problems and ok200 >= 12,
            f"Hospital {org.key}: {len(LIST_ROUTES)} list/collection routes (users, staff, invitations, profile, activity, audit, patients, orders, tests, samples, exceptions, review lists): {ok200} answered 200 and {via403} 403 (role not held); none contains anything of Hospital {other.key}",
            "; ".join(problems[:4]),
        )
    r = A.people["orderer"].client.get("/clinic/patients")
    names = json.dumps(r.json)
    check(
        "F.L.own",
        A.data.ids["patient_id"] in names and B.data.ids["patient_id"] not in names,
        "Hospital A's patient list holds A's patient and not B's",
        "",
    )
    r = A.people["aud"].client.get("/admin/audit?limit=500")
    org_ids = set(re.findall(r'"org_id":\s*"([0-9a-f-]{36})"', r.text))
    check(
        "F.L.audit",
        r.status == 200 and org_ids <= {A.org_id},
        "Hospital A's Auditor reads only rows of Hospital A in the audit trail",
        f"{r.status} org ids in the answer: {len(org_ids)}",
    )
    run_matrix(w, a_people, B, "A->B")
    run_matrix(w, b_people, A, "B->A")
    # organisation profile edit and platform view
    before = w.ops[0].client.get(f"/platform/organisations/{B.org_id}").text
    r = A.people["admin"].client.patch(
        "/admin/organisation", {"external_reference": f"A-only-{RUN}", "org_id": B.org_id}
    )
    check(
        "F.P.1",
        r.status == 422,
        "PATCH /admin/organisation naming another org_id is refused (extra fields forbidden)",
        f"{r.status}",
    )
    r = A.people["admin"].client.patch(
        "/admin/organisation", {"external_reference": f"A-edited-{RUN}", "city": "A-City"}
    )
    check(
        "F.P.2",
        r.status == 200 and "external_reference" in json.dumps(r.json["changes"]),
        "Hospital A's administrator edits A's profile (external_reference, city): 200 with the change list",
        f"{r.status} {r.text[:100]}",
    )
    after = w.ops[0].client.get(f"/platform/organisations/{B.org_id}").text
    check("F.P.3", before == after, "Hospital B's profile (operator view) is byte-identical after A's edit", "")
    r = A.people["admin"].client.patch("/admin/organisation", {"name": "Renamed by the hospital"})
    check(
        "F.P.4",
        r.status == 422,
        "a hospital administrator cannot rename the hospital or change its code or status (422)",
        f"{r.status}",
    )
    r = A.people["admin"].client.patch("/admin/organisation", {"phone": "+00 111 1111"})
    check(
        "F.P.5",
        r.status == 403 and r.detail() == "step_up_failed",
        "changing the phone number needs a fresh code (D5): 403 step_up_failed",
        f"{r.status} {r.detail()}",
    )
    r = A.people["admin"].client.patch(
        "/admin/organisation", {"phone": "+00 111 1111", "totp_code": A.people["admin"].totp()}
    )
    check("F.P.6", r.status == 200, "with a fresh code the phone number change succeeds", f"{r.status} {r.text[:80]}")
    # sessions are not interchangeable between hospitals or planes
    cross = Client(w.tenant_url, "A.admin-token-as-B")
    cross.jar = dict(A.people["admin"].client.jar)
    r = cross.get(f"/admin/users/{B.people['orderer'].user_id}")
    check(
        "F.P.7",
        r.status == 404,
        "A's administrator session on B's user id: 404 (the organisation is the session's, never the request's)",
        f"{r.status}",
    )
    # B's own staff cannot use A's ids even with their own valid sessions: covered by the B->A matrix above


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO H: the clinical backend processes organisation-scoped requests (context propagates to the database)
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_h(w: World) -> None:
    section(
        "SCENARIO H: organisation context propagates from the session to every row (patients, consents, orders, samples, audit); worker role path"
    )
    A, B = w.orgs["A"], w.orgs["B"]
    for org in (A, B):
        i = org.data.ids
        rows = {
            "patients": f"select org_id from patients where patient_id = '{i['patient_id']}'",
            "consents": f"select org_id from consents where consent_id = '{i['consent_id']}'",
            "orders": f"select org_id from orders where order_id = '{i['order_id']}'",
            "samples": f"select org_id from samples where sample_id = '{i['sample_id']}'",
            "tests": f"select org_id from tests where test_id = '{i['test_id']}'",
        }
        got = {t: psql(q) for t, q in rows.items()}
        check(
            f"H.{org.key}.1",
            all(v == org.org_id for v in got.values()),
            f"Hospital {org.key}: the patient, consent, order, sample and test created through the HTTP API carry Hospital {org.key}'s org_id in the database",
            str(got),
        )
        actors = psql(
            f"select (select recorded_by from consents where consent_id = '{i['consent_id']}') = '{org.people['orderer'].user_id}', "
            f"(select ordered_by from orders where order_id = '{i['order_id']}') = '{org.people['orderer'].user_id}', "
            f"(select received_by from samples where sample_id = '{i['sample_id']}') = '{org.people['lab'].user_id}'"
        )
        check(
            f"H.{org.key}.2",
            actors == "t|t|t",
            "the recording actor on each row is the session's user (orderer for consent and order, lab technician for the sample)",
            actors,
        )
        audit = psql(
            f"select string_agg(distinct action, ',' order by action) from audit_log where org_id = '{org.org_id}' and user_id = '{org.people['orderer'].user_id}'"
        )
        check(
            f"H.{org.key}.3",
            all(a in audit for a in ("patient_created", "consent_recorded", "order_created")),
            "audit rows of the orderer's acts carry that organisation's org_id and the session's user_id",
            audit,
        )
    cross = psql(
        "select (select count(*) from orders o join patients p on p.patient_id = o.patient_id and p.org_id <> o.org_id) + (select count(*) from consents c join patients p on p.patient_id = c.patient_id and p.org_id <> c.org_id) "
        "+ (select count(*) from samples s join orders o on o.order_id = s.order_id and o.org_id <> s.org_id) + (select count(*) from audit_log a join users u on u.user_id = a.user_id and a.org_id is not null and a.org_id <> u.org_id)"
    )
    check(
        "H.4",
        cross == "0",
        "database check: no order, consent, sample or audit row anywhere refers to a patient, order or user of another organisation",
        cross,
    )
    # the request cannot choose the organisation
    orderer = A.people["orderer"]
    r = orderer.client.post(
        "/clinic/patients", {"name": f"Spoof-A-{RUN}", "dob": "1991-02-03", "sex": "M", "org_id": B.org_id}
    )
    check(
        "H.5", r.status == 422, "a body that names an organisation is refused (extra fields forbidden)", f"{r.status}"
    )
    r = orderer.client.request(
        "POST",
        f"/clinic/patients?org_id={B.org_id}",
        {"name": f"Spoof-Q-{RUN}", "dob": "1991-02-03", "sex": "M"},
        headers={"X-Organisation-Id": B.org_id, "X-Org-Id": B.org_id, "X-Forwarded-For": "203.0.113.9"},
    )
    pid = (r.json or {}).get("patient_id") or (r.json or {}).get("id", "")
    where = psql(f"select org_id from patients where patient_id = '{pid}'") if r.status == 201 else "none"
    check(
        "H.6",
        r.status == 201 and where == A.org_id,
        "an org_id query parameter and organisation headers are ignored: the patient is created in the SESSION's organisation (A)",
        f"{r.status} org={'A' if where == A.org_id else where}",
    )
    r = B.people["orderer"].client.get(f"/clinic/patients/{pid}")
    check("H.7", r.status == 404, "Hospital B's orderer cannot read that patient (404)", f"{r.status}")
    # the worker role path (a database-level check as clinical_worker: the processing workers are a separate Compose project and are not part of this stack)
    try:
        unb = psql("select count(*) from patients", who="clinical_worker")
        a_cnt = psql(
            f"select worker_job_bind('wp6b-h-a-{RUN}', '{A.org_id}'); select count(*) from patients",
            who="clinical_worker",
        ).splitlines()[-1]
        b_cnt = psql(
            f"select worker_job_bind('wp6b-h-b-{RUN}', '{B.org_id}'); select count(*) from patients",
            who="clinical_worker",
        ).splitlines()[-1]
        a_true = psql(f"select count(*) from patients where org_id = '{A.org_id}'")
        b_true = psql(f"select count(*) from patients where org_id = '{B.org_id}'")
        check(
            "H.8",
            unb == "0" and a_cnt == a_true and b_cnt == b_true and a_true != "0" and b_true != "0",
            "worker role (clinical_worker, database level): unbound it sees 0 patients; bound to A by worker_job_bind it sees exactly A's patients; bound to B exactly B's",
            f"unbound={unb} A={a_cnt}/{a_true} B={b_cnt}/{b_true}",
        )
        act = psql("select count(*) from worker_active_organisations()", who="clinical_worker")
        check(
            "H.9",
            act == psql("select count(*) from organisations where not disabled"),
            "worker_active_organisations() returns exactly the organisations that are not disabled",
            act,
        )
    except RuntimeError as exc:
        check("H.8", False, "worker role check", str(exc))


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# LOGIN: organisation-aware resolution (same e-mail in several hospitals), lockout, uniform answers, legacy enrolment route
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_l(w: World) -> None:
    section(
        "LOGIN: organisation resolution (409 only after password proof, > 3 accounts need org_id), lockout, uniform 401, legacy hand-over path"
    )
    A, B, N1 = w.orgs["A"], w.orgs["B"], w.orgs["N1"]
    op1, op2 = w.ops
    shared_pw = new_password()
    email2 = f"twin.{RUN}@{SYNTH}"
    # same e-mail, same password in A and B
    pa = Person(A, "twin", email2, ["Orderer"], w.tenant_url)
    pb = Person(B, "twin", email2, ["Orderer"], w.tenant_url)
    pa.password = pb.password = shared_pw
    A.people["twin"], B.people["twin"] = pa, pb
    for adm, person in ((A.people["admin"], pa), (B.people["admin"], pb)):
        r = invite_staff(adm, person)
        ok = r.status == 201 and activate_person(w, person, person.token)
        check(
            f"L.1.{person.org.key}",
            ok,
            f"the same address is invited and activated in Hospital {person.org.key} (separate account, own factor)",
        )
        person.user_id = user_id_of(person)
    different = Person(B, "twin2", f"twin2.{RUN}@{SYNTH}", ["Orderer"], w.tenant_url)
    different_a = Person(A, "twin2", different.email, ["Orderer"], w.tenant_url)  # different password in A
    for adm, person in ((A.people["admin"], different_a), (B.people["admin"], different)):
        r = invite_staff(adm, person)
        ok = r.status == 201 and activate_person(w, person, person.token)
        check(
            f"L.2.{person.org.key}",
            ok,
            f"address 2 is invited and activated in Hospital {person.org.key} with its OWN password",
        )
    anon = Client(w.tenant_url, "L-anon")
    # 409 only after password proof
    r = anon.post("/auth/login", {"email": email2, "password": "wrong-" + shared_pw, "totp_code": "123456"})
    wrong = r
    expect_uniform_401(
        "L.3", "twin accounts, WRONG password: the uniform 401 (no hint that two organisations exist)", wrong
    )
    r = anon.post("/auth/login", {"email": email2, "password": shared_pw})
    ok409 = (
        r.status == 409
        and r.detail() == "organisation_choice_required"
        and sorted(o["org_id"] for o in r.json["organisations"]) == sorted([A.org_id, B.org_id])
        and "set-cookie" not in r.headers
    )
    check(
        "L.4",
        ok409,
        "right password in both hospitals, no org_id: 409 organisation_choice_required listing exactly A and B (id + name), no cookie",
        f"{r.status} {r.text[:140]}",
    )
    check(
        "L.4b",
        r.headers.get("cache-control") == "no-store"
        and all(set(o) == {"org_id", "name"} for o in r.json["organisations"]),
        "the 409 is no-store and names only org_id and name",
        str(r.headers.get("cache-control")),
    )
    r = anon.post("/auth/login", {"email": email2, "password": shared_pw, "totp_code": pa.totp})
    check(
        "L.5",
        r.status == 409,
        "the 409 does not depend on the authenticator code (nothing is checked against a factor before the choice)",
        f"{r.status}",
    )
    r = tenant_login(pa, org_id=A.org_id, client=Client(w.tenant_url, "twin-A"))
    check(
        "L.6",
        r.status == 204,
        "resubmitted with org_id = A and A's authenticator code: 204, a session for A",
        f"{r.status}",
    )
    r2 = Client(w.tenant_url, "twin-A-me")
    r2.jar = dict(anon.jar)
    cl = Client(w.tenant_url, "twin-B")
    r = tenant_login(pb, org_id=B.org_id, client=cl)
    me = cl.get("/auth/me", quiet=True) if r.status == 204 else None
    check(
        "L.7",
        r.status == 204 and me is not None and me.json["org_id"] == B.org_id and me.json["user_id"] == pb.user_id,
        "resubmitted with org_id = B and B's code: a session for B's account",
        f"{r.status}",
    )
    r = tenant_login(pa, org_id=B.org_id, client=Client(w.tenant_url, "twin-wrong-org"))
    expect_uniform_401(
        "L.8", "org_id = B with A's authenticator code: the uniform 401 (accounts do not share factors)", r
    )
    r = tenant_login(pa, org_id=N1.org_id, client=Client(w.tenant_url, "twin-n1"))
    expect_uniform_401("L.9", "org_id of a hospital where the address has no account: the uniform 401", r)
    r = tenant_login(pa, org_id=uid(), client=Client(w.tenant_url, "twin-unknown-org"))
    check(
        "L.10",
        r.status == 401 and r.raw == wrong.raw,
        "an org_id that does not exist: the byte-identical uniform 401",
        f"{r.status}",
    )
    # different passwords: the password selects the account
    cl = Client(w.tenant_url, "twin2-B")
    r = cl.post("/auth/login", {"email": different.email, "password": different.password, "totp_code": different.totp})
    me = cl.get("/auth/me", quiet=True) if r.status == 204 else None
    check(
        "L.11",
        r.status == 204 and me.json["org_id"] == B.org_id,
        "same address, DIFFERENT passwords: B's password with B's code logs straight into B (no org_id, no 409)",
        f"{r.status}",
    )
    cl = Client(w.tenant_url, "twin2-A")
    r = cl.post(
        "/auth/login", {"email": different_a.email, "password": different_a.password, "totp_code": different_a.totp}
    )
    me = cl.get("/auth/me", quiet=True) if r.status == 204 else None
    check(
        "L.12",
        r.status == 204 and me.json["org_id"] == A.org_id,
        "A's password with A's code logs straight into A",
        f"{r.status}",
    )
    # more than three accounts
    if not getattr(w, "shared_n1", False):
        check(
            "L.13",
            False,
            "N1 has no pending initial-administrator invitation; the more-than-three case cannot be built (see X.30)",
        )
        return
    N2 = w.org("N2", f"Synthetic Hospital N2 (WP6b {RUN})", f"wp6b-n2-{RUN}")
    r = op2.client.post("/platform/organisations", {"name": N2.name, "org_code": N2.code, "country": "ZZ"})
    N2.org_id = r.json["org_id"]
    quad = N1.people["admin"].email
    big_pw = new_password()
    N1.people["admin"].password = big_pw
    ok = activate_person(w, N1.people["admin"], N1.people["admin"].token)
    check("L.13", ok, "the shared address becomes Hospital N1's initial administrator (account 1 of 4)")
    n2 = Person(N2, "admin", quad, ["Administrator"], w.tenant_url)
    n2.password = big_pw
    N2.people["admin"] = n2
    r = op2.client.post(
        f"/platform/organisations/{N2.org_id}/initial-administrator-invitations",
        {"email": quad, "totp_code": op2.totp()},
    )
    ok = r.status == 201 and activate_person(w, n2, reg(r.json["activation_token"]))
    check("L.14", ok, "the same address is Hospital N2's initial administrator (account 2 of 4)")
    qa = Person(A, "quad", quad, ["Orderer"], w.tenant_url)
    qa.password = big_pw
    qb = Person(B, "quad", quad, ["Orderer"], w.tenant_url)
    qb.password = big_pw
    for adm, person in ((A.people["admin"], qa), (B.people["admin"], qb)):
        r = invite_staff(adm, person)
        ok = r.status == 201 and activate_person(w, person, person.token)
        check(
            f"L.15.{person.org.key}",
            ok,
            f"the same address is a staff member of Hospital {person.org.key} (account {3 if person is qa else 4} of 4)",
        )
    anon = Client(w.tenant_url, "L-quad")
    r = anon.post("/auth/login", {"email": quad, "password": big_pw, "totp_code": "123456"})
    check(
        "L.16",
        r.status == 401 and r.json == UNIFORM_401,
        "four accounts behind one address, right password, NO org_id: the uniform 401 (more than three need org_id)",
        f"{r.status} {r.text[:80]}",
    )
    cl = Client(w.tenant_url, "quad-N2")
    r = tenant_login(n2, org_id=N2.org_id, client=cl)
    check("L.17", r.status == 204, "the same request WITH org_id = N2 and N2's code: 204", f"{r.status}")
    cl = Client(w.tenant_url, "quad-A")
    r = tenant_login(qa, org_id=A.org_id, client=cl)
    check("L.18", r.status == 204, "with org_id = A and A's code: 204", f"{r.status}")

    # timing: informational only
    def median_ms(body: Dict[str, Any], n: int = 3) -> float:
        """Median server time of a FAILED login: the per-minute pacing sleep is taken BEFORE the clock starts, so it is not part of the measurement."""
        samples = []
        probe = Client(w.tenant_url, "timing")
        for _ in range(n):
            PACERS.setdefault(_pacer_key(w.tenant_url, "/auth/login") or "login", Pacer()).wait()
            t0 = time.time()
            probe._once("POST", "/auth/login", body, {}, False, None)
            samples.append((time.time() - t0) * 1000)
        return sorted(samples)[len(samples) // 2]

    wrong = "wrong-x-" + shared_pw
    t_org = median_ms({"email": email2, "password": wrong, "totp_code": "123456", "org_id": A.org_id})
    t_noorg = median_ms({"email": email2, "password": wrong, "totp_code": "123456"})
    t_none = median_ms({"email": f"none.{RUN}@{SYNTH}", "password": wrong, "totp_code": "123456"})
    out(
        f"INFO  login latency of a FAILED attempt (median of 3, this host, bcrypt cost as shipped): with org_id {t_org:.0f} ms; no org_id, two accounts {t_noorg:.0f} ms; no org_id, unknown address {t_none:.0f} ms"
    )
    check(
        "L.19",
        abs(t_noorg - t_none) < max(150.0, 0.5 * t_none),
        "no org_id: an address with two accounts and an unknown address cost the same (three bcrypt operations either way)",
        f"{t_noorg:.0f} ms vs {t_none:.0f} ms",
    )
    # lockout
    locker = A.people["locker"]
    wrong_pw = "wrong-" + locker.password
    answers = []
    for i in range(5):
        r = locker.client.__class__(w.tenant_url, "L-lock").post(
            "/auth/login", {"email": locker.email, "password": wrong_pw, "totp_code": "123456", "org_id": A.org_id}
        )
        answers.append(r.status)
    check("L.20", answers == [401] * 5, "five wrong passwords: five uniform 401s", str(answers))
    r = tenant_login(locker, org_id=A.org_id, client=Client(w.tenant_url, "L-lock2"))
    locked_until = psql(f"select locked_until is not null from users where user_id = '{locker.user_id}'")
    check(
        "L.21",
        r.status == 401 and r.json == UNIFORM_401 and locked_until == "t",
        "the sixth attempt with the RIGHT password and a valid code is refused with the same uniform 401 (locked); locked_until is set",
        f"{r.status} locked={locked_until}",
    )
    r = A.people["admin"].client.post(f"/admin/users/{locker.user_id}/unlock", {})
    check("L.22", r.status == 204, "the Administrator unlocks the account: 204", f"{r.status}")
    r = tenant_login(locker, org_id=A.org_id, client=Client(w.tenant_url, "L-lock3"))
    check("L.23", r.status == 204, "the unlocked person logs in", f"{r.status}")
    # enrolment route: org_id still required (documented limitation), and request hygiene
    r = anon.post(
        "/auth/enrol-second-factor/begin", {"email": email2, "password": shared_pw, "enrolment_code": "x" * 20}
    )
    check(
        "L.24",
        r.status == 422,
        "LIMITATION (documented): POST /auth/enrol-second-factor/begin still requires org_id (422 without it)",
        f"{r.status}",
    )
    r = anon.post("/auth/login", {"email": email2})
    check(
        "L.25",
        r.status == 422 and "input" not in r.text,
        "a malformed login (password missing): 422 WITHOUT an `input` echo of the request body (NoEchoRoute)",
        f"{r.status}",
    )
    # legacy hand-over path (D11, deprecated): the Administrator chooses a password, the person has no factor and must be enrolled
    admin = A.people["admin"]
    legacy_email = f"legacy.{RUN}@{SYNTH}"
    legacy_pw = new_password()
    r = admin.client.post(
        "/admin/users", {"email": legacy_email, "password": legacy_pw, "full_name": "Synthetic Legacy"}
    )
    check(
        "L.26",
        r.status == 201,
        "DEPRECATED hand-over route: POST /admin/users creates an account whose password the Administrator chose",
        f"{r.status} {r.text[:80]}",
    )
    leg_id = (r.json or {}).get("user_id", "")
    row = (
        psql(f"select password_reset_required, totp_secret is null from users where user_id = '{leg_id}'")
        if leg_id
        else ""
    )
    check("L.27", row == "t|t", "database check: password_reset_required true, no authenticator", row)
    r = anon.post("/auth/login", {"email": legacy_email, "password": legacy_pw, "org_id": A.org_id})
    check(
        "L.28",
        r.status == 403 and r.detail() == "second_factor_enrolment_required",
        "the legacy account's login is refused 403 second_factor_enrolment_required (mandatory MFA; only after the password verified)",
        f"{r.status} {r.detail()}",
    )
    r = admin.client.post(f"/admin/users/{leg_id}/mfa-enrolment-code", {})
    code = reg((r.json or {}).get("enrolment_code") or (r.json or {}).get("code") or "")
    check(
        "L.29",
        r.status in (200, 201) and bool(code),
        "the Administrator issues a one-time MFA enrolment code (shown once)",
        f"{r.status} keys={sorted((r.json or {}).keys())}",
    )
    if code:
        r = anon.post(
            "/auth/enrol-second-factor/begin",
            {"email": legacy_email, "org_id": A.org_id, "password": legacy_pw, "enrolment_code": code},
        )
        check(
            "L.30",
            r.status == 200 and "secret" in (r.json or {}),
            "enrol-second-factor/begin (password + code + org_id): authenticator secret issued, nothing stored",
            f"{r.status}",
        )
        if r.status == 200:
            sec, tk = reg(r.json["secret"]), reg(r.json["ticket"])
            newpw = new_password()
            r = anon.post(
                "/auth/enrol-second-factor/complete",
                {
                    "email": legacy_email,
                    "org_id": A.org_id,
                    "password": legacy_pw,
                    "enrolment_code": code,
                    "ticket": tk,
                    "totp_code": (lambda sec=sec: reg(TOTP.code(sec))),
                },
            )
            check(
                "L.31",
                r.status in (400, 401, 403, 422),
                "completing WITHOUT the required new password is refused (the account has password_reset_required)",
                f"{r.status} {r.detail()}",
            )
            r = anon.post(
                "/auth/enrol-second-factor/begin",
                {"email": legacy_email, "org_id": A.org_id, "password": legacy_pw, "enrolment_code": code},
            )
            if r.status == 200:
                sec, tk = reg(r.json["secret"]), reg(r.json["ticket"])
                r = anon.post(
                    "/auth/enrol-second-factor/complete",
                    {
                        "email": legacy_email,
                        "org_id": A.org_id,
                        "password": legacy_pw,
                        "enrolment_code": code,
                        "ticket": tk,
                        "totp_code": (lambda sec=sec: reg(TOTP.code(sec))),
                        "new_password": newpw,
                    },
                )
                check(
                    "L.32",
                    r.status == 204,
                    "with a new password the enrolment completes: 204 and a session",
                    f"{r.status} {r.detail()}",
                )
                row = psql(
                    f"select password_reset_required, totp_secret is not null from users where user_id = '{leg_id}'"
                )
                check("L.33", row == "f|t", "database check: password_reset_required cleared, factor enrolled", row)
                r = anon.get("/auth/me")
                check(
                    "L.34",
                    r.status == 200 and r.json["user_id"] == leg_id,
                    "the enrolment session works",
                    f"{r.status}",
                )
                r = anon.post(
                    "/auth/enrol-second-factor/begin",
                    {"email": legacy_email, "org_id": A.org_id, "password": newpw, "enrolment_code": code},
                )
                check(
                    "L.35",
                    r.status in (400, 401, 403),
                    "the enrolment code is single use (replay refused)",
                    f"{r.status}",
                )


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# SCENARIO G: a suspended organisation loses access at once; reactivation needs two operators
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_g(w: World) -> None:
    section(
        "SCENARIO G: suspension ends every session at once; uniform refusal; two-operator reactivation restores access"
    )
    A, B = w.orgs["A"], w.orgs["B"]
    op1, op2 = w.ops
    a_live = [A.people[k] for k in ("admin", "interp", "appr", "orderer", "lab", "both")]
    live_before = [whoami(p).status for p in a_live]
    b_before = whoami(B.people["admin"]).status
    check(
        "G.0",
        live_before == [200] * len(a_live) and b_before == 200,
        "before the suspension every Hospital A session and Hospital B's administrator session answers 200",
        f"{live_before} / {b_before}",
    )
    sess = int(
        psql(
            f"select count(*) from sessions where org_id = '{A.org_id}' and terminated_at is null and expires_at > now()"
        )
    )
    pend_token = next((p.token for p in A.people.values() if p.label == "x-revoke"), None)
    r = op1.client.post(
        f"/platform/organisations/{A.org_id}/suspension",
        {"reason": "WP6b scenario G: synthetic suspension", "totp_code": op1.totp()},
    )
    check(
        "G.1",
        r.status == 200 and r.json.get("sessions_terminated") == sess and sess >= 6,
        f"operator 1 suspends Hospital A (fresh code): 200 and sessions_terminated = the {sess} live sessions counted in the database",
        f"{r.status} {r.text[:80]}",
    )
    check("G.2", org_status(w, A) == "suspended", "operator view: Hospital A is suspended", org_status(w, A))
    after = [whoami(p).status for p in a_live]
    bodies = {whoami(p).text for p in a_live}
    check(
        "G.3",
        after == [401] * len(a_live) and bodies == {json.dumps(UNIFORM_401, separators=(",", ":"))},
        "IMMEDIATELY after: every existing Hospital A session is refused with the uniform 401",
        f"{after}",
    )
    check("G.4", whoami(B.people["admin"]).status == 200, "Hospital B's administrator session is unaffected (200)", "")
    unknown = w.anon.post(
        "/auth/login", {"email": f"nobody.{RUN}@{SYNTH}", "password": new_password(), "totp_code": "123456"}
    )
    r = tenant_login(A.people["admin"], client=Client(w.tenant_url, "A.admin-suspended"))
    check(
        "G.5",
        r.status == 401 and r.raw == unknown.raw,
        "login by Hospital A's administrator (right password, right code, no org_id) is the byte-identical uniform 401",
        f"{r.status}",
    )
    r = tenant_login(A.people["admin"], org_id=A.org_id, client=Client(w.tenant_url, "A.admin-suspended2"))
    check(
        "G.6",
        r.status == 401 and r.raw == unknown.raw,
        "the same WITH org_id = A: byte-identical uniform 401",
        f"{r.status}",
    )
    if pend_token:
        r = w.anon.post("/auth/activate/inspect", {"token": pend_token})
        check(
            "G.7",
            r.status == 400,
            "a pending invitation of the suspended hospital cannot be inspected or activated (generic 400)",
            f"{r.status}",
        )
    r = op1.client.post(f"/platform/organisations/{A.org_id}/suspension", {"reason": "again", "totp_code": op1.totp()})
    check(
        "G.8",
        r.status == 409 and r.detail() == "organisation_status_unchanged",
        "suspending an already suspended hospital: 409 organisation_status_unchanged",
        f"{r.status} {r.detail()}",
    )
    # worker role: a suspended organisation cannot be bound
    try:
        psql(f"select worker_job_bind('wp6b-g-a-{RUN}', '{A.org_id}')", who="clinical_worker")
        check("G.9", False, "worker_job_bind refuses a suspended organisation", "it ALLOWED the bind")
    except RuntimeError as exc:
        check(
            "G.9",
            "no such active organisation" in str(exc),
            "worker role (database level): worker_job_bind on the suspended Hospital A is refused (28000 no such active organisation)",
            str(exc)[:100],
        )
    active = psql(
        "select count(*) from worker_active_organisations() where org_id = '" + A.org_id + "'", who="clinical_worker"
    )
    check("G.10", active == "0", "worker_active_organisations() no longer lists Hospital A", active)
    # reactivation: two operators
    r = op2.client.post(
        f"/platform/organisations/{A.org_id}/reactivation", {"reason": "WP6b: no request made", "totp_code": op2.totp()}
    )
    check(
        "G.11",
        r.status == 403 and r.detail() == "reactivation_needs_request",
        "reactivation without a prior request: 403 reactivation_needs_request",
        f"{r.status} {r.detail()}",
    )
    r = op1.client.post(
        f"/platform/organisations/{A.org_id}/reactivation-requests",
        {"reason": "WP6b: request by operator 1", "totp_code": op1.totp()},
    )
    check("G.12", r.status == 204, "operator 1 requests the reactivation (fresh code): 204", f"{r.status} {r.detail()}")
    r = op1.client.post(
        f"/platform/organisations/{A.org_id}/reactivation",
        {"reason": "WP6b: operator 1 approving own request", "totp_code": op1.totp()},
    )
    check(
        "G.13",
        r.status == 403 and r.detail() == "two_person_rule",
        "the SAME operator cannot approve their own request: 403 two_person_rule",
        f"{r.status} {r.detail()}",
    )
    check("G.13b", org_status(w, A) == "suspended", "still suspended", org_status(w, A))
    r = op2.client.post(
        f"/platform/organisations/{A.org_id}/reactivation",
        {"reason": "WP6b: operator 2 approves", "totp_code": op2.totp()},
    )
    check(
        "G.14",
        r.status == 200 and r.json["status"] == "active",
        "the OTHER operator approves (fresh code): 200, Hospital A is active (it has an active Administrator)",
        f"{r.status} {r.detail()} {r.text[:80]}",
    )
    after = [whoami(p).status for p in a_live]
    check(
        "G.15",
        after == [401] * len(a_live),
        "reactivation does NOT revive the old sessions (401): everyone must log in again",
        f"{after}",
    )
    cl = Client(w.tenant_url, "A.admin-back")
    r = tenant_login(A.people["admin"], client=cl)
    check(
        "G.16",
        r.status == 204,
        "Hospital A's administrator logs in again (no org_id needed: one account behind the address)",
        f"{r.status}",
    )
    if r.status == 204:
        A.people["admin"].client = cl
        r = cl.get("/admin/users?limit=200")
        check(
            "G.17",
            r.status == 200 and A.people["orderer"].user_id in r.text,
            "and sees the unchanged staff list (nothing was lost by the suspension)",
            f"{r.status}",
        )
    try:
        got = psql(f"select worker_job_bind('wp6b-g-a2-{RUN}', '{A.org_id}')", who="clinical_worker")
        check("G.18", bool(got), "worker_job_bind on Hospital A works again after reactivation", got[:36])
    except RuntimeError as exc:
        check("G.18", False, "worker_job_bind after reactivation", str(exc)[:100])
    r = op1.client.get("/platform/audit?limit=300")
    names = {i["action"] for i in r.json["items"]} if r.status == 200 else set()
    check(
        "G.19",
        {"organisation_suspended", "organisation_reactivated"} <= names,
        "the platform audit trail holds organisation_suspended and organisation_reactivated rows naming the operators",
        ",".join(sorted(n for n in names if "organisation" in n)),
    )
    rows = psql(
        f"select action, outcome, (details->>'sessions_terminated') from audit_log where org_id = '{A.org_id}' and action in ('organisation_suspended','organisation_reactivated','organisation_reactivation_requested') order by log_id"
    )
    out("NOTE  audit rows for the suspension cycle: " + rows.replace("\n", " ; "))


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# P: operator management (propose / approve by a different operator_admin, activation, support agent limits, disable)
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_p(w: World) -> None:
    section(
        "P: operator management: a third operator is proposed by one support admin and approved by ANOTHER; a support agent's limits; disabling"
    )
    op1, op2 = w.ops
    email = f"operator.three.{RUN}@{SYNTH}"
    r = op1.client.post(
        "/platform/operators",
        {"email": email, "display_name": "Operator Three (synthetic)", "role": "support_agent", "totp_code": op1.totp},
    )
    new_id = (r.json or {}).get("operator_id", "")
    check(
        "P.1",
        r.status == 201 and r.json.get("status") == "pending_activation",
        "support admin 1 proposes a support agent: 201 pending_activation, and no activation code is issued",
        f"{r.status} {r.text[:80]}",
    )
    r = op1.client.post(f"/platform/operators/{new_id}/approval", {"totp_code": op1.totp})
    check(
        "P.2",
        r.status == 403 and r.detail() == "two_person_rule",
        "the proposer cannot approve their own proposal: 403 two_person_rule",
        f"{r.status} {r.detail()}",
    )
    r = op1.client.post(f"/platform/operators/{new_id}/activation-code", {"totp_code": op1.totp})
    check(
        "P.3",
        r.status == 409 and r.detail() == "operator_not_awaiting_activation",
        "no activation code can be issued before the approval: 409 operator_not_awaiting_activation",
        f"{r.status} {r.detail()}",
    )
    r = op2.client.post(f"/platform/operators/{new_id}/approval", {"totp_code": op2.totp})
    check("P.4", r.status == 204, "the OTHER support admin approves: 204", f"{r.status} {r.detail()}")
    r = op2.client.post(f"/platform/operators/{new_id}/activation-code", {"totp_code": op2.totp})
    code = reg((r.json or {}).get("activation_code"))
    check(
        "P.5",
        r.status == 201 and bool(code) and r.headers.get("cache-control") == "no-store",
        "a support admin issues the activation code (shown once, no-store)",
        f"{r.status} {r.detail()}",
    )
    op3 = Operator("op3", email, new_id, code or "", w.platform_url)
    op3.client = Client(w.platform_url, "op3")
    begin = op3.client.post(
        "/platform/auth/activate/begin", {"email": email, "activation_code": code, "password": op3.password}
    )
    ok = begin.status == 200
    if ok:
        op3.secret = reg(begin.json["secret"])
        reg(begin.json["ticket"])
        r = op3.client.post(
            "/platform/auth/activate/complete",
            {
                "email": email,
                "activation_code": code,
                "password": op3.password,
                "ticket": begin.json["ticket"],
                "totp_code": op3.totp,
            },
        )
        ok = r.status == 204
    check("P.6", ok, "the new operator activates with their OWN password and authenticator: 204 + session")
    if not ok:
        return
    r = op3.client.get("/platform/operators")
    check(
        "P.7",
        r.status == 403 and r.detail() == "role_not_permitted",
        "a support agent cannot list operators: 403 role_not_permitted",
        f"{r.status} {r.detail()}",
    )
    r = op3.client.post(
        "/platform/operators",
        {"email": f"x.{RUN}@{SYNTH}", "display_name": "x", "role": "support_agent", "totp_code": op3.totp},
    )
    check("P.8", r.status == 403, "a support agent cannot propose operators: 403", f"{r.status} {r.detail()}")
    r = op3.client.get("/platform/organisations?limit=5")
    check(
        "P.9",
        r.status == 200,
        "a support agent can read the organisation list (operator acts on hospitals need no support admin)",
        str(r.status),
    )
    r = op1.client.post(
        f"/platform/operators/{op1.operator_id}/disabled", {"disabled": True, "reason": "self", "totp_code": op1.totp}
    )
    check("P.10", r.status == 403, "a support admin cannot disable themselves: 403", f"{r.status} {r.detail()}")
    r = op1.client.post(
        f"/platform/operators/{new_id}/disabled", {"disabled": True, "reason": "WP6b scenario P", "totp_code": op1.totp}
    )
    check(
        "P.11",
        r.status == 200 and "sessions_terminated" in r.json,
        "support admin 1 disables the third operator: 200 with the sessions ended",
        f"{r.status} {r.text[:60]}",
    )
    r = op3.client.get("/platform/auth/me")
    check(
        "P.12",
        r.status == 401 and r.json == UNIFORM_401,
        "the disabled operator's session is refused at once (uniform 401)",
        str(r.status),
    )
    r = Client(w.platform_url, "op3-login").post(
        "/platform/auth/login", {"email": email, "password": op3.password, "totp_code": op3.totp}
    )
    check(
        "P.13",
        r.status == 401 and r.json == UNIFORM_401,
        "the disabled operator cannot log in (uniform 401)",
        str(r.status),
    )
    rows = psql(
        "select action from audit_log where action like 'platform_operator%' or action like 'platform_%' group by 1 order by 1"
    )
    out("NOTE  platform audit actions seen after the run: " + rows.replace("\n", ", "))


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# T: the per-source throttle (10 attempts per 60 seconds per process) answers 429 with Retry-After on both services
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def scenario_t(w: World) -> None:
    section("T: per-source throttle: 429 + Retry-After after 10 attempts in a minute (both services)")
    for name, base, path in (
        ("tenant", w.tenant_url, "/auth/login"),
        ("platform", w.platform_url, "/platform/auth/login"),
    ):
        probe = Client(base, f"throttle-{name}")
        time.sleep(61)  # let any earlier window of this route class expire first
        statuses, retry = [], None
        for _ in range(14):
            body = {"email": f"nobody.{RUN}@{SYNTH}", "password": "wrong-" + RUN + "-x", "totp_code": "123456"}
            r = probe._once("POST", path, body, {}, False, None)  # deliberately NOT paced
            statuses.append(r.status)
            if r.status == 429:
                retry = retry or r.headers.get("retry-after")
        first = statuses.index(429) + 1 if 429 in statuses else None
        check(
            f"T.{name}",
            statuses[:10] == [401] * 10 and first is not None and first <= 12 and bool(retry),
            f"{name}: the first 10 wrong logins from one source are 401, then 429 with Retry-After ({retry}s); first 429 at attempt {first}",
            str(statuses),
        )
        out(f"INFO  {name} throttle sequence: {statuses}")
    time.sleep(61)  # leave the windows empty for whatever runs next


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# Z: which database role each service used, response headers the application sets, and the log-leak check
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class RoleWatcher(threading.Thread):
    """Polls pg_stat_activity (as the owner, over the local socket, which has no client address) and records every (client address, role) pair seen during the run."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.seen: Dict[Tuple[str, str], int] = {}
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                rows = psql(
                    "select coalesce(client_addr::text, ''), usename from pg_stat_activity where datname = 'clinical' and client_addr is not null"
                )
                for line in rows.splitlines():
                    addr, _, user = line.partition("|")
                    addr = addr.split("/")[0]
                    self.seen[(addr, user)] = self.seen.get((addr, user), 0) + 1
            except Exception:
                pass
            self.stop.wait(0.4)


WATCHER: Optional[RoleWatcher] = None


def container_ips(name: str) -> List[str]:
    done = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", name],
        capture_output=True,
        text=True,
    )
    return done.stdout.split()


def scenario_z(w: World) -> None:
    section("Z: database roles per service, application-set headers, log-leak check")
    args = w.args
    containers = [c for c in args.containers.split(",") if c]
    if WATCHER is not None:
        WATCHER.stop.set()
        WATCHER.join(timeout=5)
        api = next((c for c in containers if c.endswith("clinical-api-1")), None)
        plat = next((c for c in containers if c.endswith("clinical-platform-1")), None)
        if api and plat:
            api_ips, plat_ips = set(container_ips(api)), set(container_ips(plat))
            by_api = sorted({u for (a, u) in WATCHER.seen if a in api_ips})
            by_plat = sorted({u for (a, u) in WATCHER.seen if a in plat_ips})
            others = sorted({(a, u) for (a, u) in WATCHER.seen if a not in api_ips | plat_ips})
            out(
                f"INFO  roles observed from the tenant API container {sorted(api_ips)}: {by_api}; from the platform container {sorted(plat_ips)}: {by_plat}; other clients: {others}"
            )
            check(
                "Z.1",
                by_plat == ["clinical_platform"],
                "the platform service connected to the database ONLY as clinical_platform (every connection seen during the run)",
                str(by_plat),
            )
            check(
                "Z.2",
                set(by_api) == {"clinical_web", "clinical_auth"},
                "the tenant API connected ONLY as clinical_web and clinical_auth (never the owner, clinical_app, retention or platform)",
                str(by_api),
            )
            check(
                "Z.3",
                not others,
                "no other client address connected to the application database during the run",
                str(others),
            )
    # headers the application sets
    per_path: Dict[Tuple[str, str], set] = {}
    server_headers = set()
    for e in REQUEST_LOG:
        per_path.setdefault((e["base"], e["path"]), set()).add((e["cache_control"] or "-"))
        if e["server_header"]:
            server_headers.add(e["server_header"])
    check("Z.4", not server_headers, "no response carries a Server header (--no-server-header)", str(server_headers))
    nostore_t = sorted(
        {
            p
            for (b, p), v in per_path.items()
            if b.endswith(str(urllib.parse.urlparse(w.tenant_url).port)) and "no-store" in v
        }
    )
    others_t = sorted(
        {
            p
            for (b, p), v in per_path.items()
            if b.endswith(str(urllib.parse.urlparse(w.tenant_url).port)) and "no-store" not in v
        }
    )
    nostore_p = sorted(
        {
            p
            for (b, p), v in per_path.items()
            if b.endswith(str(urllib.parse.urlparse(w.platform_url).port)) and "no-store" in v
        }
    )
    others_p = sorted(
        {
            p
            for (b, p), v in per_path.items()
            if b.endswith(str(urllib.parse.urlparse(w.platform_url).port)) and "no-store" not in v
        }
    )
    out("INFO  tenant paths that answered with Cache-Control: no-store: " + ", ".join(nostore_t))
    out(
        f"INFO  tenant paths exercised whose responses carried NO Cache-Control from the application (the proxy must add it): {len(others_t)}"
    )
    out(
        "INFO  platform paths with Cache-Control: no-store: "
        + ", ".join(nostore_p)
        + " ; platform paths WITHOUT it: "
        + ", ".join(others_p)
    )
    unexpected = [
        p
        for p in nostore_t
        if p
        not in (
            "/auth/activate/inspect",
            "/auth/activate/begin",
            "/auth/activate/complete",
            "/auth/password-reset/complete",
            "/admin/invitations",
            "/admin/invitations/{id}/resend",
            "/admin/users/{id}/password-reset-invitation",
            "/auth/login",
            # a malformed-request 422 of any `NoEchoRoute` router (route_classes.py) is built with `Cache-Control: no-store` (final-tree campaign, C2): these
            # two paths answered such a 422 during the run
            "/admin/organisation",
            "/auth/enrol-second-factor/begin",
        )
    ]
    check(
        "Z.5",
        not unexpected,
        "the tenant application sets Cache-Control: no-store only on the token routes, the invitation create/resend and password-reset-invitation routes, the 409 login answer and the malformed-request 422 of the NoEchoRoute routers",
        str(unexpected),
    )
    check(
        "Z.6",
        all(p in nostore_p for p in nostore_p)
        and not [p for p in others_p if p not in ("/healthz", "/readyz", "/admin/users")],
        "every platform route that served a request (except /healthz, /readyz and the unknown path) answered Cache-Control: no-store",
        str(others_p),
    )
    # the leak check
    secrets = [x for x in SECRETS if len(x) >= 12]
    leaks_found = []
    checked = 0
    for c in containers:
        done = subprocess.run(["docker", "logs", c], capture_output=True, text=True)
        text = done.stdout + done.stderr
        checked += 1
        for v in secrets:
            if v in text:
                leaks_found.append(
                    f"{c}: a registered secret (#{SECRETS.index(v)}, {len(v)} chars) appears in the container log"
                )
    check(
        "Z.7",
        not leaks_found,
        f"log-leak check: {len(secrets)} secret values used in this run (passwords, one-time tokens, activation codes, TOTP secrets, tickets, backup codes, session tokens) are in NONE of {checked} containers' `docker logs`",
        "; ".join(leaks_found[:3]),
    )
    sample = (
        subprocess.run(["docker", "logs", "--tail", "400", containers[0]], capture_output=True, text=True)
        if containers
        else None
    )
    if sample:
        lines = (sample.stdout + sample.stderr).splitlines()
        sensitive = [line for line in lines if re.search(r"(token|password|activation)=", line, re.I)]
        check(
            "Z.8",
            not sensitive,
            "the access log carries no `token=`, `password=` or `activation=` text",
            f"{len(sensitive)} lines",
        )


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# main
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

SCENARIOS: List[Tuple[str, Any]] = []  # (key, function), filled in at the end of the module


def save_state(path: str, world: "World") -> None:
    """Development aid: pickle the world (it holds every account's secrets: mode 600, to be deleted)."""
    import pickle

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        pickle.dump((world, list(SECRETS), dict(TOTP.last)), handle)


def main(argv: Optional[List[str]] = None) -> int:
    global DB_CONTAINER
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant", required=True, help="tenant service base URL, e.g. http://127.0.0.1:18100")
    parser.add_argument("--platform", required=True, help="platform service base URL, e.g. http://127.0.0.1:18101")
    parser.add_argument("--material", required=True, help="JSON written after the two-custodian bootstrap")
    parser.add_argument("--db-container", help="the bundled database container (docker exec psql as the owner)")
    parser.add_argument(
        "--containers",
        default="",
        help="comma-separated containers whose `docker logs` are searched for every secret used",
    )
    parser.add_argument("--evidence", default=".", help="directory for the JSON report (it holds no secret)")
    parser.add_argument("--secrets-out", help="file (mode 600) receiving every secret value used; delete it afterwards")
    parser.add_argument("--only", default="", help="comma-separated scenario keys to run (default: all)")
    parser.add_argument(
        "--dev-fast",
        action="store_true",
        help="development only: do not pace requests under the services' per-minute throttle",
    )
    parser.add_argument(
        "--state",
        help="development only: pickle file (mode 600; holds secrets) to save the world to after the run; with --resume it is loaded first",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="development only: load --state and run only the scenarios named by --only",
    )
    args = parser.parse_args(argv)
    _loopback(args.tenant)
    _loopback(args.platform)
    DB_CONTAINER = args.db_container
    if args.dev_fast:
        Pacer.wait = lambda self: None  # type: ignore[method-assign]
    material = json.load(open(args.material))
    world = World(args, material)
    global WATCHER
    if args.db_container and not args.resume:
        WATCHER = RoleWatcher()
        WATCHER.start()
    if args.resume and args.state and os.path.exists(args.state):
        import pickle

        with open(args.state, "rb") as handle:
            saved = pickle.load(handle)  # noqa: S301  (development aid: reads only the mode-600 file this script itself wrote)
        world, saved_secrets, saved_totp = saved
        world.args = args
        SECRETS.extend(x for x in saved_secrets if x not in SECRETS)
        TOTP.last.update(saved_totp)
    wanted = [s for s in args.only.split(",") if s]
    started = time.time()
    try:
        for key, fn in SCENARIOS:
            if wanted and key not in wanted:
                continue
            fn(world)
            if args.state:
                save_state(args.state, world)
    except SystemExit as exc:
        out(f"ABORT {exc}")
        check("HARNESS", False, "the run aborted before completion", str(exc))
    except Exception as exc:  # a harness error is a failed run, never a silent pass
        import traceback

        out(scrub(traceback.format_exc()))
        check("HARNESS", False, "unexpected exception in the harness", f"{type(exc).__name__}: {exc}")
    elapsed = time.time() - started
    if args.state:
        save_state(args.state, world)
    if args.secrets_out:
        fd = os.open(args.secrets_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(SECRETS) + "\n")
    os.makedirs(args.evidence, exist_ok=True)
    report = {
        "passed": _PASS,
        "failed": _FAIL,
        "seconds": round(elapsed, 1),
        "totp_waits": TOTP.waits,
        "pacing_seconds": round(sum(p.slept for p in PACERS.values()), 1),
        "requests": len(REQUEST_LOG),
        "checks": RESULTS,
        "findings": FINDINGS,
    }
    with open(os.path.join(args.evidence, "scenarios_report.json"), "w") as handle:
        json.dump(report, handle, indent=1)
    section("SUMMARY")
    out(
        f"checks: {_PASS} passed, {_FAIL} failed; {len(REQUEST_LOG)} HTTP requests; {round(elapsed)}s ({TOTP.waits} waits for the authenticator clock)"
    )
    for f in FAILED_IDS():
        out(f"  FAILED {f}")
    return 1 if _FAIL else 0


def FAILED_IDS() -> List[str]:
    return [r["id"] for r in RESULTS if not r["ok"]]


SCENARIOS.extend(
    [
        ("A", scenario_a),
        ("B", scenario_b),
        ("C", scenario_c),
        ("D", scenario_d),
        ("X", scenario_x),
        ("S", scenario_s),
        ("E", scenario_e),
        ("F", scenario_f),
        ("H", scenario_h),
        ("L", scenario_l),
        ("G", scenario_g),
        ("P", scenario_p),
        ("T", scenario_t),
        ("Z", scenario_z),
    ]
)

if __name__ == "__main__":
    sys.exit(main())
