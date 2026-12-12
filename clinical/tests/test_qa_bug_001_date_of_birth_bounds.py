"""
QA-BUG-001 regression: a patient's date of birth is a real, plausible date.

THE APPROVED REQUIREMENT (docs/qa/BUG_REPORT.md, PAT-05): "reject `dob > today`", plus "ideally also an upper age sanity bound". TODAY is the
date of the service's injected clock (UTC) -- the system has no organisation timezone to read a local date from -- and there is NO tolerance:
tomorrow is refused. KNOWN BOUNDARY, pinned below so it is a stated decision and not a surprise: a clinic ahead of UTC (India is UTC+5:30)
that registers a baby born between local midnight and 05:30 on the SAME local day is refused until UTC reaches that date. Whether to add a
per-organisation timezone or an explicit tolerance is a product decision and is NOT made here.

Before the fix `DataAccess.create_patient` only PARSED the date, so `2999-01-01` was stored (HTTP 201) and a patient with a negative age
could reach a clinical report. The check runs AFTER the role gate and the format parse (the existing ordering test in
test_w162_registration_and_consent.py still pins that an unauthorised caller's refusal never depends on the body) and uses the injected clock.
"""

from __future__ import annotations

import datetime as dt

import pytest

from clinical.data_access import PATIENT_MAX_AGE_YEARS, AuthorizationError
from clinical.tests import test_w162_registration_and_consent as _w162

clinical_dsn = _w162.clinical_dsn
conn = _w162.conn
dao = _w162.dao
world = _w162.world
client = _w162.client
reset_the_login_throttle = _w162.reset_the_login_throttle
reader = _w162.reader


class _Frozen:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now


NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.timezone.utc)
TODAY = NOW.date()


@pytest.fixture()
def clocked(dao):
    dao._clock = _Frozen(NOW)
    return dao


def _register(dao, world, dob):
    return dao.create_patient(world["a"]["orderer"], "Dob Probe", dob, "F")


class TestAcceptedDates:
    @pytest.mark.parametrize(
        "dob",
        [
            TODAY,  # born today: accepted
            TODAY - dt.timedelta(days=1),
            dt.date(2000, 2, 29),  # a real leap day
            dt.date(TODAY.year - PATIENT_MAX_AGE_YEARS, TODAY.month, TODAY.day),  # exactly 150 years ago: the oldest accepted date
        ],
    )
    def test_a_plausible_date_is_stored(self, clocked, world, dob):
        assert _register(clocked, world, dob)

    def test_the_iso_string_form_is_checked_the_same_way(self, clocked, world):
        assert _register(clocked, world, "1990-05-04")


class TestTheBoundaryIsExactAndTheClockIsTheServices:
    def test_the_age_bound_is_exact_to_the_day_not_to_the_year(self, dao, world):
        dao._clock = _Frozen(dt.datetime(2026, 3, 1, 9, 0, tzinfo=dt.timezone.utc))
        assert _register(dao, world, dt.date(1876, 3, 1))
        with pytest.raises(ValueError, match="years ago"):
            _register(dao, world, dt.date(1876, 2, 28))

    def test_a_leap_day_clock_does_not_crash_the_cut_off(self, dao, world):
        dao._clock = _Frozen(dt.datetime(2028, 2, 29, 9, 0, tzinfo=dt.timezone.utc))  # 150 years earlier has no 29 February
        assert _register(dao, world, dt.date(1878, 2, 28))
        with pytest.raises(ValueError, match="years ago"):
            _register(dao, world, dt.date(1878, 2, 27))

    def test_KNOWN_BOUNDARY_a_birth_on_the_local_date_ahead_of_utc_is_refused_until_utc_reaches_it(self, dao, world):
        """01:00 on 10 Dec in Kolkata is 19:30 on 9 Dec UTC. The service's date is the UTC one, so the local date of birth is 'tomorrow'. This
        is the approved rule applied literally; whether to change it (an organisation timezone, or a stated tolerance) is a product decision."""
        dao._clock = _Frozen(dt.datetime(2026, 12, 9, 19, 30, tzinfo=dt.timezone.utc))
        with pytest.raises(ValueError, match="future"):
            _register(dao, world, dt.date(2026, 12, 10))
        dao._clock = _Frozen(dt.datetime(2026, 12, 9, 23, 59, tzinfo=dt.timezone.utc))
        with pytest.raises(ValueError, match="future"):
            _register(dao, world, dt.date(2026, 12, 10))
        dao._clock = _Frozen(dt.datetime(2026, 12, 10, 0, 0, tzinfo=dt.timezone.utc))
        assert _register(dao, world, dt.date(2026, 12, 10))


class TestRefusedDates:
    @pytest.mark.parametrize(
        "dob",
        [
            "2999-01-01",
            (TODAY + dt.timedelta(days=1)).isoformat(),  # TOMORROW is refused: the approved rule is `dob > today`, with no tolerance
            dt.date(TODAY.year + 1, 1, 1),
        ],
    )
    def test_a_future_date_is_refused(self, clocked, world, dob):
        with pytest.raises(ValueError, match="future"):
            _register(clocked, world, dob)

    @pytest.mark.parametrize(
        "dob",
        [
            "1099-05-04",
            dt.date(TODAY.year - PATIENT_MAX_AGE_YEARS, TODAY.month, TODAY.day) - dt.timedelta(days=1),  # one day past the bound
            dt.date(1, 1, 1),
        ],
    )
    def test_an_impossibly_old_date_is_refused(self, clocked, world, dob):
        with pytest.raises(ValueError, match="years ago"):
            _register(clocked, world, dob)

    @pytest.mark.parametrize("dob", [dt.datetime(1990, 1, 1, 8, 30), 19900101, None, b"1990-01-01"])
    def test_a_non_date_value_is_a_value_error_not_a_server_error(self, clocked, world, dob):
        with pytest.raises(ValueError):
            _register(clocked, world, dob)

    def test_a_refused_date_stores_no_row(self, clocked, world, conn):
        with pytest.raises(ValueError):
            _register(clocked, world, "2999-01-01")
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM patients WHERE name = 'Dob Probe'")
            assert cur.fetchone()[0] == 0
        conn.rollback()

    def test_the_role_gate_still_answers_first(self, clocked, world):
        """An unauthorised caller gets the authorisation refusal even with an impossible body: the date check is below the gate."""
        with pytest.raises(AuthorizationError):
            clocked.create_patient(world["a"]["labtech"], "Dob Probe", "2999-01-01", "F")


class TestOverHttp:
    @pytest.mark.parametrize("dob", ["2999-01-01", "1099-05-04"])
    def test_an_implausible_date_is_a_400_and_stores_nothing(self, client, world, reader, dob):
        cookie = _w162._staff_cookie(client, world["a"]["org_id"], world["a"]["orderer_email"])
        response = _w162._register_over_http(client, cookie, name="Http Dob Probe", dob=dob, sex="F")
        assert response.status_code == 400, response.text
        assert "Date of birth" in response.json()["detail"]
        assert reader.list_patients(world["a"]["orderer"], q="Http Dob Probe")["total"] == 0

    def test_a_plausible_date_is_still_a_201(self, client, world):
        cookie = _w162._staff_cookie(client, world["a"]["org_id"], world["a"]["orderer_email"])
        response = _w162._register_over_http(client, cookie, name="Http Dob Ok", dob="1985-06-15", sex="F")
        assert response.status_code == 201, response.text
