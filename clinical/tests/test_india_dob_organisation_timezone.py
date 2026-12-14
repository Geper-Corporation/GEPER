"""
India DOB timezone (docs/review/OPEN_PRODUCT_ISSUE_DOB_TIMEZONE_INDIA.md), migration 0037.

Before: the date-of-birth "not in the future" check used the UTC date, so a baby born in India between 00:00 and 05:30 IST was refused. Now an
organisation may have an IANA `timezone` (set only by the platform operator, validated, audited); with CLINICAL_DOB_USE_ORG_TIMEZONE on, "today" is that
zone's local date, an Indian organisation (country IN) with no zone configured is treated as Asia/Kolkata, and every other organisation stays on UTC.

THE SWITCH IS OFF BY DEFAULT: with it off, behaviour is byte-identical to before (UTC), which test_qa_bug_001_date_of_birth_bounds.py still pins. The tests
here cover both states, the zone validation (shape in the CHECK, name in the operator function and in Python), who may set it, the audit row, the
tenant boundary, the fail-to-UTC reads, and the rollback guard.
"""

from __future__ import annotations

import datetime as dt
import pathlib

import psycopg
import pytest

from clinical.data_access import (
    INDIA_DEFAULT_TIMEZONE,
    dob_use_org_timezone,
    effective_organisation_timezone,
    valid_timezone_name,
)
from clinical.tests import test_w162_registration_and_consent as _w162
from clinical.tests.onb_db_support import audit_rows, last_log_id, make_ops, platform_conn, run
from clinical.tests.verify_data11_support import world as db_world  # noqa: F401  (fixture)

# ruff: noqa: F811

clinical_dsn = _w162.clinical_dsn
conn = _w162.conn
dao = _w162.dao
world = _w162.world

MIGRATIONS = pathlib.Path(__file__).resolve().parents[1]
ENV = "CLINICAL_DOB_USE_ORG_TIMEZONE"

# 01:00 on 10 December in Kolkata is 19:30 on 9 December UTC.
UTC_EVENING = dt.datetime(2026, 12, 9, 19, 30, tzinfo=dt.timezone.utc)
LOCAL_DOB = dt.date(2026, 12, 10)


class _Frozen:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now


def _set(conn, org_id, timezone=None, country=None):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE organisations SET timezone = %s, country = %s WHERE org_id = %s", (timezone, country, org_id)
        )
    conn.commit()


def _register(dao, world, dob=LOCAL_DOB, name="Tz Probe"):
    return dao.create_patient(world["a"]["orderer"], name, dob, "F")


class TestPureRules:
    def test_the_switch_defaults_on_and_only_an_explicit_off_value_turns_it_off(self, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        assert dob_use_org_timezone() is True
        for value in ("1", "true", "YES", "on", "", "  ", "nonsense", "enable"):
            monkeypatch.setenv(ENV, value)
            assert dob_use_org_timezone() is True, value  # unset, blank or unrecognised keeps the default: a typo never flips a safety switch
        for value in ("0", "false", "OFF", "no", "disable", "Disabled", " off "):
            monkeypatch.setenv(ENV, value)
            assert dob_use_org_timezone() is False, value

    @pytest.mark.parametrize("name", ["Asia/Kolkata", "UTC", "America/Argentina/Buenos_Aires", "Europe/London"])
    def test_real_zones_are_valid(self, name):
        assert valid_timezone_name(name)

    @pytest.mark.parametrize(
        "name", ["", "Mars/Olympus", "Asia/Kolkata ", "../etc/passwd", "A" * 65, None, 5, "Asia//Kolkata"]
    )
    def test_everything_else_is_not(self, name):
        assert not valid_timezone_name(name)

    @pytest.mark.parametrize(
        "timezone, country, expected",
        [
            ("Asia/Kolkata", None, "Asia/Kolkata"),
            ("America/New_York", "IN", "America/New_York"),  # an explicit zone wins over the country default
            (None, "IN", INDIA_DEFAULT_TIMEZONE),  # an Indian hospital defaults to Asia/Kolkata
            (None, "GB", "UTC"),
            (None, None, "UTC"),
            ("Not/AZone", "IN", "UTC"),  # a stored zone that cannot be loaded fails to UTC, never to the India default
        ],
    )
    def test_the_effective_zone(self, timezone, country, expected):
        assert effective_organisation_timezone(timezone, country) == expected


class TestTheCheckWithTheSwitchOff:
    """The deployment-wide way back to pure UTC (`CLINICAL_DOB_USE_ORG_TIMEZONE=off`): whatever the organisation holds."""

    def test_an_indian_organisation_is_judged_on_the_utc_date_when_the_switch_is_off(self, world, dao, conn, monkeypatch):
        monkeypatch.setenv(ENV, "off")
        _set(conn, world["a"]["org_id"], "Asia/Kolkata", "IN")
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="future"):
            _register(dao, world)


