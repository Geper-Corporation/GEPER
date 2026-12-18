# ruff: noqa: F811  (pytest fixtures are imported from the module that defines them: the repo-wide idiom)
"""
Enrolling a patient with a mobile number instead of an e-mail address (migration 0061).

In India a mobile number is what a patient has and an e-mail address often is not. Before 0061 such a patient
could not be enrolled at all, and so could never reach `set_own_patient_phone`, the method that would have
let them add the number -- the SMS machinery was built and locked behind a door only an address opened.

WHERE THE CONFIRMATION LIVES, AND WHY IT IS NOT HERE. `set_own_patient_phone` does not call
`clinical/phone_verify.py` either: the endpoint confirms the number and the data layer is told that it was
confirmed (`authorised_by` there, `phone_confirmed` here). This file therefore tests what the data layer
guarantees -- the number's shape, its uniqueness in the organisation, that `phone_verified_at` is written
with it, and that a number NOT declared confirmed is refused outright.
"""

from __future__ import annotations

import datetime

import pytest

from clinical.data_access import PatientLoginEmailInUseError, PatientLoginPhoneInUseError
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    conn,
    dao,
    org_a,
    org_b,
    session_a,
    session_b,
)

PASSWORD = "a sufficiently long portal password"
NUMBER = "+919876543210"


def _patient(dao, session, name="Ada Lovelace"):
    dao.assign_role(session, session.user_id, "Orderer", basis="mobile-first enrolment test")
    return dao.create_patient(session, name, datetime.date(1990, 12, 10), "F")


def _row(conn, login_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT email, phone, phone_verified_at, password_reset_required "
            "FROM patient_logins WHERE patient_login_id = %s",
            (login_id,),
        )
        return cur.fetchone()


def test_a_patient_can_be_enrolled_with_a_phone_and_no_email(dao, conn, session_a):
    login_id = dao.enrol_patient_login(
        session_a, _patient(dao, session_a), None, PASSWORD, phone=NUMBER, phone_confirmed=True
    )
    email, phone, verified_at, _ = _row(conn, login_id)
    assert email is None
    assert phone == NUMBER
    assert verified_at is not None


def test_a_patient_can_be_enrolled_with_both(dao, conn, session_a):
    login_id = dao.enrol_patient_login(
        session_a, _patient(dao, session_a), "both@portal.example", PASSWORD, phone=NUMBER, phone_confirmed=True
    )
    email, phone, _, _ = _row(conn, login_id)
    assert (email, phone) == ("both@portal.example", NUMBER)


def test_neither_contact_is_refused(dao, session_a):
    with pytest.raises(ValueError, match="e-mail address or a mobile number"):
        dao.enrol_patient_login(session_a, _patient(dao, session_a), None, PASSWORD)


def test_a_phone_is_stored_in_e164(dao, conn, session_a):
    """The number as an Indian patient writes it off their phone."""
    login_id = dao.enrol_patient_login(
        session_a, _patient(dao, session_a), None, PASSWORD, phone="+91 98765 43210", phone_confirmed=True
    )
    assert _row(conn, login_id)[1] == NUMBER


def test_a_hyphenated_number_is_stored_in_e164(dao, conn, session_a):
    login_id = dao.enrol_patient_login(
        session_a, _patient(dao, session_a), None, PASSWORD, phone="+91-98765-43210", phone_confirmed=True
    )
    assert _row(conn, login_id)[1] == NUMBER


@pytest.mark.parametrize("local", ["09876543210", "9876543210", "98765 43210"])
def test_a_local_format_number_is_refused_with_a_message(dao, session_a, local):
    """normalise_phone returns None for these. They must never be stored raw."""
    with pytest.raises(ValueError, match="international"):
        dao.enrol_patient_login(session_a, _patient(dao, session_a), None, PASSWORD, phone=local, phone_confirmed=True)


def test_an_unconfirmed_phone_is_never_stored(dao, session_a):
    with pytest.raises(ValueError, match="confirmed"):
        dao.enrol_patient_login(session_a, _patient(dao, session_a), None, PASSWORD, phone=NUMBER)


def test_a_phone_another_login_holds_is_refused(dao, session_a):
    dao.enrol_patient_login(
        session_a, _patient(dao, session_a, "First Patient"), None, PASSWORD, phone=NUMBER, phone_confirmed=True
    )
    with pytest.raises(PatientLoginPhoneInUseError):
        dao.enrol_patient_login(
            session_a, _patient(dao, session_a, "Second Patient"), None, PASSWORD, phone=NUMBER, phone_confirmed=True
        )


def test_the_same_phone_in_another_organisation_is_allowed(dao, session_a, session_b):
    dao.enrol_patient_login(session_a, _patient(dao, session_a), None, PASSWORD, phone=NUMBER, phone_confirmed=True)
    other = dao.enrol_patient_login(
        session_b, _patient(dao, session_b), None, PASSWORD, phone=NUMBER, phone_confirmed=True
    )
    assert other is not None


def test_an_email_only_enrolment_behaves_exactly_as_before(dao, conn, session_a):
    login_id = dao.enrol_patient_login(session_a, _patient(dao, session_a), "only@portal.example", PASSWORD)
    email, phone, verified_at, reset_required = _row(conn, login_id)
    assert (email, phone, verified_at) == ("only@portal.example", None, None)
    assert reset_required is True  # AUTH-14 is untouched


def test_a_taken_email_is_still_refused(dao, session_a):
    dao.enrol_patient_login(session_a, _patient(dao, session_a, "First"), "same@portal.example", PASSWORD)
    with pytest.raises(PatientLoginEmailInUseError):
        dao.enrol_patient_login(session_a, _patient(dao, session_a, "Second"), "same@portal.example", PASSWORD)


def test_the_handover_password_rule_still_applies_to_a_phone_enrolment(dao, conn, session_a):
    login_id = dao.enrol_patient_login(
        session_a, _patient(dao, session_a), None, PASSWORD, phone=NUMBER, phone_confirmed=True
    )
    assert _row(conn, login_id)[3] is True  # AUTH-14: the administrator's password is a hand-over password
