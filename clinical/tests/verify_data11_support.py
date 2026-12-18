"""
Shared support for the independent-verification matrix tests `test_verify_data11_*.py` (DATA-11, migrations 0022 + 0023; extended for 0024, the operator plane).

NOT a test module (no `test_` prefix). It provides, on a SCRATCH PostgreSQL only:

  * `world`            a module-scoped database built from `clinical/schema.sql` (the final state: 0001..0024), two organisations, one real
                       staff user each with an Administrator assignment, a live session each (token_hash only), and ONE ROW IN EVERY
                       ORGANISATION-SCOPED TABLE FOR EACH ORGANISATION, derived from the catalogue (not from a hand-kept list), so that
                       "organisation B's rows are invisible" is never true merely because a table is empty;
  * `login_as(role)`   a REAL LOGIN for clinical_web / clinical_worker / clinical_auth / clinical_app / clinical_retention;
  * `outcome(...)`     one statement in its own transaction, rolled back, reported as ("ok", rowcount, rows) or ("err", sqlstate, message).

Nothing here touches a hospital or production database: the module refuses to run unless CLINICAL_TEST_DB_DISPOSABLE=1.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import uuid
from typing import Any, Iterable, Optional

import pytest

from clinical.data_access import BcryptHasher, DataAccess
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD, _ROLES, DSN, SCHEMA_PATH

PASSWORD = "password"
IP = "203.0.113.7"
WEB, WORKER, AUTH, APP, RETENTION = (f"clinical_{n}" for n in ("web", "worker", "auth", "app", "retention"))
# MIGRATION 0024 (hospital onboarding, design docs/review/ONBOARDING_DESIGN.md 2a/2b): a SIXTH role, the operator plane of the platform. 5 -> 6 roles.
PLATFORM = "clinical_platform"
DIRECTORY = "clinical_directory"  # MIGRATION 0044: the public hospital directory's own login
ALL_ROLES = (WEB, WORKER, AUTH, APP, RETENTION, PLATFORM, DIRECTORY)
CREDENTIAL_TABLES = ("sessions", "patient_sessions", "totp_backup_codes")  # closed to web and worker by 0022


def psycopg():
    return pytest.importorskip("psycopg", reason="psycopg not installed")


def login_as(role: str, autocommit: bool = False):
    """A real login as `role` (the roles are created with LOGIN and a scratch password by `build_database`)."""
    from psycopg.conninfo import make_conninfo

    return psycopg().connect(
        make_conninfo(DSN, user=role, password=_LOCAL_TEST_PASSWORD), autocommit=autocommit, connect_timeout=10
    )


def superuser(autocommit: bool = True):
    return psycopg().connect(DSN, autocommit=autocommit, connect_timeout=10)


def build_database(sql_files: Optional[Iterable[Any]] = None):
    """Drop and rebuild schema `public` on the scratch database from schema.sql (or from `sql_files`), roles with LOGIN. Returns an
    autocommit superuser connection."""
    if os.environ.get("CLINICAL_TEST_DB_DISPOSABLE") != "1":
        pytest.skip("CLINICAL_TEST_DB_DISPOSABLE=1 is required: this module rebuilds schema public")
    if not DSN:
        pytest.skip("CLINICAL_TEST_DSN not set")
    connection = superuser(autocommit=True)
    connection.execute("DROP SCHEMA IF EXISTS clinical_private CASCADE")
    connection.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    for role in dict.fromkeys((*_ROLES, DIRECTORY)):
        connection.execute(f"DO $$ BEGIN CREATE ROLE {role}; EXCEPTION WHEN duplicate_object THEN NULL; END $$;")
        connection.execute(f"ALTER ROLE {role} LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")  # noqa: S608
    for path in sql_files or (SCHEMA_PATH,):
        connection.execute(path.read_text(encoding="utf-8"))
    return connection


# ── the catalogue ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def org_scoped_tables(conn) -> list[str]:
    """Every ordinary or partitioned table in schema public with a (live) `org_id` column. Derived from the catalogue."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'org_id' AND NOT a.attisdropped "
            "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') ORDER BY 1"
        )
    ]


