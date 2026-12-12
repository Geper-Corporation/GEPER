"""
Regression tests for the one-run-per-database claim (clinical/tests/db_guard.py::claim_database).

THE FAILURE IT PREVENTS: every database fixture runs `DROP SCHEMA public CASCADE`; two runs against one database corrupt each other
(reproduced: 25 spurious 401/KeyError failures across two concurrent runs of a file that alone passes 38/38).
These tests use REAL second processes against the real database -- an in-process fake would not show that a lock is per-session.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from clinical.tests import db_guard

REPO_ROOT = Path(__file__).resolve().parents[2]
DSN = os.getenv(db_guard.DSN_ENV)

pytestmark = pytest.mark.skipif(not DSN, reason="needs CLINICAL_TEST_DSN (a disposable database)")

PROBE = textwrap.dedent(
    """
    import sys
    from _pytest.outcomes import Exit
    from clinical.tests import db_guard
    try:
        db_guard.claim_database(sys.argv[1])
    except Exit as exc:
        print("REFUSED", exc.returncode)
        sys.exit(0)
    print("CLAIMED")
    """
)


def _probe(dsn: str, with_token: bool = False) -> str:
    env = dict(os.environ)
    env.pop(db_guard.CLAIM_TOKEN_ENV, None)
    if with_token:
        env[db_guard.CLAIM_TOKEN_ENV] = os.environ[db_guard.CLAIM_TOKEN_ENV]
    done = subprocess.run([sys.executable, "-c", PROBE, dsn], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-600:]
    return done.stdout.strip()


@pytest.fixture()
def held():
    """This session's claim on the main database (taken at session start by conftest; taken here too if the run skipped that path)."""
    db_guard.claim_database(DSN)
    return DSN


def test_a_second_independent_run_on_the_same_database_is_refused_with_exit_4(held):
    assert _probe(held) == "REFUSED 4"


def test_the_refusal_names_the_database_but_never_the_password():
    message = db_guard.claim_message("postgresql://user:s3cret-pw@db.example:5432/clinical")
    assert "db.example" in message and "clinical" in message
    assert "s3cret-pw" not in message and "DROP SCHEMA" in message


def test_a_child_session_started_by_a_test_inherits_the_claim_and_is_let_through(held):
    assert _probe(held, with_token=True) == "CLAIMED"


def test_claiming_twice_in_one_process_is_idempotent(held):
    db_guard.claim_database(held)
    db_guard.claim_database(held)
    assert _probe(held) == "REFUSED 4"


def test_a_different_database_on_the_same_server_is_not_blocked(held):
    import psycopg

    name = "claim_probe_" + uuid.uuid4().hex[:8]
    admin = psycopg.connect(held, autocommit=True)
    try:
        admin.execute(f"CREATE DATABASE {name}")
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        other = make_conninfo(held, dbname=name)
        assert conninfo_to_dict(other)["dbname"] == name
        assert _probe(other) == "CLAIMED"
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def test_the_claim_dies_with_its_connection_so_a_crashed_run_leaves_nothing_behind():
    import psycopg
    from psycopg.conninfo import make_conninfo

    name = "claim_probe_" + uuid.uuid4().hex[:8]
    admin = psycopg.connect(DSN, autocommit=True)
    try:
        admin.execute(f"CREATE DATABASE {name}")
        target = make_conninfo(DSN, dbname=name)
        holder = psycopg.connect(target, autocommit=True)
        assert holder.execute("SELECT pg_try_advisory_lock(%s)", (db_guard.CLAIM_KEY,)).fetchone()[0] is True
        assert _probe(target) == "REFUSED 4"
        holder.close()  # what a crash does
        assert _probe(target) == "CLAIMED"
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


def test_an_unreachable_database_is_left_to_the_reachability_gate():
    """The claim must not invent its own failure for a database that is simply down: that message belongs to the gate."""
    db_guard.claim_database("postgresql://nobody:x@127.0.0.1:1/none")  # returns quietly
