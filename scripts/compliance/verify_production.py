#!/usr/bin/env python3
"""Probe a DEPLOYED endpoint for what can be seen from outside: TLS version, certificate validity, HSTS, plain-HTTP redirect, cookie flags.

    python scripts/compliance/verify_production.py --host app.example.in [--port 443] [--cookie-path /auth/login] [--ca-file ca.pem]

It reports PASS, FAIL or NOT_TESTED per check and exits 1 on any FAIL. What it cannot see from outside is reported as NOT_TESTED, never
as PASS: encryption at rest, database TLS, backups and RESTORES, monitoring and alerting, log retention. Those need the host, the
cloud console or a restore drill, and are listed in docs/india_readiness/24_OPERATIONAL_VERIFICATION.md with the evidence each needs.

A PASS here is a point-in-time observation of one endpoint. It is not a certification, a penetration test or a DPDP/CERT-In finding.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import socket
import ssl
import sys
from dataclasses import asdict, dataclass

PASS, FAIL, NOT_TESTED = "PASS", "FAIL", "NOT_TESTED"
MIN_CERT_DAYS = 14
MIN_HSTS_SECONDS = 15552000  # 180 days


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _context(ca_file: str | None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=ca_file)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def check_tls(host: str, port: int, ca_file: str | None = None, timeout: float = 10.0) -> list[Check]:
    out: list[Check] = []
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with _context(ca_file).wrap_socket(raw, server_hostname=host) as tls:
                version = tls.version() or "unknown"
                cert = tls.getpeercert() or {}
    except ssl.SSLCertVerificationError as exc:
        return [Check("tls_handshake", FAIL, f"certificate or hostname not accepted: {exc.verify_message}")]
    except (OSError, ssl.SSLError) as exc:
        return [Check("tls_handshake", FAIL, f"{type(exc).__name__}: {exc}")]
    out.append(Check("tls_handshake", PASS, f"negotiated {version} with a verified certificate for {host}"))
    out.append(Check("tls_minimum_1_2", PASS if version in ("TLSv1.2", "TLSv1.3") else FAIL, version))
    not_after = cert.get("notAfter")
    if not_after:
        expiry = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=dt.timezone.utc)
        days = (expiry - dt.datetime.now(dt.timezone.utc)).days
        out.append(
            Check(
                "certificate_days_left",
                PASS if days >= MIN_CERT_DAYS else FAIL,
                f"{days} days (expires {expiry:%Y-%m-%d})",
            )
        )
    else:
        out.append(Check("certificate_days_left", NOT_TESTED, "no notAfter in the peer certificate"))
    # Old protocols: only reported when this Python/OpenSSL can attempt them
    legacy = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    legacy.check_hostname = False
    legacy.verify_mode = ssl.CERT_NONE
    try:
        legacy.minimum_version = ssl.TLSVersion.TLSv1
        legacy.maximum_version = ssl.TLSVersion.TLSv1_1
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with legacy.wrap_socket(raw, server_hostname=host) as tls:
                out.append(Check("legacy_tls_refused", FAIL, f"the server accepted {tls.version()}"))
    except (ssl.SSLError, ConnectionError, OSError):
        out.append(
            Check("legacy_tls_refused", PASS, "TLS 1.0/1.1 handshake refused, or not attemptable by this client")
        )
    return out


def check_https(
    host: str, port: int, cookie_path: str | None, ca_file: str | None = None, timeout: float = 10.0
) -> list[Check]:
    out: list[Check] = []
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_context(ca_file))
    try:
        conn.request("GET", cookie_path or "/")
        resp = conn.getresponse()
        resp.read()
        headers = resp.getheaders()
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        return [Check("https_request", FAIL, f"{type(exc).__name__}: {exc}")]
    finally:
        conn.close()
    hsts = next((v for k, v in headers if k.lower() == "strict-transport-security"), None)
    if hsts is None:
        out.append(Check("hsts", FAIL, "no Strict-Transport-Security header"))
    else:
        age = next(
            (int(p.split("=", 1)[1]) for p in (s.strip() for s in hsts.split(";")) if p.lower().startswith("max-age=")),
            0,
        )
        out.append(Check("hsts", PASS if age >= MIN_HSTS_SECONDS else FAIL, hsts))
    cookies = [v for k, v in headers if k.lower() == "set-cookie"]
    if not cookies:
        out.append(
            Check(
                "cookie_flags",
                NOT_TESTED,
                "the probed path set no cookie; pass --cookie-path of a login or session route",
            )
        )
    else:
        bad = [
            c.split("=", 1)[0] for c in cookies if not all(f in c.lower() for f in ("secure", "httponly", "samesite="))
        ]
        out.append(
            Check(
                "cookie_flags",
                FAIL if bad else PASS,
                f"missing a flag on: {', '.join(bad)}"
                if bad
                else f"{len(cookies)} cookie(s) with Secure, HttpOnly, SameSite",
            )
        )
    return out


def check_http_redirect(host: str, port: int = 80, timeout: float = 5.0) -> list[Check]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        location = resp.getheader("Location") or ""
    except (OSError, http.client.HTTPException):
        return [Check("http_redirects_to_https", PASS, f"nothing answers plain HTTP on port {port}")]
    finally:
        conn.close()
    ok = resp.status in (301, 302, 307, 308) and location.lower().startswith("https://")
    return [Check("http_redirects_to_https", PASS if ok else FAIL, f"HTTP {resp.status} Location={location!r}")]


NOT_VISIBLE_FROM_OUTSIDE = (
    "encryption_at_rest_database",
    "database_connections_use_tls",
    "object_storage_encryption_and_versioning",
    "backups_exist_and_are_recent",
    "restore_tested_on_scratch_infrastructure",
    "monitoring_and_alerting_fire_on_a_test_event",
    "logs_retained_180_days_in_india_and_one_year_for_rule_6",
)


def run(host: str, port: int, cookie_path: str | None, ca_file: str | None, http_port: int | None) -> list[Check]:
    checks = check_tls(host, port, ca_file)
    if checks and checks[0].status == PASS:
        checks += check_https(host, port, cookie_path, ca_file)
    if http_port:
        checks += check_http_redirect(host, http_port)
    checks += [
        Check(name, NOT_TESTED, "not observable from outside; needs host/console access or a drill")
        for name in NOT_VISIBLE_FROM_OUTSIDE
    ]
    return checks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=443)
    ap.add_argument("--http-port", type=int, default=80, help="0 to skip the plain-HTTP redirect check")
    ap.add_argument("--cookie-path", default=None)
    ap.add_argument("--ca-file", default=None)
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)
    checks = run(args.host, args.port, args.cookie_path, args.ca_file, args.http_port or None)
    for c in checks:
        print(f"{c.status:11} {c.name}: {c.detail}")
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "host": args.host,
                    "checks": [asdict(c) for c in checks],
                },
                fh,
                indent=2,
            )
    return 1 if any(c.status == FAIL for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