def columns_of(conn, table: str) -> list[dict]:
    rows = conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atthasdef, a.attgenerated, a.attidentity "
        "FROM pg_attribute a WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
        (f"public.{table}",),
    ).fetchall()
    return [
        {"name": n, "type": t, "notnull": nn, "hasdef": d, "generated": g, "identity": i} for n, t, nn, d, g, i in rows
    ]


def _check_literals(conn, table: str) -> dict[str, str]:
    """For each column that a CHECK constraint restricts to a literal list or a 64-hex pattern, one value that satisfies it."""
    out: dict[str, str] = {}
    for definition in (
        r[0]
        for r in conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE contype = 'c' AND conrelid = %s::regclass",
            (f"public.{table}",),
        )
    ):
        m = re.search(r"CHECK \(\(\(?\(?(\w+)\)?(?:::text)? = ANY \(ARRAY\[\s*'([^']*)'", definition)
        if m:
            out[m.group(1)] = m.group(2)
            continue
        m = re.search(r"CHECK \(\(\(?\(?(\w+)\)?(?:::\w+(?: \w+)?)? ~ '\^\[0-9a-f\]\{64\}\$'", definition)
        if m:
            out[m.group(1)] = "a" * 64
    return out


class _Counter:
    n = 0

    @classmethod
    def next(cls) -> int:
        cls.n += 1
        return cls.n


def _value(ty: str) -> Any:
    if ty == "uuid":
        return uuid.uuid4()
    if ty == "text" or ty.startswith("character varying"):
        return f"v-{uuid.uuid4().hex[:12]}"
    if ty.startswith("character("):
        return (uuid.uuid4().hex * 3)[: int(ty[10:-1])]
    if ty.startswith("timestamp"):
        return "2026-08-01T12:00:00+00"
    if ty == "date":
        return "1990-01-01"
    if ty == "boolean":
        return False
    if ty in ("integer", "bigint", "smallint"):
        return _Counter.next()
    if ty == "jsonb":
        return json.dumps({})
    if ty == "bytea":
        return uuid.uuid4().bytes * 2
    if ty == "uuid[]":
        return (
            "{" + str(uuid.uuid4()) + "}"
        )  # MIGRATION 0036: patient_duplicate_decisions.matched_patient_ids (at least one matched patient)
    if ty == "text[]":
        return "{}"  # MIGRATION 0029: guardian_consent_policy_versions.accepted_methods (an empty list: fail closed)
    if (
        ty == "cidr"
    ):  # MIGRATION 0051: staff_network_ranges.cidr (a distinct /24 per row; a /0 is refused by the table's CHECK)
        n = _Counter.next()
        return f"10.{(n // 256) % 256}.{n % 256}.0/24"
    if ty == "inet":
        n = _Counter.next()
        return f"10.{(n // 256) % 256}.{n % 256}.1"
    if ty.startswith(
        "vector("
    ):  # MIGRATION 0047: knowledge_chunks.embedding (pgvector); a unit vector of the declared dimension
        dim = int(ty[7:-1])
        return "[" + ",".join(["1"] + ["0"] * (dim - 1)) + "]"
    raise AssertionError(f"verify_data11_support cannot synthesise a value of type {ty}: extend _value()")


