#!/usr/bin/env python3
"""
scripts/onboarding_demo_seed.py
───────────────────────────────
Creates TWO SYNTHETIC DEMONSTRATION HOSPITALS, each with its administrator and a small staff, through the PUBLIC HTTP APIs of a running GEPER Compose stack
(the platform service and the tenant service of docker-compose.clinical.yml, profiles with-db + platform). No direct SQL, no database connection, no secret
file of the stack: the same calls a real operator and a real hospital administrator would make. Standard library only.

    python3 scripts/onboarding_demo_seed.py --i-understand-this-is-synthetic \\
        --platform http://127.0.0.1:18101 --tenant http://127.0.0.1:18100 \\
        --operator-file operator.json  --out demo_credentials.json

THE OPERATOR. One ACTIVE platform operator is needed (a `support_admin` or `support_agent`, the names since migration 0054; the two-custodian bootstrap and activation are documented in
docs/onboarding/PLATFORM_OPERATOR_GUIDE.md). Give it as `--operator-file`, a JSON file {"email": ..., "password": ..., "totp_secret": ...} (the base32 secret of the
operator's authenticator), or, for a stack that has just been bootstrapped, `--activate-from bootstrap_material.json` (the activation code printed by
`python -m clinical.platform_bootstrap`), in which case the script activates the FIRST operator itself with a random password and authenticator and writes
those credentials to the `--out` file. No secret is accepted on the command line or printed.

WHAT IT CREATES (everything labelled synthetic: the organisation names start with "[SYNTHETIC DEMO]", the e-mail addresses end in `.invalid`, the external
reference is `SYNTHETIC-DEMO-<run>`):
    two hospitals, registered by the operator; each hospital's initial Administrator invited by the operator (fresh authenticator code) and activated;
    then, as that Administrator, an Orderer, a Lab technician, an Interpreter, an Approver (with the step-up code and a basis) and an Auditor, each invited and activated.
`--out` receives, in a file of mode 600, every demo account's e-mail, password and authenticator secret (the person must log in with a code, so the secret is
part of the account). Treat that file as the demo's only credential store and delete it with the stack.

WHAT IT REFUSES. Without `--i-understand-this-is-synthetic` it does nothing and exits 2. A base URL whose host is not loopback (127.0.0.1, ::1, localhost) or whose
scheme is not http exits 2: this is a laboratory tool for a local scratch stack, never for a hospital deployment. An organisation name that already exists is
reported and nothing further is done for it (no deletion, no overwrite).

Exit code: 0 all accounts created and activated; 1 any step failed; 2 refused before any request.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import struct
import sys
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

LABEL = "[SYNTHETIC DEMO]"
STAFF = [
    ("orderer", "Orderer"),
    ("lab", "Lab technician"),
    ("interpreter", "Interpreter"),
    ("approver", "Approver"),
    ("auditor", "Auditor"),
]
BASIS = "Synthetic demo basis: fictional board-certified clinical geneticist (no real licence)"


def refuse(message: str) -> "None":
    print(f"onboarding_demo_seed: REFUSED: {message}", file=sys.stderr)
    raise SystemExit(2)


def loopback(url: str) -> Tuple[str, int]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1") or not parsed.port:
        refuse(
            f"{url!r} is not an http://127.0.0.1:PORT (loopback) base URL; this tool never talks to a remote or TLS endpoint"
        )
    return str(parsed.hostname), int(parsed.port)


def totp_code(secret_b32: str, step: int) -> str:
    padded = secret_b32.strip().replace(" ", "").upper()
    padded += "=" * (-len(padded) % 8)
    digest = hmac.new(base64.b32decode(padded), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


class Authenticator:
    """Codes with strictly rising steps per secret (the servers refuse a replayed step and accept one step either side of their clock)."""

    def __init__(self) -> None:
        self.last: Dict[str, int] = {}

    def code(self, secret: str) -> str:
        now_step = int(time.time()) // 30
        step = max(now_step, self.last.get(secret, -1) + 1)
        if step > now_step + 1:
            time.sleep(min(max((step - 1) * 30 + 0.4 - time.time(), 0), 32))
        self.last[secret] = step
        return totp_code(secret, step)


_WINDOWS: Dict[Tuple[str, int], List[float]] = {}


class Http:
    def __init__(self, base: str) -> None:
        self.host, self.port = loopback(base)
        self.jar: Dict[str, str] = {}

    def call(self, method: str, path: str, body: Optional[dict] = None, *, throttled: bool = False) -> Tuple[int, Any]:
        if throttled:  # the services allow 10 unauthenticated calls per minute per source: stay under it (one shared window per service, however many clients)
            calls = _WINDOWS.setdefault((self.host, self.port), [])
            now = time.time()
            calls[:] = [t for t in calls if now - t < 60]
            if len(calls) >= 8:
                time.sleep(60 - (now - calls[0]) + 0.5)
            calls.append(time.time())
        if body is not None:
            body = {k: (v() if callable(v) else v) for k, v in body.items()}
        conn = http.client.HTTPConnection(self.host, self.port, timeout=60)
        try:
            headers = {"Accept": "application/json"}
            payload = None
            if body is not None:
                payload = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            if self.jar:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            for cookie in resp.msg.get_all("Set-Cookie") or []:
                name, _, rest = cookie.partition("=")
                self.jar[name] = rest.split(";", 1)[0]
            try:
                data = json.loads(raw) if raw else None
            except ValueError:
                data = None
            return resp.status, data
        finally:
            conn.close()


def must(step: str, got: Tuple[int, Any], ok: Tuple[int, ...]) -> Any:
    status, data = got
    if status not in ok:
        detail = data.get("detail") if isinstance(data, dict) else ""
        raise RuntimeError(f"{step}: HTTP {status} {detail if isinstance(detail, str) else ''}")
    print(f"  ok    {step} ({status})", flush=True)
    return data


def password() -> str:
    return "Demo-" + secrets.token_urlsafe(16) + "-x9"


def activate_invitee(tenant_url: str, token: str, pw: str, name: str, auth: Authenticator) -> Tuple[Http, str]:
    client = Http(tenant_url)
    must("inspect invitation", client.call("POST", "/auth/activate/inspect", {"token": token}, throttled=True), (200,))
    begin = must(
        "activate/begin",
        client.call(
            "POST", "/auth/activate/begin", {"token": token, "password": pw, "full_name": name}, throttled=True
        ),
        (200,),
    )
    secret = begin["secret"]
    must(
        "activate/complete",
        client.call(
            "POST",
            "/auth/activate/complete",
            {
                "token": token,
                "password": pw,
                "full_name": name,
                "ticket": begin["ticket"],
                "totp_code": lambda: auth.code(secret),
            },
            throttled=True,
        ),
        (204,),
    )
    return client, secret


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--i-understand-this-is-synthetic",
        action="store_true",
        help="required: confirms this creates SYNTHETIC demonstration data on a LOCAL scratch stack",
    )
    parser.add_argument("--platform", required=True, help="platform service base URL (loopback only)")
    parser.add_argument("--tenant", required=True, help="tenant service base URL (loopback only)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--operator-file", help="JSON {email, password, totp_secret} of an ACTIVE platform operator")
    group.add_argument(
        "--activate-from",
        help="bootstrap material JSON; activates its first operator with a random password and authenticator",
    )
    parser.add_argument(
        "--out", required=True, help="file (created with mode 600) receiving the demo accounts' credentials"
    )
    args = parser.parse_args(argv)
    if not args.i_understand_this_is_synthetic:
        refuse(
            "pass --i-understand-this-is-synthetic to confirm that this creates synthetic demonstration hospitals on a local scratch stack"
        )
    loopback(args.platform)
    loopback(args.tenant)
    if os.path.exists(args.out):
        refuse(f"{args.out} exists; this tool never overwrites a credential file")
    run = secrets.token_hex(3)
    auth = Authenticator()
    creds: Dict[str, Any] = {"synthetic": True, "run": run, "operator": {}, "hospitals": []}
    plat = Http(args.platform)
    try:
        # ── the operator ──────────────────────────────────────────────────────────────────────────────────────────────────
        if args.activate_from:
            material = json.load(open(args.activate_from))["operators"][0]
            email, pw = material["email"], password()
            begin = must(
                "operator activate/begin",
                plat.call(
                    "POST",
                    "/platform/auth/activate/begin",
                    {"email": email, "activation_code": material["activation_code"], "password": pw},
                    throttled=True,
                ),
                (200,),
            )
            secret = begin["secret"]
            must(
                "operator activate/complete",
                plat.call(
                    "POST",
                    "/platform/auth/activate/complete",
                    {
                        "email": email,
                        "activation_code": material["activation_code"],
                        "password": pw,
                        "ticket": begin["ticket"],
                        "totp_code": lambda: auth.code(secret),
                    },
                    throttled=True,
                ),
                (204,),
            )
        else:
            op = json.load(open(args.operator_file))
            email, pw, secret = op["email"], op["password"], op["totp_secret"]
            must(
                "operator login",
                plat.call(
                    "POST",
                    "/platform/auth/login",
                    {"email": email, "password": pw, "totp_code": lambda: auth.code(secret)},
                    throttled=True,
                ),
                (204,),
            )
        creds["operator"] = {"email": email, "password": pw, "totp_secret": secret}
        # ── two hospitals ─────────────────────────────────────────────────────────────────────────────────────────────────
        for key, title in (("alpha", "Alpha"), ("beta", "Beta")):
            name = f"{LABEL} Hospital {title} ({run})"
            print(f"hospital {title}: {name}")
            reg = plat.call(
                "POST",
                "/platform/organisations",
                {
                    "name": name,
                    "org_code": f"demo-{key}-{run}",
                    "country": "ZZ",
                    "city": "Synthetic City",
                    "address_line1": "1 Synthetic Street",
                    "external_reference": f"SYNTHETIC-DEMO-{run}",
                    "general_email": f"office.{key}.{run}@demo.invalid",
                    "authorised_contact": {"name": "Synthetic Contact", "email": f"contact.{key}.{run}@demo.invalid"},
                    "deployment": {"label": "synthetic demo", "notes": "local scratch stack"},
                },
            )
            if reg[0] == 409:
                print(f"  note  the name already exists; nothing more is done for hospital {title}")
                continue
            org = must("register hospital", reg, (201,))
            admin_email = f"admin.{key}.{run}@demo.invalid"
            inv = must(
                "invite the initial administrator",
                plat.call(
                    "POST",
                    f"/platform/organisations/{org['org_id']}/initial-administrator-invitations",
                    {"email": admin_email, "expires_in_hours": 24, "totp_code": lambda: auth.code(secret)},
                ),
                (201,),
            )
            admin_pw = password()
            admin, admin_secret = activate_invitee(
                args.tenant, inv["activation_token"], admin_pw, f"{LABEL} Administrator {title}", auth
            )
            hospital = {
                "name": name,
                "org_id": org["org_id"],
                "accounts": [
                    {"role": "Administrator", "email": admin_email, "password": admin_pw, "totp_secret": admin_secret}
                ],
            }
            for label, role in STAFF:
                staff_email = f"{label}.{key}.{run}@demo.invalid"
                body: Dict[str, Any] = {"email": staff_email, "roles": [role], "expires_in_hours": 24}
                if role == "Approver":
                    body.update(approver_basis=BASIS, totp_code=lambda: auth.code(admin_secret))
                invite = must(f"invite {role}", admin.call("POST", "/admin/invitations", body), (201,))
                pw_staff = password()
                _, sec = activate_invitee(
                    args.tenant, invite["activation_token"], pw_staff, f"{LABEL} {role} {title}", auth
                )
                hospital["accounts"].append(
                    {"role": role, "email": staff_email, "password": pw_staff, "totp_secret": sec}
                )
            creds["hospitals"].append(hospital)
    except (RuntimeError, OSError) as exc:
        print(f"onboarding_demo_seed: FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(creds, handle, indent=1)
    accounts = sum(len(h["accounts"]) for h in creds["hospitals"])
    print(
        f"done: {len(creds['hospitals'])} synthetic hospitals, {accounts} accounts; credentials (mode 600) in {args.out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
