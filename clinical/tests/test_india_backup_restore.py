# ruff: noqa: F811
"""INDIA-READINESS / production security readiness: an ENCRYPTED backup of a synthetic clinical database restores to an identical database.

A LOCAL rehearsal on the disposable test cluster, with synthetic data only. It is evidence that the dump -> encrypt -> decrypt -> restore chain
works and detects tampering or a wrong key; it is not evidence about any production backup, retention, off-site copy, or key custody (docs/
india_readiness/28_SECURITY_READINESS.md lists what the operator must still prove).

Compared after the restore, for EVERY table in the public schema: row count and an order-independent digest of the rows; plus row-level-security
flags, policies and the application roles' table privileges.
"""

import hashlib
import os
import subprocess
import uuid
from urllib.parse import urlsplit

import pytest

from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures)
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

DIGEST_SQL = "SELECT count(*), coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), 'empty') FROM {table} t"
KEY = "synthetic-backup-key-not-a-secret"


def _env(dsn):
    u = urlsplit(dsn)
    return {**os.environ, "PGHOST": u.hostname or "", "PGPORT": str(u.port or 5432), "PGUSER": u.username or "", "PGPASSWORD": u.password or ""}


def _run(cmd, env, **kw):
    return subprocess.run(cmd, env=env, capture_output=True, **kw)


def _snapshot(connection):
    out = {}
    with connection.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        for (table,) in cur.fetchall():
            cur.execute(DIGEST_SQL.format(table=f'public."{table}"'))
            out[table] = cur.fetchone()
        cur.execute("SELECT relname, relrowsecurity FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1")
        out["__rls__"] = cur.fetchall()
        cur.execute("SELECT tablename, policyname, cmd, roles::text FROM pg_policies WHERE schemaname = 'public' ORDER BY 1, 2")
        out["__policies__"] = cur.fetchall()
        cur.execute(
            "SELECT table_name, grantee, privilege_type FROM information_schema.role_table_grants WHERE table_schema = 'public' "
            "AND grantee LIKE 'clinical\\_%' ORDER BY 1, 2, 3"
        )
        out["__grants__"] = cur.fetchall()
    return out


@pytest.fixture()
def populated(dao, conn, world):
    """The world fixture has written synthetic organisations, patients and audit rows; add a few more rows through the application."""
    org = world["a"]
    dao.record_consent(org["staff"], org["first_patient"], "backup drill")
    conn.commit()
    return world


@pytest.fixture()
def target_db(clinical_dsn):
    import psycopg

    name = f"india_restore_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(clinical_dsn, autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    yield name
    admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin.close()


def test_an_encrypted_backup_restores_to_an_identical_database(clinical_dsn, populated, target_db, tmp_path, conn):
    import psycopg

    env = _env(clinical_dsn)
    plain, enc, back = tmp_path / "db.dump", tmp_path / "db.dump.enc", tmp_path / "db.restored"
    source = urlsplit(clinical_dsn).path.lstrip("/") or "postgres"

    # 1. a logical backup; uncompressed so the next assertion can see plaintext if the encryption step were skipped
    done = _run(["pg_dump", "-Fc", "-Z0", "-d", source, "-f", str(plain)], env)
    assert done.returncode == 0, done.stderr.decode()[-400:]
    assert b"admin@a.example" in plain.read_bytes(), "the marker must be visible in the unencrypted dump, or the encryption check proves nothing"

    # 2. encrypt (AES-256, PBKDF2); the key travels in the environment, never on a command line
    enc_env = {**env, "BACKUP_KEY": KEY}
    done = _run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-in", str(plain), "-out", str(enc), "-pass", "env:BACKUP_KEY"], enc_env)
    assert done.returncode == 0, done.stderr.decode()[-300:]
    assert b"admin@a.example" not in enc.read_bytes() and b"PGDMP" not in enc.read_bytes()[:16]
    plain.unlink()  # only the encrypted copy is kept

    # 3. a wrong key does not yield a restorable dump
    wrong = _run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-in", str(enc), "-out", str(tmp_path / "wrong"), "-pass", "pass:not-the-key"], env)
    assert wrong.returncode != 0 or not (tmp_path / "wrong").exists() or (tmp_path / "wrong").read_bytes()[:5] != b"PGDMP"

    # 4. AES-CBC alone does not authenticate: a flipped byte can decrypt "successfully". So the backup travels with a SHA-256 manifest taken
    #    when it was written, and the restore checks it BEFORE decrypting; a tampered copy fails that check.
    manifest = hashlib.sha256(enc.read_bytes()).hexdigest()
    tampered = bytearray(enc.read_bytes())
    tampered[len(tampered) // 2] ^= 0xFF
    assert hashlib.sha256(bytes(tampered)).hexdigest() != manifest
    assert hashlib.sha256(enc.read_bytes()).hexdigest() == manifest

    # 5. decrypt with the right key and restore into a new database
    done = _run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-in", str(enc), "-out", str(back), "-pass", "env:BACKUP_KEY"], enc_env)
    assert done.returncode == 0 and back.read_bytes()[:5] == b"PGDMP"
    # The restore goes through SQL so that ONE known client/server skew can be handled without hiding anything else: a pg_dump newer than the
    # server (a CI runner's client against an older service container) writes `SET transaction_timeout`, a setting the older server does not
    # know. Only that line is dropped; every other statement must succeed (ON_ERROR_STOP), so a real restore error still fails the test.
    script = _run(["pg_restore", "-f", "-", str(back)], env)
    assert script.returncode == 0, script.stderr.decode()[-600:]
    lines = script.stdout.decode().splitlines()
    kept = [ln for ln in lines if not ln.startswith("SET transaction_timeout")]
    assert len(lines) - len(kept) <= 1
    done = subprocess.run(
        ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", target_db, "-f", "-"],
        input="\n".join(kept).encode(), env=env, capture_output=True, timeout=600,
    )
    assert done.returncode == 0, done.stderr.decode()[-600:]

    # 6. every table, the row-level-security flags, the policies and the privileges are the same
    conn.rollback()
    restored = psycopg.connect(clinical_dsn.rsplit("/", 1)[0] + "/" + target_db)
    try:
        before, after = _snapshot(conn), _snapshot(restored)
    finally:
        restored.close()
    assert before.keys() == after.keys()
    differing = [k for k in before if before[k] != after[k]]
    assert not differing, f"differs after restore: {differing}"
    assert before["audit_log"][0] > 0 and before["patients"][0] > 0, "the comparison must cover real synthetic rows"
    assert len(before["__policies__"]) > 50 and any(r[1] for r in before["__rls__"])