# Columns whose CHECK constraints relate several columns (role-for-event, content envelopes): a satisfying literal, per table.
_OVERRIDES: dict[str, dict[str, Any]] = {
    "caller_approvals": {"actor_role": "Administrator"},
    # 0061. This seeder fills only the columns that are NOT NULL without a default, and migration 0061 made
    # `patient_logins.email` nullable so a patient with a mobile number and no address can hold a login. The column's
    # NOT NULL was what used to make the seeder provide a contact; `patient_logins_has_a_contact` now requires one and
    # nothing would supply it, so every seeded row was refused. An address is supplied here, unique per row because the
    # partial unique index still forbids two logins sharing one.
    "patient_logins": {"email": lambda: f"seeded-{uuid.uuid4().hex[:12]}@verify.test"},
    # MIGRATION 0024: an invitation row must satisfy the creator / purpose / address / expiry CHECKs, which the catalogue-derived seeding cannot guess
    # (a callable is evaluated per row so two seeded rows never share an address). The foreign key to the creating user is not enforced while the
    # world is seeded with session_replication_role = replica, like every other seeded row.
    "staff_invitations": {
        "purpose": "staff_member",
        "email": lambda: f"seed-{uuid.uuid4().hex[:10]}@org.test",
        "created_by_user": lambda: uuid.uuid4(),
        "expires_at": lambda: datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=48),
    },
    # MIGRATION 0026: a stored genomic result's columns must agree with its document (the `grd_document_envelope` CHECK). One self-consistent,
    # not-tested layer; the digest is a well-formed placeholder (the database checks its shape and that the document carries it, not the hash).
    "genomic_result_documents": {
        "analysis_type": "rna",
        "schema_version": "geper-genomic-result/1",
        "pipeline_sample_id": "S1",
        "pipeline_run_id": "R1",
        "section_state": "not_tested",
        "validation_state": "not_validated",
        "digest_sha256": "a" * 64,
        "document": json.dumps(
            {
                "schema_version": "geper-genomic-result/1",
                "analysis_type": "rna",
                "sample_id": "S1",
                "run_id": "R1",
                "performed": False,
                "section_state": "not_tested",
                "validation_status": {"validation_state": "not_validated"},
                "digest_sha256": "a" * 64,
            }
        ),
    },
    # MIGRATION 0027: a request is due AFTER it is submitted and within 90 days; the catalogue-derived seeding gives every timestamp column the same literal
    "data_principal_requests": {"due_by": "2026-09-01T12:00:00+00"},
    # MIGRATIONS 0029-0031 (INDIA COMPLIANCE ENGINEERING): rows whose CHECKs relate several columns, or fix a value's shape
    "guardian_authorisation_events": {"event": "withdrawn"},
    "data_principal_request_period_versions": {"due_days": 30},
    "guardian_consent_policy_versions": {"mode": "enforce", "age_of_majority": 18},
    "breach_evidence": {"sha256": "a" * 64},
    "breach_reports": {"regime": "cert_in", "content": json.dumps({"incident_type": "t"}), "content_sha256": "a" * 64},
    "breach_report_events": {"event": "approved"},
    "breach_affected_persons": {"basis": "confirmed"},
    "breach_notice_deliveries": {"outcome": "delivered"},
    "call_set_events": {"actor_role": "Lab technician"},
    # MIGRATION 0045: a `verified` record must carry the digest of the facts it covers; a `synthetic` one carries none
    "record_provenance": {"provenance": "synthetic"},
    # MIGRATION 0035 (QA-BUG-010): a QC correction request is pinned to failed -> passed, and a decision is one of two words
    "sample_qc_correction_requests": {"original_qc_status": "failed", "proposed_qc_status": "passed"},
    "sample_qc_correction_decisions": {"decision": "approved"},
    # MIGRATION 0036 (QA-BUG-002): a duplicate decision names at least one matched patient (an array column the generic seeding cannot synthesise)
    "patient_duplicate_decisions": {
        "decision": "registered_anyway",
        "matched_patient_ids": lambda: "{" + str(uuid.uuid4()) + "}",
    },
    "report_legal_hold_events": {"event": "released"},
    # MIGRATION 0046 (staff UI route 4): an analysis request's VCF path is absolute (the generated text is not)
    "analysis_requests": {"vcf_path": "/srv/synthetic/seed.vcf"},
    # MIGRATION 0047 (Soma knowledge base): bounded counts and positions the generic integer counter can run past
    "knowledge_documents": {"language": "en", "chunk_count": 1},
    "knowledge_chunks": {"chunk_index": 0},
    # MIGRATION 0049 (GEPER support): a thread entry is a reply with a body by a hospital author (the `kind_whole` / `author_whole` CHECKs relate
    # columns the catalogue-derived seeding leaves NULL); the author's key is random, like every seeded foreign key
    # MIGRATION 0050: a ticket raised here names its raiser (`support_tickets_raiser_known`; only an imported ticket has none)
    "support_tickets": {"created_by": lambda: uuid.uuid4()},
    "support_ticket_messages": {
        "kind": "reply",
        "body": "seed reply",
        "author_kind": "hospital",
        "author_user_id": lambda: uuid.uuid4(),
    },
    # a grant of support access expires after it is granted and within a day (`support_access_grants_window`)
    "support_access_grants": {"granted_at": "2026-08-01T12:00:00+00", "expires_at": "2026-08-01T16:00:00+00"},
    # MIGRATION 0050 (ask an Administrator): a thread entry is a reply with a body (the `kind_whole` CHECK relates columns the seeding leaves NULL)
    "staff_request_messages": {"kind": "reply", "body": "seed reply", "author_side": "sender"},
    # MIGRATION 0053 (support actions): an action row is one of three shapes (the `whole` CHECK relates columns the seeding leaves NULL)
    "support_access_actions": {"action": "setting_changed", "setting": "city", "new_value": "seed"},
    # MIGRATION 0056 (staff alerts): the kind and the subject type are paired (`staff_alerts_kind_subject`)
    "staff_alerts": {"kind": "new_order", "subject_type": "order"},
    # MIGRATION 0057 (pipeline runs): the pipeline's sample name has a fixed shape
    "pipeline_runs": {"pipeline_sample_ref": "GEPER-seed"},
    # MIGRATION 0058 (hospital computers): a seeded computer is a WAITING one, with its 32-byte code hash (unique) and the code's expiry
    "staff_computers": {
        "code_hash": lambda: hashlib.sha256(uuid.uuid4().bytes).digest(),
        "code_expires_at": "2026-08-01T12:15:00+00",
    },
    # MIGRATION 0060 (India privacy): the contact's address has the shape of one; an erasure's deletion time is at least 48 hours after approval
    "data_contact_versions": {"email": "seed-contact@org.test"},
    # (a seeded erasure is SCHEDULED far ahead, so `POST /admin/erasures/run-due` never acts on a seeded row whose foreign keys are random)
    "patient_erasures": {"approved_at": "2026-08-01T12:00:00+00", "delete_after": "2099-08-03T12:00:00+00"},
    "call_sets": {
        "source_vcf": b"x",
        "source_content_hash": hashlib.sha256(b"x").hexdigest(),
        "parsed_document": json.dumps(
            {
                "schema_version": "1",
                "assembly": "GRCh37",
                "record_class": "cnv",
                "records": [],
                "counts": {"records": 0},
            }
        ),
    },
}


