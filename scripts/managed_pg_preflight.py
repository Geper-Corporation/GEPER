#!/usr/bin/env python3
"""
READ-ONLY PREFLIGHT of a managed PostgreSQL (RDS / Cloud SQL / Azure Database style: no superuser) for GEPER's clinical schema, for the DBA.

    GEPER_PREFLIGHT_DSN='postgresql://MIGRATION_ROLE:...@HOST:5432/clinical?sslmode=verify-full' \\
        python scripts/managed_pg_preflight.py [--workers 1] [--extra-connections 12] [--json] [--strict]

WHAT IT DOES. One connection, one READ ONLY transaction, SELECTs and SHOW only (plus `pg_try_advisory_xact_lock`, which holds a lock for the
length of that transaction and is released by the rollback). It creates NOTHING, grants NOTHING, revokes NOTHING and never prints a password or
any row of clinical data (the database may be empty: that is the expected state). It reads the settings and catalogues that decide whether
`python -m clinical.bootstrap`, `python -m clinical.migrate` and the bound-role architecture (clinical_web / clinical_worker / clinical_auth /
clinical_retention) can run, and whether the settings the application's security model relies on are what it expects.

The ACTIVE probe (creates and drops a scratch schema, so it can show that CREATE ROLE / ALTER TABLE / ADD CONSTRAINT really work) is the
separate `scripts/managed_pg_compat/check_managed_pg.py`; run that on a DISPOSABLE database. This one is safe on the real target.

STATUS: PASS (as required) / WARN (works, with a caveat to read) / FAIL (a GEPER step would fail or be unsafe; the detail says what to ask the
provider) / INFO. Exit 0 when nothing FAILED (1 if any FAIL, and with --strict if any WARN); 2 when the connection could not be made. A
preflight of a LOCAL scratch server is a SIMULATION of a provider: it proves the script works, not that a provider passes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

PASS, WARN, FAIL, INFO = "PASS", "WARN", "FAIL", "INFO"
TESTED_MAJORS = (15, 16, 17)
CLINICAL_ROLES = ("clinical_app", "clinical_retention", "clinical_web", "clinical_worker", "clinical_auth")
MANAGED_ADMIN_ROLES = ("rds_superuser", "cloudsqlsuperuser", "azure_pg_admin", "alloydbsuperuser")
DEFAULT_WEB, DEFAULT_AUTH = 32, 16  # clinical/endpoints.py: CLINICAL_MAX_WEB_CONNECTIONS / CLINICAL_MAX_AUTH_CONNECTIONS defaults


class Results:
    def __init__(self) -> None:
        self.rows: List[Tuple[str, str, str]] = []

    def add(self, key: str, status: str, detail: str) -> None:
        self.rows.append((key, status, detail))

    @property
    def failed(self) -> bool:
        return any(s == FAIL for _k, s, _d in self.rows)

    @property
    def warned(self) -> bool:
        return any(s == WARN for _k, s, _d in self.rows)


def evaluate_version(version_num: int) -> Tuple[str, str]:
    major = version_num // 10000
    if major < 15:
        return FAIL, f"PostgreSQL {major} is older than 15: the migrations and the role model are tested on 15, 16 and 17 only"
    if major not in TESTED_MAJORS:
        return WARN, f"PostgreSQL {major} is newer than the tested 15/16/17; run the migration rehearsal before use"
    return PASS, f"PostgreSQL {major} (tested majors: 15, 16, 17)"


def evaluate_connections(max_connections: int, reserved: int, required: int) -> Tuple[str, str]:
    available = max_connections - reserved
    if required > available:
        return FAIL, f"the application can need {required} connections but only {available} are usable (max_connections {max_connections} - reserved {reserved})"
    if required > 0.8 * available:
        return WARN, f"the application can need {required} of {available} usable connections (over 80%)"
    return PASS, f"the application can need {required} of {available} usable connections (max_connections {max_connections}, reserved {reserved})"


def _setting(cur: Any, name: str) -> Optional[str]:
    cur.execute("SELECT setting FROM pg_settings WHERE name = %s", (name,))
    row = cur.fetchone()
    return row[0] if row else None


def run_preflight(conn: Any, *, workers: int = 1, extra_connections: int = 12, web: int = DEFAULT_WEB, auth: int = DEFAULT_AUTH,
                  client_clock: Optional[Callable[[], dt.datetime]] = None, require_ssl: bool = True) -> Results:
    res = Results()
    cur = conn.cursor()
    cur.execute("SELECT version(), current_setting('server_version_num')::int, current_database(), current_user")
    version_text, vnum, dbname, me = cur.fetchone()
    status, detail = evaluate_version(vnum)
    res.add("server.version", status, detail)
    enc = _setting(cur, "server_encoding")
    res.add("server.encoding", PASS if enc == "UTF8" else FAIL, f"server_encoding={enc} (the schema and tests assume UTF8)")
    scs = _setting(cur, "standard_conforming_strings")
    res.add("server.standard_conforming_strings", PASS if scs == "on" else FAIL, f"standard_conforming_strings={scs}")

    # ── the migration role ────────────────────────────────────────────────────
    cur.execute("SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolcanlogin, rolinherit FROM pg_roles WHERE rolname = current_user")
    sup, createrole, createdb, bypass, login, inherit = cur.fetchone()
    res.add("role.identity", INFO, f"current_user={me}; superuser={sup} createrole={createrole} createdb={createdb} bypassrls={bypass}")
    cur.execute("SELECT r.rolname FROM pg_roles r WHERE r.rolname = ANY(%s) AND pg_has_role(current_user, r.oid, 'MEMBER')", (list(MANAGED_ADMIN_ROLES),))
    admin_member = [r[0] for r in cur.fetchall()]
    if admin_member:
        res.add("role.managed_admin_membership", INFO, "member of " + ", ".join(admin_member) + " (the provider's administrator role)")
    can_create_role = bool(sup or createrole)
    res.add("role.create_role", PASS if can_create_role else WARN,
            "can CREATE ROLE" if can_create_role else
            "cannot CREATE ROLE: `python -m clinical.bootstrap` needs it; otherwise an administrator creates the five roles and bootstrap runs with --roles-managed-externally")
    cur.execute("SELECT pg_get_userbyid(datdba), pg_has_role(current_user, datdba, 'MEMBER') FROM pg_database WHERE datname = current_database()")
    owner, owns = cur.fetchone()
    res.add("database.ownership", PASS if (owns or sup) else FAIL,
            f"database owner {owner}; current_user is {'the owner or a member' if owns or sup else 'NOT the owner'}"
            + ("" if owns or sup else ": REVOKE TEMPORARY ON DATABASE (migration 0010) and the schema statements need the owner"))
    cur.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE'), has_schema_privilege(current_user, 'public', 'CREATE'), "
                "has_database_privilege(current_user, current_database(), 'CONNECT')")
    can_db_create, can_public_create, can_connect = cur.fetchone()
    res.add("schema.create_in_public", PASS if can_public_create else FAIL, "CREATE on schema public: " + ("yes" if can_public_create else "NO (the schema is applied into public)"))
    res.add("database.create", PASS if can_db_create else WARN, "CREATE on the database: " + ("yes (needed to install the trusted extension pgcrypto)" if can_db_create else "no"))
    # PUBLIC holds TEMPORARY on a fresh database; migration 0010 revokes it from clinical_app (post-condition checked by `migrate --verify`)
    cur.execute("SELECT EXISTS (SELECT 1 FROM pg_database d, aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a WHERE d.datname = current_database() "
                "AND a.grantee = 0 AND a.privilege_type = 'TEMPORARY')")
    public_temp = cur.fetchone()[0]
    res.add("database.public_temporary", INFO,
            "PUBLIC currently holds TEMPORARY on this database (expected before migration 0010; `REVOKE TEMPORARY ON DATABASE ... FROM PUBLIC` must then succeed: owner only)" if public_temp
            else "PUBLIC does not hold TEMPORARY (already revoked)")

    # ── the five application roles ────────────────────────────────────────────
    cur.execute("SELECT rolname, rolsuper, rolcanlogin, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication FROM pg_roles WHERE rolname = ANY(%s) ORDER BY rolname", (list(CLINICAL_ROLES),))
    existing = {r[0]: r for r in cur.fetchall()}
    res.add("roles.present", INFO, "present: " + (", ".join(sorted(existing)) or "none (a fresh database: bootstrap creates them)") +
            ("; missing: " + ", ".join(r for r in CLINICAL_ROLES if r not in existing) if existing and len(existing) < len(CLINICAL_ROLES) else ""))
    for name, row in existing.items():
        danger = [a for a, v in (("SUPERUSER", row[1]), ("BYPASSRLS", row[3]), ("CREATEROLE", row[4]), ("CREATEDB", row[5]), ("REPLICATION", row[6])) if v]
        if danger:
            res.add(f"roles.{name}.attributes", FAIL, f"{name} has {', '.join(danger)}: an application role must have none (row-level security would not bind it)")
    if vnum >= 160000:
        for name in existing:
            cur.execute("SELECT pg_has_role(current_user, %s, 'MEMBER WITH ADMIN OPTION')", (name,))
            ok = cur.fetchone()[0] or sup
            res.add(f"roles.{name}.admin_option", PASS if ok else WARN,
                    "migration role has ADMIN OPTION" if ok else "PostgreSQL 16+: altering this existing role needs ADMIN OPTION on it (or bootstrap --roles-managed-externally)")
    cur.execute("SELECT pg_has_role('pg_monitor','USAGE')")  # exercises pg_has_role for the DBA's own reading of the output
    res.add("role.pg_has_role", PASS, "pg_has_role() callable (the membership checks above rely on it)")

    # ── row-level security ────────────────────────────────────────────────────
    rs = _setting(cur, "row_security")
    res.add("rls.row_security", PASS if rs == "on" else FAIL, f"row_security={rs} (the tenant-isolation policies need it on)")
    res.add("rls.migration_role_bypass", INFO if not (bypass or sup) else WARN,
            "migration role is subject to RLS (fine: the migration owns the tables)" if not (bypass or sup) else
            "migration role bypasses RLS (superuser/BYPASSRLS): acceptable for migration, never for an application role")

    # ── extension ─────────────────────────────────────────────────────────────
    cur.execute("SELECT (SELECT installed_version FROM pg_available_extensions WHERE name = 'pgcrypto'), "
                "(SELECT bool_or(trusted) FROM pg_available_extension_versions WHERE name = 'pgcrypto' AND installed)")
    row = cur.fetchone()
    cur.execute("SELECT count(*) FROM pg_available_extensions WHERE name = 'pgcrypto'")
    available = cur.fetchone()[0] > 0
    if row[0]:
        res.add("extension.pgcrypto", PASS, f"pgcrypto {row[0]} installed")
    elif not available:
        res.add("extension.pgcrypto", FAIL, "pgcrypto is not available on this service (schema.sql: CREATE EXTENSION pgcrypto); ask the provider to allow-list it")
    else:
        cur.execute("SELECT bool_or(trusted) FROM pg_available_extension_versions WHERE name = 'pgcrypto'")
        trusted = cur.fetchone()[0]
        res.add("extension.pgcrypto", PASS if (trusted and can_db_create) or sup else WARN,
                f"pgcrypto available, not installed; trusted={trusted}, CREATE on database={can_db_create}: " +
                ("a non-superuser with CREATE can install it" if trusted and can_db_create else "an administrator must run CREATE EXTENSION pgcrypto first"))
    # Migration 0047 (Soma's knowledge base) needs pgvector 0.5 or later (HNSW). It is not a trusted extension, so the provider's admin role
    # (or a DBA) runs `CREATE EXTENSION vector;` once before the migration.
    cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    vrow = cur.fetchone()
    cur.execute("SELECT max(version) FROM pg_available_extension_versions WHERE name = 'vector'")
    vavail = cur.fetchone()[0]
    if vrow:
        res.add("extension.vector", PASS, f"pgvector {vrow[0]} installed (migration 0047, Soma's knowledge base)")
    elif vavail is None:
        res.add("extension.vector", FAIL, "pgvector is not available on this service (migration 0047 needs it); ask the provider to allow-list `vector`")
    else:
        res.add("extension.vector", PASS if sup else WARN,
                f"pgvector {vavail} available, not installed: " + ("this superuser can install it" if sup else
                "an administrator must run CREATE EXTENSION vector first (pgvector is not a trusted extension)"))
    cur.execute("SELECT count(*) FROM pg_extension")
    res.add("extension.others", INFO, "no other extension is required by GEPER")

    # ── session behaviour the application relies on ───────────────────────────
    dtro = _setting(cur, "default_transaction_read_only")
    res.add("session.default_transaction_read_only", PASS if dtro == "off" else FAIL, f"default_transaction_read_only={dtro} (a read-only default would refuse every write)")
    cur.execute("SHOW default_transaction_isolation")
    iso = cur.fetchone()[0]
    res.add("session.default_transaction_isolation", PASS if iso == "read committed" else WARN, f"default_transaction_isolation={iso} (the application is written and tested for read committed)")
    idle = int(_setting(cur, "idle_in_transaction_session_timeout") or 0)
    res.add("session.idle_in_transaction_session_timeout", PASS if 0 < idle <= 120000 else WARN,
            f"idle_in_transaction_session_timeout={idle} ms" + ("" if 0 < idle <= 120000 else
            " (0 or very long: a client that dies inside a transaction keeps its locks and its tenant binding; recommend 30000-60000 for the clinical roles, `ALTER ROLE clinical_web SET idle_in_transaction_session_timeout = '60s'`)"))
    cur.execute("SHOW statement_timeout")
    stmt = cur.fetchone()[0]
    res.add("session.statement_timeout", INFO if stmt != "0" else WARN,
            f"statement_timeout={stmt}" + (" (unlimited: set a per-role limit for the web role, and none for the migration role)" if stmt == "0" else
            " (a low server default also applies to the migration role: migrations 0012/0013 build indexes; override per role)"))
    lt = _setting(cur, "lock_timeout")
    res.add("session.lock_timeout", INFO, f"lock_timeout={lt} ms (the migration runner sets its own per-statement timeouts)")
    cur.execute("SHOW timezone")
    tz = cur.fetchone()[0]
    res.add("session.timezone", PASS if tz in ("UTC", "Etc/UTC") else INFO, f"timezone={tz} (the schema uses timestamptz throughout; the retention clock uses the application's UTC clock)")
    cur.execute("SELECT now()")
    server_now = cur.fetchone()[0]
    client_now = (client_clock or (lambda: dt.datetime.now(dt.timezone.utc)))()
    skew = abs((server_now - client_now).total_seconds())
    res.add("clock.skew", PASS if skew <= 5 else (WARN if skew <= 60 else FAIL),
            f"database clock differs from this host by {skew:.1f} s (session expiry, retention and audit timestamps depend on synchronised clocks)")

    # ── connections ───────────────────────────────────────────────────────────
    maxc = int(_setting(cur, "max_connections") or 0)
    reserved = int(_setting(cur, "superuser_reserved_connections") or 0)
    cur.execute("SELECT setting FROM pg_settings WHERE name = 'reserved_connections'")
    r2 = cur.fetchone()
    if r2:
        reserved += int(r2[0])
    required = workers * (web + auth) + extra_connections
    st, dt_ = evaluate_connections(maxc, reserved, required)
    res.add("connections.max_connections", st, dt_ + f"; assumed {workers} worker process(es) x (web {web} + auth {auth}) + {extra_connections} others (submission workers, retention, operator)")
    cur.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'")
    res.add("connections.in_use_now", INFO, f"{cur.fetchone()[0]} client backend(s) visible to this role right now")
    cur.execute("SELECT pg_try_advisory_xact_lock(7164923011)")  # a lock id of our own, released by the rollback
    res.add("locks.advisory_xact", PASS if cur.fetchone()[0] else WARN, "transaction-scoped advisory locks work (the migration runner's lock)")
    conn.rollback()
    conn.autocommit = True
    pids = {conn.execute("SELECT pg_backend_pid()").fetchone()[0] for _ in range(6)}
    conn.autocommit = False
    res.add("connections.pooler_in_front", INFO if len(pids) == 1 else WARN,
            "the six statements were served by ONE backend (no transaction pooler in this path, or a pool of one)" if len(pids) == 1 else
            f"the statements were served by {len(pids)} different backends: a TRANSACTION POOLER is in front. Session-level SET, session advisory locks and server-side prepared statements are unsafe through it (docs/review/PGBOUNCER_VERIFICATION.md)")
    conn.execute("SET TRANSACTION READ ONLY")
    cur = conn.cursor()

    # ── transport ─────────────────────────────────────────────────────────────
    ssl = _setting(cur, "ssl")
    cur.execute("SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
    row = cur.fetchone()
    in_ssl = bool(row and row[0])
    res.add("transport.connection_ssl", PASS if in_ssl else (FAIL if require_ssl else WARN),
            f"this connection uses TLS ({row[1]}, {row[2]})" if in_ssl else "this connection is NOT encrypted: patient data would cross the network in clear (use sslmode=verify-full)")
    res.add("transport.server_ssl", PASS if ssl == "on" else (FAIL if require_ssl else WARN), f"server ssl={ssl}")
    minv = _setting(cur, "ssl_min_protocol_version")
    if minv is not None:
        res.add("transport.ssl_min_protocol_version", PASS if minv in ("TLSv1.2", "TLSv1.3") else WARN, f"ssl_min_protocol_version={minv}")
    res.add("transport.force_ssl", INFO, "whether the service REFUSES non-TLS connections (rds.force_ssl / require_secure_transport / Cloud SQL ssl_mode) is a provider parameter this role cannot always read: confirm it with the DBA")

    # ── logging: statements and parameters ────────────────────────────────────
    ls = _setting(cur, "log_statement")
    res.add("logging.log_statement", PASS if ls in ("none", "ddl") else WARN,
            f"log_statement={ls}" + ("" if ls in ("none", "ddl") else
            " (mod/all write statements WITH their bind parameters to the server log: patient identifiers and session-token hashes would be logged; set none or ddl)"))
    lmd = _setting(cur, "log_min_duration_statement")
    lpm = _setting(cur, "log_parameter_max_length")
    lpe = _setting(cur, "log_parameter_max_length_on_error")
    risky = []
    if lmd not in (None, "-1"):
        risky.append(f"log_min_duration_statement={lmd}")
    if lpe not in (None, "0"):
        risky.append(f"log_parameter_max_length_on_error={lpe}")
    if lpm not in (None, "0") and lmd not in (None, "-1"):
        risky.append(f"log_parameter_max_length={lpm}")
    res.add("logging.parameters", PASS if not risky else WARN,
            "no setting logs bind parameters" if not risky else
            "; ".join(risky) + " can write parameter values (patient data, token hashes) to the log on slow or failing statements: set log_parameter_max_length = 0 and log_parameter_max_length_on_error = 0")
    lmes = _setting(cur, "log_min_error_statement")
    res.add("logging.log_min_error_statement", INFO, f"log_min_error_statement={lmes} (the statement text of an error is logged at this level and above)")
    lc = _setting(cur, "log_connections")
    res.add("logging.log_connections", INFO if lc == "on" else WARN, f"log_connections={lc} (connection logging supports the access audit)")

    # ── durability / recovery ────────────────────────────────────────────────
    wl, am = _setting(cur, "wal_level"), _setting(cur, "archive_mode")
    res.add("recovery.wal_archiving", INFO, f"wal_level={wl}, archive_mode={am}: point-in-time recovery is a provider feature here; confirm the retention window (DISASTER_RECOVERY_RUNBOOK.md)")
    sc = _setting(cur, "synchronous_commit")
    res.add("recovery.synchronous_commit", INFO, f"synchronous_commit={sc}")
    conn.rollback()
    return res


def render(res: Results) -> str:
    return "\n".join(f"{s:<5} {k:<46} {d}" for k, s, d in res.rows)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", default=os.environ.get("GEPER_PREFLIGHT_DSN"), help="default: $GEPER_PREFLIGHT_DSN")
    ap.add_argument("--workers", type=int, default=1, help="application worker processes (the compose file runs 1)")
    ap.add_argument("--extra-connections", type=int, default=12, help="submission workers, retention, operator sessions")
    ap.add_argument("--web-connections", type=int, default=int(os.environ.get("CLINICAL_MAX_WEB_CONNECTIONS", DEFAULT_WEB)))
    ap.add_argument("--auth-connections", type=int, default=int(os.environ.get("CLINICAL_MAX_AUTH_CONNECTIONS", DEFAULT_AUTH)))
    ap.add_argument("--allow-no-ssl", action="store_true", help="local scratch servers only: an unencrypted connection is a WARN instead of a FAIL")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="exit 1 on WARN as well")
    args = ap.parse_args(argv)
    if not args.dsn:
        sys.stderr.write("REFUSED: give --dsn or set GEPER_PREFLIGHT_DSN (the migration role's DSN against the target database).\n")
        return 2
    import psycopg

    try:
        conn = psycopg.connect(args.dsn, connect_timeout=15, autocommit=False, prepare_threshold=None)
    except Exception as exc:  # noqa: BLE001 -- never print the DSN
        sys.stderr.write(f"cannot connect ({type(exc).__name__}): check host, port, sslmode and credentials\n")
        return 2
    try:
        conn.read_only = True
        res = run_preflight(conn, workers=args.workers, extra_connections=args.extra_connections, web=args.web_connections, auth=args.auth_connections,
                            require_ssl=not args.allow_no_ssl)
    finally:
        conn.rollback()
        conn.close()
    if args.json:
        print(json.dumps([{"check": k, "status": s, "detail": d} for k, s, d in res.rows], indent=2))
    else:
        print(render(res))
        counts: Dict[str, int] = {}
        for _k, s, _d in res.rows:
            counts[s] = counts.get(s, 0) + 1
        print("SUMMARY:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return 1 if res.failed or (args.strict and res.warned) else 0


if __name__ == "__main__":
    sys.exit(main())
