# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA area 9 + 11 (DB level): constraints, append-only audit, transaction rollback, backup/restore round-trip. Disposable scratch DB only."""

import os
import shutil
import subprocess
import urllib.parse
import uuid
import psycopg
import pytest
from clinical.tests.onb_http_support import env  # noqa: F401
from clinical.tests.onb_dao_support import Hospital

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]


def attempt(env, sql, params=()):
    """Run one statement in a savepoint; return ('ok'|'err', detail)."""
    try:
        with env.conn.transaction():
            env.conn.execute(sql, params)
        env.conn.commit()
        return "ok", ""
    except psycopg.Error as e:
        env.conn.rollback()
        return "err", f"{type(e).__name__}:{getattr(e, 'sqlstate', '')}"


def test_duplicate_user_email_within_org_refused(env):
    h = Hospital(env)
    _, email, _ = env.user(h.org)
    with pytest.raises(Exception):
        env.dao.create_user(h.org, email.upper(), "x" * 20)
    env.conn.rollback()


def test_same_email_in_two_orgs_allowed(env):
    a, b = Hospital(env), Hospital(env)
    env.user(a.org, email="shared@hospital.test")
    env.user(b.org, email="shared@hospital.test")


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) VALUES (gen_random_uuid(), gen_random_uuid(), 'x', '1990-01-01', 'F', now())",  # FK org
        "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) SELECT gen_random_uuid(), org_id, 'x', '1990-01-01', 'Q', now() FROM organisations LIMIT 1",  # CHECK sex
        "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) SELECT gen_random_uuid(), org_id, NULL, '1990-01-01', 'F', now() FROM organisations LIMIT 1",  # NOT NULL
    ],
)
def test_constraints_reject_bad_rows(env, sql):
    Hospital(env)
    kind, detail = attempt(env, sql)
    assert kind == "err", "constraint did not fire"
    print("CONSTRAINT", detail)


def test_application_roles_cannot_rewrite_audit_log(env):
    for r in ("clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"):
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            assert env.scalar("SELECT has_table_privilege(%s,'audit_log',%s)", (r, priv)) is False, (r, priv)


def test_audit_log_is_tamper_proof_even_for_the_owner(env):
    """QA-FINDING-003, migration 0028: the append-only trigger refuses the owner's ordinary UPDATE/DELETE/TRUNCATE. It does NOT stop a
    superuser who disables the trigger -- that is detected, not prevented, by the external anchors (docs/AUDIT_LOG_INTEGRITY.md)."""
    h = Hospital(env)
    assert attempt(env, "UPDATE audit_log SET action='tampered' WHERE org_id=%s", (h.org,))[0] == "err"
    assert attempt(env, "DELETE FROM audit_log WHERE org_id=%s", (h.org,))[0] == "err"


def test_transaction_rollback_leaves_no_partial_state(env):
    h = Hospital(env)
    before = env.scalar("SELECT count(*) FROM patients WHERE org_id=%s", (h.org,))
    try:
        with env.conn.transaction():
            env.conn.execute(
                "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) VALUES (gen_random_uuid(), %s, 'A', '1990-01-01', 'F', now())",
                (h.org,),
            )
            env.conn.execute(
                "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) VALUES (gen_random_uuid(), %s, 'B', '1990-01-01', 'BAD', now())",
                (h.org,),
            )
    except psycopg.Error:
        pass
    env.conn.rollback()
    assert env.scalar("SELECT count(*) FROM patients WHERE org_id=%s", (h.org,)) == before


def test_backup_and_restore_round_trip(env, tmp_path):
    pg_dump = shutil.which("pg_dump") or "/usr/lib/postgresql/16/bin/pg_dump"
    pg_restore = shutil.which("pg_restore") or "/usr/lib/postgresql/16/bin/pg_restore"
    h = Hospital(env)
    _, e, s = env.user(h.org, roles=("Orderer",))
    for i in range(25):
        env.dao.create_patient  # noqa: B018  (exists)
    env.conn.execute(
        "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) SELECT gen_random_uuid(), %s, 'P'||g, '1990-01-01', 'F', now() FROM generate_series(1,25) g",
        (h.org,),
    )
    env.conn.commit()
    dsn = os.environ["CLINICAL_TEST_DSN"]
    u = urllib.parse.urlparse(dsn)
    envv = dict(os.environ, PGPASSWORD=u.password or "")

    def tables_digest(conn):
        out = {}
        for t in ("organisations", "users", "patients", "audit_log", "role_assignments"):
            rows = conn.execute(f"SELECT md5(string_agg(x::text, '|' ORDER BY x::text)) FROM {t} x").fetchone()[0]
            out[t] = (conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0], rows)
        return out

    src = tables_digest(env.conn)
    dump = tmp_path / "b.dump"
    subprocess.run(
        [pg_dump, "-h", u.hostname, "-p", str(u.port), "-U", u.username, "-Fc", "-f", str(dump), u.path.lstrip("/")],
        check=True,
        env=envv,
    )
    admin = psycopg.connect(dsn, autocommit=True)
    dbname = "qa_restore_" + uuid.uuid4().hex[:6]
    admin.execute(f"CREATE DATABASE {dbname}")
    try:
        r = subprocess.run(
            [pg_restore, "-h", u.hostname, "-p", str(u.port), "-U", u.username, "-d", dbname, "--no-owner", str(dump)],
            env=envv,
            capture_output=True,
            text=True,
        )
        print("RESTORE rc", r.returncode, r.stderr[-300:])
        tgt = psycopg.connect(dsn.rsplit("/", 1)[0] + "/" + dbname)
        dst = tables_digest(tgt)
        tgt.close()
        print("BACKUP/RESTORE digest equal:", src == dst, {k: (src[k][0], dst[k][0]) for k in src})
        assert src == dst
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE)")
        admin.close()