def row_for(conn, table: str, org: Optional[uuid.UUID]) -> tuple[str, list]:
    """A syntactically complete INSERT for `table` carrying `org` (possibly None = a forged NULL organisation). Foreign keys are random
    (so a role-level INSERT test cannot succeed by accident; it is refused by the row policy before any key is looked at)."""
    literals = _check_literals(conn, table)
    names, values = [], []
    for col in columns_of(conn, table):
        if col["generated"] or col["identity"]:
            continue
        if col["name"] == "org_id":
            names.append("org_id")
            values.append(org)
        elif col["notnull"] and not col["hasdef"]:
            names.append(col["name"])
            values.append(literals.get(col["name"]) or _value(col["type"]))
    for key, value in _OVERRIDES.get(table, {}).items():
        value = value() if callable(value) else value
        if key in names:
            values[names.index(key)] = value
        else:
            names.append(key)
            values.append(value)
    quoted = ", ".join(f'"{n}"' for n in names)
    return f"INSERT INTO {table} ({quoted}) VALUES ({', '.join(['%s'] * len(names))})", values  # noqa: S608


def seed_table_for(conn, table: str, org: uuid.UUID) -> None:
    sql, values = row_for(conn, table, org)
    conn.execute(sql, values)


def new_token() -> bytes:
    return secrets.token_bytes(32)