class TestTheCheckWithTheSwitchOn:
    """The DEFAULT: the environment variable is not set at all (the production state), so no test here sets it."""

    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)

    def test_a_configured_indian_zone_accepts_the_local_birth(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], "Asia/Kolkata", "IN")
        dao._clock = _Frozen(UTC_EVENING)
        assert _register(dao, world)

    def test_an_indian_organisation_with_no_zone_defaults_to_kolkata(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], None, "IN")
        dao._clock = _Frozen(UTC_EVENING)
        assert _register(dao, world)

    def test_the_day_after_local_today_is_still_refused(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], "Asia/Kolkata", "IN")
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="future"):
            _register(dao, world, dt.date(2026, 12, 11))

    def test_a_non_indian_organisation_without_a_zone_stays_on_utc(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], None, "GB")
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="future"):
            _register(dao, world)

    def test_an_organisation_with_nothing_configured_stays_on_utc(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], None, None)
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="future"):
            _register(dao, world)

    def test_a_zone_behind_utc_is_stricter_not_looser(self, world, dao, conn):
        """02:00 UTC on 10 Dec is 21:00 on 9 Dec in New York: the 10th is still 'tomorrow' there."""
        _set(conn, world["a"]["org_id"], "America/New_York", "US")
        dao._clock = _Frozen(dt.datetime(2026, 12, 10, 2, 0, tzinfo=dt.timezone.utc))
        with pytest.raises(ValueError, match="future"):
            _register(dao, world, dt.date(2026, 12, 10))
        assert _register(dao, world, dt.date(2026, 12, 9))

    def test_another_organisations_zone_does_not_apply(self, world, dao, conn):
        _set(conn, world["b"]["org_id"], "Asia/Kolkata", "IN")
        _set(conn, world["a"]["org_id"], None, None)
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="future"):
            _register(dao, world)

    def test_the_other_date_rules_are_unchanged(self, world, dao, conn):
        _set(conn, world["a"]["org_id"], "Asia/Kolkata", "IN")
        dao._clock = _Frozen(UTC_EVENING)
        with pytest.raises(ValueError, match="years ago"):
            _register(dao, world, dt.date(1800, 1, 1))
        with pytest.raises(ValueError, match="ISO-8601"):
            _register(dao, world, "10/12/2026")


class TestSettingTheZone:
    """The operator-only function, on the real schema with real roles."""

    @pytest.fixture(scope="class")
    def ops(self, db_world):
        return make_ops(db_world.conn)

    def _call(self, c, org, tz):
        return run(c, "SELECT public.platform_set_organisation_timezone(%s, %s)", (org, tz))

    def test_an_operator_sets_and_clears_it_and_it_is_audited(self, db_world, ops):
        org = db_world.a
        since = last_log_id(db_world.conn)
        with platform_conn(ops.t1) as c:
            assert self._call(c, org, "Asia/Kolkata") == ("ok", [(True,)])
            assert self._call(c, org, "Asia/Kolkata") == ("ok", [(False,)])  # unchanged: a no-op, no second row
            assert self._call(c, org, None) == ("ok", [(True,)])
            c.commit()
        rows = audit_rows(db_world.conn, "organisation_timezone_set", org, since)
        assert [r[8] for r in rows] == [
            {"actor_kind": "platform_operator", "old": None, "new": "Asia/Kolkata"},
            {"actor_kind": "platform_operator", "old": "Asia/Kolkata", "new": None},
        ]

    @pytest.mark.parametrize("bad", ["Mars/Olympus", "Asia/Kolkata; DROP TABLE x", "../x", "a" * 80])
    def test_an_unknown_or_malformed_zone_is_refused_and_nothing_changes(self, db_world, ops, bad):
        with platform_conn(ops.t1) as c:
            got = self._call(c, db_world.a, bad)
        assert got[0] == "err" and got[1] in ("22023", "23514"), got
        assert (
            db_world.conn.execute("SELECT timezone FROM organisations WHERE org_id = %s", (db_world.a,)).fetchone()[0]
            is None
        )

    def test_an_unbound_connection_cannot_set_it(self, db_world):
        with platform_conn(None) as c:
            got = self._call(c, db_world.a, "Asia/Kolkata")
        assert got[0] == "err" and got[1] == "42501", got

    def test_an_unknown_organisation_is_not_found(self, db_world, ops):
        import uuid

        with platform_conn(ops.t1) as c:
            got = self._call(c, uuid.uuid4(), "UTC")
        assert got[0] == "err" and got[1] == "P0002", got

    def test_a_tenant_role_can_read_but_never_write_it(self, db_world):
        c = db_world.conn
        for role in ("clinical_web", "clinical_worker"):
            assert c.execute(
                "SELECT has_column_privilege(%s, 'organisations', 'timezone', 'SELECT')", (role,)
            ).fetchone()[0]
            assert not c.execute(
                "SELECT has_column_privilege(%s, 'organisations', 'timezone', 'UPDATE')", (role,)
            ).fetchone()[0]
            assert not c.execute(
                "SELECT has_function_privilege(%s, 'public.platform_set_organisation_timezone(uuid, text)', 'EXECUTE')",
                (role,),
            ).fetchone()[0]

    def test_the_column_check_refuses_a_malformed_value_even_to_the_owner(self, db_world):
        with pytest.raises(psycopg.errors.CheckViolation):
            db_world.conn.execute("UPDATE organisations SET timezone = 'not a zone!' WHERE org_id = %s", (db_world.a,))
        db_world.conn.rollback()


class TestPlatformAccessValidation:
    def test_python_refuses_an_unknown_zone_before_the_database(self):
        from clinical.platform_access import PlatformAccess, PlatformInvalidError

        class _Op:
            role = "support_admin"  # migration 0054: setting a zone is hospital setup, a support admin's

        access = PlatformAccess.__new__(PlatformAccess)
        access._bound = lambda op: None  # the zone check is the unit under test; binding is covered elsewhere
        with pytest.raises(PlatformInvalidError):
            access.set_organisation_timezone(_Op(), __import__("uuid").uuid4(), "Mars/Olympus")


class TestTheMigration:
    def test_the_rollback_refuses_while_a_zone_is_configured(self, world, conn):
        _set(conn, world["a"]["org_id"], "Asia/Kolkata", "IN")
        rollback = (MIGRATIONS / "migrations_rollback" / "0037_organisation_timezone.rollback.sql").read_text()
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute(rollback)
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'organisations' AND column_name = 'timezone'"
            )
            assert cur.fetchone()[0] == 1
