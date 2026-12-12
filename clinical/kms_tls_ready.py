"""
A READINESS CHECK for the managed key service and for database TLS (the "exercise KMS and TLS for real" step, prepared). It exercises whatever the environment points at,
so run it ONLY against a NON-PRODUCTION key and database that the owner provides; this repository holds no credentials and the tests never reach AWS or a real database.

    python -m clinical.kms_tls_ready [--connect] [--json]

KEY MANAGEMENT (`CLINICAL_KMS_*`, see docs/india_readiness/33_KEY_MANAGEMENT.md): with no provider configured the answer is `not_configured` (the existing two-custodian design is
then what protects stored secrets, and this check says nothing about it). With a provider it checks, in order: the configuration builds; the provider's own `check()` (key
enabled, symmetric, encrypt/decrypt usable) and its warnings (for example rotation not enabled); a real ROUND TRIP of a random synthetic value through the envelope cipher
(encrypt, decrypt, equal, written under the current key); and two NEGATIVE checks that must FAIL (a tampered value, and the same value opened under a different purpose).
It prints booleans and a short fingerprint of the key reference, never the key reference itself (an AWS ARN carries the account number), never a value.

DATABASE TLS (`CLINICAL_DSN`, `CLINICAL_WEB_DSN`, `CLINICAL_AUTH_DSN`, `CLINICAL_WORKER_DSN`, from the variable or its `_FILE`): each configured DSN is held to the service's own rule
(`clinical/db_transport.py`: a remote host needs sslmode=verify-full; loopback is exempt; `CLINICAL_DB_TLS=off` is reported as a policy of OFF, never as a pass). With `--connect` it
also connects and asks the SERVER whether this very session is encrypted (`pg_stat_ssl`), and reports the protocol and cipher. It never prints a DSN, host or password.

It does not decide whether any arrangement satisfies a regulation, a key policy, a rotation period or a region; those are the owner's and counsel's.

Exit: 0 everything configured is usable; 1 something configured is not; 2 nothing is configured (nothing was exercised).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional

from clinical import db_transport, kms, secret_files


def check_kms(environ: Mapping[str, str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "not_configured"}
    name = kms.provider_name_from_environment(environ)
    if name is None:
        out["note"] = "CLINICAL_KMS_PROVIDER is not set; nothing was exercised"
        return out
    out.update(provider=name, problems=[], warnings=[])
    try:
        provider = kms.provider_from_environment(environ)
        cache = kms.data_key_cache_seconds_from_environment(environ)
        status = provider.check()
    except kms.KmsError as exc:
        out.update(status="problem", problems=[str(exc)])
        return out
    out["problems"] = list(status.problems)
    out["warnings"] = list(status.warnings)
    if not status.ok:
        out["status"] = "problem"
        return out
    out["provider_check"] = True
    cipher = kms.EnvelopeSecretCipher(provider, "readiness-check", data_key_cache_seconds=cache)
    probe = secrets.token_urlsafe(24)
    try:
        sealed = cipher.encrypt(probe)
        out["round_trip"] = cipher.decrypt(sealed) == probe
        out["under_current_key"] = bool(cipher.is_current(sealed, cipher.current_key_ref()))
        out["key_reference_fingerprint"] = hashlib.sha256(cipher.current_key_ref().encode("utf-8")).hexdigest()[:12]
    except kms.KmsError as exc:
        out.update(status="problem", problems=out["problems"] + [f"round trip failed: {exc}"])
        return out
    out["tamper_refused"] = _refuses(lambda: cipher.decrypt(sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")))
    other = kms.EnvelopeSecretCipher(provider, "readiness-check-other-purpose", data_key_cache_seconds=0)
    out["other_purpose_refused"] = _refuses(lambda: other.decrypt(sealed))
    good = out["round_trip"] and out["under_current_key"] and out["tamper_refused"] and out["other_purpose_refused"]
    out["status"] = "ok" if good else "problem"
    if not good:
        out["problems"] = out["problems"] + ["the round trip or a negative check did not behave as required"]
    return out


def _refuses(call: Callable[[], Any]) -> bool:
    try:
        call()
    except kms.KmsError:
        return True
    except Exception:  # noqa: BLE001 -- any refusal counts; only a silent success is a failure
        return True
    return False


def check_tls(environ: Mapping[str, str], connect: bool, connector: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "not_configured", "dsns": {}}
    policy_off = db_transport.policy_is_off(environ)
    if policy_off:
        out["policy"] = f"{db_transport.POLICY_ENV}=off: transport encryption is NOT required (local development only); this is not a pass"
    any_problem = False
    for var in db_transport.DSN_VARIABLES:
        try:
            dsn = secret_files.read(var, environ)
        except secret_files.SecretFileError as exc:
            out["dsns"][var] = {"status": "problem", "problem": str(exc)}
            any_problem = True
            continue
        if not dsn or not dsn.strip():
            continue
        entry: Dict[str, Any] = {}
        problem = db_transport.dsn_problem(dsn.strip())
        entry["configured_sslmode_acceptable"] = problem is None
        if problem and not policy_off:
            entry["problem"] = problem
            any_problem = True
        if connect:
            entry.update(_session_tls(dsn.strip(), connector))
            if not entry.get("session_encrypted") and not _is_local(dsn):
                entry["problem"] = entry.get("problem") or "the server reports this session is not encrypted"
                any_problem = True
        entry["status"] = "problem" if entry.get("problem") else "ok"
        out["dsns"][var] = entry
    if out["dsns"]:
        out["status"] = "problem" if any_problem else "ok"
    else:
        out["note"] = "no database DSN is configured; nothing was exercised"
    return out


def _is_local(dsn: str) -> bool:
    return db_transport.dsn_problem(dsn) is None and "sslmode=" not in dsn.lower()


def _session_tls(dsn: str, connector: Optional[Callable[[str], Any]]) -> Dict[str, Any]:
    try:
        if connector is None:
            import psycopg

            connector = psycopg.connect
        with connector(dsn) as conn:
            row = conn.execute("SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone()
    except Exception:  # noqa: BLE001 -- the driver's message can quote the DSN
        return {"connected": False, "problem": "could not connect (see the database and network settings; no detail is printed)"}
    if row is None:
        return {"connected": True, "session_encrypted": False}
    return {"connected": True, "session_encrypted": bool(row[0]), "protocol": row[1], "cipher": row[2]}


def run(environ: Mapping[str, str], connect: bool, connector: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    report = {"kms": check_kms(environ), "tls": check_tls(environ, connect, connector)}
    statuses = [report["kms"]["status"], report["tls"]["status"]]
    report["overall"] = "problem" if "problem" in statuses else ("not_configured" if all(s == "not_configured" for s in statuses) else "ok")
    return report


def exit_code(report: Mapping[str, Any]) -> int:
    return {"ok": 0, "problem": 1}.get(str(report["overall"]), 2)


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="clinical.kms_tls_ready", description=__doc__.split("\n\n")[0])
    parser.add_argument("--connect", action="store_true", help="also connect to each configured database and ask the server whether the session is encrypted")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = run(os.environ if environ is None else environ, args.connect)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(f"{k}: {json.dumps(v, sort_keys=True)}" for k, v in sorted(report.items())))
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