def token_hash(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


def insert_session(conn, user: uuid.UUID, org: uuid.UUID, raw: Optional[bytes] = None, **cols) -> bytes:
    """SETUP ONLY: a live `sessions` row written by the superuser (the matrix tests need many; the real minting path is tested apart)."""
    raw = raw or new_token()
    conn.execute(
        "INSERT INTO sessions (user_id, org_id, created_at, expires_at, last_activity_at, idle_timeout_minutes, token_hash) "
        "VALUES (%s, %s, now(), now() + interval '8 hours', now(), 30, %s)",
        (user, org, token_hash(raw)),
    )
    for key, value in cols.items():
        conn.execute(f"UPDATE sessions SET {key} = %s WHERE token_hash = %s", (value, token_hash(raw)))  # noqa: S608
    return raw


def new_user(conn, org: uuid.UUID, email: str, role: str = "Administrator") -> uuid.UUID:
    """SETUP ONLY: a staff user with the password 'password' (bcrypt, 4 rounds) and one role assignment."""
    dao = DataAccess(conn, password_hasher=BcryptHasher(rounds=4))
    user = dao.create_user(org, email, PASSWORD)
    conn.execute(
        "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, now(), %s)",
        (user, org, role, user, "scratch" if role == "Approver" else None),
    )
    return user


class World:
    """Namespace for the module-scoped scratch world."""

    conn: Any
    a: uuid.UUID
    b: uuid.UUID
    user_a: uuid.UUID
    user_b: uuid.UUID
    token_a: bytes
    token_b: bytes
    tables: list[str]


def build_world() -> World:
    conn = build_database()
    w = World()
    w.conn = conn
    dao = DataAccess(conn, password_hasher=BcryptHasher(rounds=4))
    w.a, w.b = dao.create_organisation("Org A"), dao.create_organisation("Org B")
    w.user_a = new_user(conn, w.a, "priv@org.test")
    w.user_b = new_user(conn, w.b, "other@org.test")
    w.token_a = insert_session(conn, w.user_a, w.a)
    w.token_b = insert_session(conn, w.user_b, w.b)
    w.tables = org_scoped_tables(conn)
    conn.execute(
        "SET session_replication_role = replica"
    )  # foreign keys and (non-ALWAYS) triggers off, for SEEDING ONLY
    try:
        for org in (w.a, w.b):
            for table in w.tables:
                n = conn.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (org,)).fetchone()[0]  # noqa: S608
                if n == 0:
                    seed_table_for(conn, table, org)
        conn.execute(
            'INSERT INTO audit_log (org_id, "timestamp", action, details) VALUES (NULL, now(), %s, %s)',
            ("verify_orgless_row", json.dumps({})),
        )
    finally:
        conn.execute("SET session_replication_role = origin")
    return w


@pytest.fixture(scope="module")
def world():
    w = build_world()
    yield w
    w.conn.close()


# ── one statement, one transaction, always rolled back ───────────────────────────────────────────────────────────────────────────


def bind_statement(role: str, w: World, org: str = "a", job: Optional[str] = None) -> tuple[Optional[str], tuple]:
    """How `role` binds organisation `org` ('a' | 'b' | None for unbound), exactly as the application does."""
    if org is None:
        return None, ()
    org_id = getattr(w, org)
    token = getattr(w, f"token_{org}")
    if role == WEB:
        return "SELECT * FROM public.bind_tenant_by_hash(%s)", (token_hash(token),)
    if role == WORKER:
        return "SELECT public.worker_job_bind(%s, %s)", (job or f"verify-{org}-{uuid.uuid4().hex[:8]}", org_id)
    if role == RETENTION:
        return "SELECT public.bind_retention_tenant(%s)", (org_id,)
    return None, ()  # AUTH and APP are not tenant-bound


def outcome(connection, bind: tuple[Optional[str], tuple], sql: str, params: Any = None):
    """Run `sql` in its own transaction on a NON-autocommit `connection`, after `bind`, then roll back. Returns
    ("ok", rowcount, rows-or-None) or ("err", sqlstate, message)."""
    ps = psycopg()
    try:
        if bind[0]:
            connection.execute(bind[0], bind[1]).fetchall()
        cursor = connection.execute(sql, params)
        rows = cursor.fetchall() if cursor.description else None
        return ("ok", cursor.rowcount, rows)
    except ps.Error as exc:
        return ("err", exc.sqlstate, str(exc))
    finally:
        connection.rollback()


def snapshot(conn, tables: Iterable[str]) -> dict[str, str]:
    """Content hash of every row of every table, per organisation (NULL organisation included), for before/after comparison."""
    out = {}
    for t in tables:
        rows = conn.execute(
            f"SELECT coalesce(org_id::text, 'NULL'), md5(string_agg(x::text, '|' ORDER BY x::text)), count(*) FROM {t} x GROUP BY 1 ORDER BY 1"
        ).fetchall()  # noqa: S608
        out[t] = repr([(r[0], r[1], r[2]) for r in rows])
    return out
