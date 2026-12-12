"""
clinical/db_transport.py
────────────────────────
QA audit BE-005: patient data must not cross a network to PostgreSQL in clear, and an encrypted connection that does not check the server's identity is not
protection against an impostor. This module is the application's own check of that, so it does not depend on an operator remembering a DSN option.

THE RULE. Every database DSN the service is configured with must either point at THIS machine (a Unix socket, `localhost`, or a loopback address: a sidecar pooler
on the same host) or say `sslmode=verify-full`. `require` is not enough (it encrypts but accepts any certificate). A DSN that fails the rule REFUSES TO START the
service, naming the variable and the problem, and `/readyz` repeats the check. Messages never contain the DSN.

THE ONE WAY OUT. `CLINICAL_DB_TLS=off` turns the check off, for a local development or CI stack where the database is another container on a private
network. It is a named, visible setting, not an absence of one; `/readyz` and the start-up log say that it is in force. It is never a default, and the repository
makes no claim that a deployment using it is protected on the wire.

This checks CONFIGURATION. It does not connect, and so it proves nothing about the certificate chain, the CA the operator chose, or what the network does; the
managed-database preflight (`scripts/managed_pg_preflight.py`) is the check that a live connection is actually encrypted.
"""
from __future__ import annotations

import ipaddress
import os
import sys
from typing import Mapping, Optional, Tuple

from clinical import secret_files

POLICY_ENV = "CLINICAL_DB_TLS"
OFF_VALUE = "off"
# The tenant service's DSNs. The platform service passes ITS DSN variable's name in (from `tenancy`), because the tenant app must never read the platform
# credential, not even to inspect it (`test_only_the_platform_modules_read_the_platform_credential`). The administrative DSN belongs to an operator's
# command-line tool and is checked by managed_pg_preflight.py instead.
DSN_VARIABLES: Tuple[str, ...] = ("CLINICAL_DSN", "CLINICAL_WEB_DSN", "CLINICAL_AUTH_DSN", "CLINICAL_WORKER_DSN")
REQUIRED_SSLMODE = "verify-full"


def policy_is_off(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(POLICY_ENV, "")).strip().lower() == OFF_VALUE


def _is_local(host: str) -> bool:
    host = host.strip()
    if not host:
        return True  # no host: the driver's default, a local Unix socket
    if host.startswith("/"):
        return True
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def dsn_problem(dsn: str) -> Optional[str]:
    """Why this DSN is not acceptable, or None. Never repeats any part of the DSN."""
    from psycopg import conninfo

    try:
        parts = conninfo.conninfo_to_dict(dsn)
    except Exception:  # noqa: BLE001 -- the driver's parser error can quote the string
        return "is not a valid connection string"
    hosts = [h for h in str(parts.get("host", "") or parts.get("hostaddr", "")).split(",")]
    if all(_is_local(h) for h in hosts):
        return None
    mode = str(parts.get("sslmode", "")).strip().lower()
    if mode != REQUIRED_SSLMODE:
        return f"connects to a remote database without sslmode={REQUIRED_SSLMODE} (it has {mode or 'no sslmode'})"
    return None


def configuration_problems(environ: Optional[Mapping[str, str]] = None, variables: Tuple[str, ...] = DSN_VARIABLES) -> Tuple[str, ...]:
    env = os.environ if environ is None else environ
    if policy_is_off(env):
        return ()
    problems = []
    for name in variables:
        try:
            value = str(secret_files.read(name, env) or "").strip()  # BE-015: a DSN may be in a mounted file, not in the environment
        except secret_files.SecretFileError as exc:
            problems.append(f"{name} cannot be read: {exc}")
            continue
        if not value:
            continue
        problem = dsn_problem(value)
        if problem:
            problems.append(f"{name} {problem}; set sslmode={REQUIRED_SSLMODE} (and sslrootcert if the server's CA is not a system one), or {POLICY_ENV}={OFF_VALUE} for a local development stack only")
    return tuple(problems)


def require_valid_configuration(environ: Optional[Mapping[str, str]] = None, variables: Tuple[str, ...] = DSN_VARIABLES) -> None:
    env = os.environ if environ is None else environ
    problems = configuration_problems(env, variables)
    if problems:
        raise SystemExit("clinical: refusing to start: " + "; ".join(problems))
    if policy_is_off(env):
        sys.stderr.write(f"clinical: WARNING: {POLICY_ENV}=off: database connections are NOT required to be encrypted; this is for local development only.\n")


def readiness_problem(environ: Optional[Mapping[str, str]] = None, variables: Tuple[str, ...] = DSN_VARIABLES) -> Optional[Tuple[str, str]]:
    problems = configuration_problems(environ, variables)
    if problems:
        return ("database_tls_not_enforced", "; ".join(problems))
    return None
