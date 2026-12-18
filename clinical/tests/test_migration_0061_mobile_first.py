"""
Migration 0061: a patient may hold a portal login with a mobile number and no e-mail address.

THE TRAP THIS FILE EXISTS FOR. Migration 0060 re-stated the e-mail uniqueness as
`UNIQUE NULLS NOT DISTINCT (org_id, email, guardian_id)` so that one address could hold both its own login
and a guardian login for a child. Under NULLS NOT DISTINCT two NULLs are equal, so dropping the column's
NOT NULL and changing nothing else would let a hospital enrol exactly ONE patient without an e-mail address
and refuse the second on a unique violation. `test_two_patients_can_each_hold_a_login_with_no_email` is the
test that catches that, and it is the reason the constraint is replaced rather than left alone.

Each test builds its own scratch database (clinical/tests/migration_db.py).
"""

from __future__ import annotations

import datetime as _dt
import pathlib
import uuid

import pytest

from clinical import migrate
from clinical.tests.migration_db import connect, require_psycopg, scratch_database

# Anchored on this file, not the working directory: the CI shards do not all run pytest from the repository root, and a
# relative path passes locally and fails there -- which is how this was found.
_ROOT = pathlib.Path(__file__).resolve().parents[2]

T = _dt.datetime(2026, 12, 18, tzinfo=_dt.timezone.utc)


def _upto(version):
    return tuple(m for m in migrate.discover() if m.version <= version)


def _at(dsn, version):
    with connect(dsn) as c:
        migrate.migrate(c, _upto(version))
        c.commit()


def _org_and_user(cur):
    """One organisation and one enroller. Raw SQL under the replica role: every chain above
    `patient_logins` is irrelevant to what 0061 constrains."""
    cur.execute("SET session_replication_role = replica")
    org, user = uuid.uuid4(), uuid.uuid4()
    cur.execute("INSERT INTO organisations (org_id, name, created_at) VALUES (%s, 'm0061', %s)", (org, T))
    cur.execute(
        "INSERT INTO users (user_id, org_id, email, password_hash, password_changed_at, created_at, updated_at) "
        "VALUES (%s, %s, 'u@m0061.example', 'x', %s, %s, %s)",
        (user, org, T, T, T),
    )
    return org, user


def _patient(cur, org):
    pid = uuid.uuid4()
    cur.execute(
        "INSERT INTO patients (patient_id, org_id, name, dob, sex, created_at) "
        "VALUES (%s, %s, 'M0061 Patient', %s, 'U', %s)",
        (pid, org, _dt.date(1984, 3, 2), T),
    )
    return pid


def _login(cur, org, user, patient_id, *, email=None, phone=None, phone_verified=True, guardian_id=None):
    """Insert one portal login directly. `phone_verified` False deliberately breaks
    patient_logins_phone_verified_together, which 0061 keeps."""
    login_id = uuid.uuid4()
    cur.execute(
        "INSERT INTO patient_logins (patient_login_id, patient_id, org_id, email, phone, phone_verified_at, "
        "                            password_hash, password_changed_at, password_reset_required, "
        "                            guardian_id, enrolled_by, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'x', %s, TRUE, %s, %s, %s, %s)",
        (
            login_id,
            patient_id,
            org,
            email,
            phone,
            (T if (phone is not None and phone_verified) else None),
            T,
            guardian_id,
            user,
            T,
            T,
        ),
    )
    return login_id


@pytest.fixture()
def world():
    require_psycopg()
    with scratch_database("m0061") as dsn:
        _at(dsn, 61)
        yield dsn


def test_two_patients_can_each_hold_a_login_with_no_email(world):
    """THE TRAP. Under 0060's NULLS NOT DISTINCT rule the second of these collided."""
    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        _login(cur, org, user, _patient(cur, org), phone="+919876543210")
        _login(cur, org, user, _patient(cur, org), phone="+919876543211")
        c.commit()
        cur.execute("SELECT count(*) FROM patient_logins WHERE org_id = %s AND email IS NULL", (org,))
        assert cur.fetchone()[0] == 2


def test_two_logins_cannot_share_an_email(world):
    import psycopg

    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        _login(cur, org, user, _patient(cur, org), email="same@m0061.example")
        with pytest.raises(psycopg.errors.UniqueViolation):
            _login(cur, org, user, _patient(cur, org), email="same@m0061.example")


def test_two_logins_cannot_share_a_phone(world):
    import psycopg

    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        _login(cur, org, user, _patient(cur, org), phone="+919876543210")
        with pytest.raises(psycopg.errors.UniqueViolation):
            _login(cur, org, user, _patient(cur, org), phone="+919876543210")


def test_one_email_can_hold_its_own_login_and_a_guardian_login(world):
    """0060's rule must survive 0061 untouched."""
    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        child = _patient(cur, org)
        guardian = uuid.uuid4()
        cur.execute(
            "INSERT INTO guardians (guardian_id, org_id, patient_id, full_name, relationship, recorded_by, recorded_at) "
            "VALUES (%s, %s, %s, 'A Parent', 'mother', %s, %s)",
            (guardian, org, child, user, T),
        )
        _login(cur, org, user, _patient(cur, org), email="parent@m0061.example")
        _login(cur, org, user, child, email="parent@m0061.example", guardian_id=guardian)
        c.commit()
        cur.execute(
            "SELECT count(*) FROM patient_logins WHERE org_id = %s AND email = %s", (org, "parent@m0061.example")
        )
        assert cur.fetchone()[0] == 2


def test_a_login_with_neither_email_nor_phone_is_refused(world):
    import psycopg

    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        with pytest.raises(psycopg.errors.CheckViolation):
            _login(cur, org, user, _patient(cur, org))


def test_an_existing_email_only_login_is_untouched(world):
    """Every row that existed before 0061 has email NOT NULL and no phone. It must still be valid."""
    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        login_id = _login(cur, org, user, _patient(cur, org), email="only@m0061.example")
        c.commit()
        cur.execute(
            "SELECT email, phone, phone_verified_at FROM patient_logins WHERE patient_login_id = %s", (login_id,)
        )
        assert cur.fetchone() == ("only@m0061.example", None, None)


def test_a_phone_without_phone_verified_at_is_still_refused(world):
    """patient_logins_phone_verified_together is kept: an unverified number is never stored."""
    import psycopg

    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        with pytest.raises(psycopg.errors.CheckViolation):
            _login(cur, org, user, _patient(cur, org), phone="+919876543210", phone_verified=False)


def test_the_migration_keeps_the_one_login_per_patient_rule(world):
    import psycopg

    with connect(world) as c, c.cursor() as cur:
        org, user = _org_and_user(cur)
        patient_id = _patient(cur, org)
        _login(cur, org, user, patient_id, email="first@m0061.example")
        with pytest.raises(psycopg.errors.UniqueViolation):
            _login(cur, org, user, patient_id, email="second@m0061.example")


def test_the_rollback_restores_the_not_null(world):
    """The rollback only succeeds when no phone-only login exists; its header says so."""

    sql = (_ROOT / "clinical" / "migrations_rollback" / "0061_patient_login_mobile_first.rollback.sql").read_text(
        encoding="utf-8"
    )
    with connect(world) as c, c.cursor() as cur:
        cur.execute(sql)
        c.commit()
        # pg_catalog, not information_schema: the latter is privilege-filtered, as clinical/migrate.py says.
        cur.execute(
            "SELECT attnotnull FROM pg_attribute WHERE attrelid = 'patient_logins'::regclass AND attname = 'email'"
        )
        assert cur.fetchone()[0] is True
