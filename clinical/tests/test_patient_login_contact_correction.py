# ruff: noqa: F811  (pytest fixtures are imported from the module that defines them: the repo-wide idiom)
"""
Correcting a wrong contact on a patient's portal login (migration 0061).

WHY THE ROW IS UPDATED RATHER THAN REPLACED. `patient_logins_one_per_patient` is
UNIQUE NULLS NOT DISTINCT (org_id, patient_id, guardian_id), so a patient cannot hold a second own login: there is no
revoke-and-re-enrol path, and a desk that typed the address wrong had, before this, no way to put it right at all.

WHAT A CORRECTION MUST DO, and what these tests pin: the new contact works, THE OLD ONE STOPS WORKING, and every live
session on that credential ends -- because a contact typed wrongly may be somebody else's, and whoever was reached by it
must not keep a session. The audit row names the credential and says WHICH contact changed, never to what.
"""

from __future__ import annotations

import datetime as dt

import pytest

from clinical.data_access import (
    AuthorizationError,
    NotFoundError,
    PatientLoginEmailInUseError,
    PatientLoginPhoneInUseError,
)
from clinical.tests.test_privilege_boundary import DSN, conn, dao, seeded, tenant  # noqa: F401  (fixtures)
from clinical.tests.test_stab_auth14_credential_lifecycle import (  # noqa: F401  (fixtures and helpers)
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    legacy_http,
    people,
)
from clinical.tests.test_stab_data11_tenant_isolation import world  # noqa: F401  (fixtures)

GOOD = "a-sound-passphrase-1"
GOOD2 = "another-sound-passphrase-2"
WRONG_ADDRESS = "typo.at.the.desk@mail.test"
RIGHT_ADDRESS = "the.patients.own@mail.test"
NUMBER = "+919876543210"


@pytest.fixture()
def admin(dao, world):
    return dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)


def _enrolled(dao, admin, email=WRONG_ADDRESS, name="Correction Patient"):
    patient = dao.create_patient(admin, name, dt.date(1991, 2, 2), "F")
    login_id = dao.enrol_patient_login(admin, patient, email, GOOD)
    dao.reset_patient_password(admin, login_id, GOOD2)
    return login_id


def _contact(conn, login_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT email, phone, phone_verified_at FROM patient_logins WHERE patient_login_id = %s", (login_id,)
        )
        return cur.fetchone()


def _live_sessions(conn, login_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM patient_sessions WHERE patient_login_id = %s AND terminated_at IS NULL",
            (login_id,),
        )
        return cur.fetchone()[0]


class TestCorrectingTheAddress:
    def test_the_address_is_replaced_on_the_existing_row(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin)
        dao.correct_patient_login_contact(admin, login_id, email=RIGHT_ADDRESS)
        assert _contact(conn, login_id)[0] == RIGHT_ADDRESS

    def test_the_patient_signs_in_with_the_corrected_address(self, conn, dao, legacy_http, world, people, admin):
        login_id = _enrolled(dao, admin)
        dao.correct_patient_login_contact(admin, login_id, email=RIGHT_ADDRESS)
        r = legacy_http.post(
            "/portal/login", json={"email": RIGHT_ADDRESS, "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 204, r.text

    def test_the_wrong_address_stops_working(self, conn, dao, legacy_http, world, people, admin):
        """The address may be somebody else's; it must not keep opening this credential."""
        login_id = _enrolled(dao, admin)
        dao.correct_patient_login_contact(admin, login_id, email=RIGHT_ADDRESS)
        r = legacy_http.post(
            "/portal/login", json={"email": WRONG_ADDRESS, "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 401, r.text

    def test_live_sessions_end(self, conn, dao, legacy_http, world, people, admin):
        login_id = _enrolled(dao, admin)
        assert (
            legacy_http.post(
                "/portal/login", json={"email": WRONG_ADDRESS, "org_id": str(world["a"]), "password": GOOD2}
            ).status_code
            == 204
        )
        assert _live_sessions(conn, login_id) >= 1
        dao.correct_patient_login_contact(admin, login_id, email=RIGHT_ADDRESS)
        assert _live_sessions(conn, login_id) == 0

    def test_an_address_another_login_holds_is_refused(self, conn, dao, world, people, admin):
        _enrolled(dao, admin, email="taken@mail.test", name="First Patient")
        login_id = _enrolled(dao, admin, name="Second Patient")
        with pytest.raises(PatientLoginEmailInUseError):
            dao.correct_patient_login_contact(admin, login_id, email="taken@mail.test")


class TestCorrectingTheNumber:
    def test_a_confirmed_number_replaces_the_address(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin)
        dao.correct_patient_login_contact(admin, login_id, phone=NUMBER, phone_confirmed=True)
        email, phone, verified_at = _contact(conn, login_id)
        assert phone == NUMBER and verified_at is not None
        assert email == WRONG_ADDRESS  # the address is left alone unless it is named

    def test_an_unconfirmed_number_is_refused(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin)
        with pytest.raises(ValueError, match="confirmed"):
            dao.correct_patient_login_contact(admin, login_id, phone=NUMBER)

    def test_a_local_format_number_is_refused(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin)
        with pytest.raises(ValueError, match="international"):
            dao.correct_patient_login_contact(admin, login_id, phone="09876543210", phone_confirmed=True)

    def test_a_number_another_login_holds_is_refused(self, conn, dao, world, people, admin):
        first = _enrolled(dao, admin, email="holder@mail.test", name="Holder Patient")
        dao.correct_patient_login_contact(admin, first, phone=NUMBER, phone_confirmed=True)
        second = _enrolled(dao, admin, name="Other Patient")
        with pytest.raises(PatientLoginPhoneInUseError):
            dao.correct_patient_login_contact(admin, second, phone=NUMBER, phone_confirmed=True)


class TestWhatACorrectionMayNotDo:
    def test_naming_nothing_is_refused(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin)
        with pytest.raises(ValueError):
            dao.correct_patient_login_contact(admin, login_id)

    def test_removing_the_only_contact_is_refused(self, conn, dao, world, people, admin):
        """A login must keep a way to reach its owner: patient_logins_has_a_contact, in words."""
        login_id = _enrolled(dao, admin)
        with pytest.raises(ValueError):
            dao.correct_patient_login_contact(admin, login_id, email=None, remove_email=True)

    def test_a_credential_in_another_organisation_is_not_found(self, conn, dao, world, people, admin):
        """A REAL credential in another tenant, named by that tenant's own Administrator: it must read exactly like an
        invented one, because the org predicate is bound from the session and never from the argument."""
        login_id = _enrolled(dao, admin)
        other = dao.login("badmin@org.test", world["b"], "badmin-pass-1")
        with pytest.raises(NotFoundError):
            dao.correct_patient_login_contact(other, login_id, email=RIGHT_ADDRESS)

    def test_only_an_administrator_may_correct_a_contact(self, conn, dao, world, people, admin):
        """An Orderer in the SAME organisation, naming a credential that really is there: the gate is the first
        statement of the method, so the refusal is a function of the caller's roles and nothing else."""
        login_id = _enrolled(dao, admin)
        orderer = dao.login("orderer@org.test", world["a"], "orderer-pass-1")
        with pytest.raises(AuthorizationError):
            dao.correct_patient_login_contact(orderer, login_id, email=RIGHT_ADDRESS)


class TestThePatientsOwnNumberMeetsTheSameRule:
    """
    FOUND REVIEWING THIS BRANCH. `set_own_patient_phone` -- the patient changing their OWN sign-in number from the portal
    -- wrote the number with a bare UPDATE and no uniqueness read, which was correct while nothing stopped two logins
    sharing a number. Migration 0061 adds `patient_logins_org_phone_unique_idx`, so that UPDATE could now raise a bare
    constraint violation out of the data layer: the patient would get a 500 where they should get a refusal they can act
    on. The number is theirs to set, so the refusal has to be the same one the staff paths give.
    """

    def test_a_patient_cannot_take_a_number_another_login_already_holds(self, conn, dao, world, people, admin):
        holder = _enrolled(dao, admin, email="holder.of.number@mail.test", name="Number Holder")
        dao.correct_patient_login_contact(admin, holder, phone=NUMBER, phone_confirmed=True)

        _enrolled(dao, admin, email="wants.the.number@mail.test", name="Wants The Number")
        patient = dao.patient_login_resolving("wants.the.number@mail.test", GOOD2, world["a"])

        with pytest.raises(PatientLoginPhoneInUseError):
            dao.set_own_patient_phone(patient, NUMBER, authorised_by="email")

    def test_a_patient_may_still_set_a_number_nobody_holds(self, conn, dao, world, people, admin):
        login_id = _enrolled(dao, admin, email="free.number@mail.test", name="Free Number")
        patient = dao.patient_login_resolving("free.number@mail.test", GOOD2, world["a"])
        dao.set_own_patient_phone(patient, "+919000000123", authorised_by="email")
        assert _contact(conn, login_id)[1] == "+919000000123"

    def test_a_patient_may_re_confirm_the_number_they_already_hold(self, conn, dao, world, people, admin):
        """Their own row must not count as somebody else's."""
        login_id = _enrolled(dao, admin, email="same.number@mail.test", name="Same Number")
        patient = dao.patient_login_resolving("same.number@mail.test", GOOD2, world["a"])
        dao.set_own_patient_phone(patient, NUMBER, authorised_by="email")
        dao.set_own_patient_phone(patient, NUMBER, authorised_by="email")
        assert _contact(conn, login_id)[1] == NUMBER


class TestTheAuditRow:
    def test_it_names_the_credential_and_says_which_contact_changed_without_the_values(
        self, conn, dao, world, people, admin
    ):
        login_id = _enrolled(dao, admin)
        dao.correct_patient_login_contact(admin, login_id, email=RIGHT_ADDRESS)
        with conn.cursor() as cur:
            cur.execute(
                # log_id is the table's BIGSERIAL primary key; there is no created_at column.
                "SELECT resource_id, details::text FROM audit_log WHERE action = %s ORDER BY log_id DESC LIMIT 1",
                ("patient_login_contact_corrected",),
            )
            row = cur.fetchone()
        assert row is not None, "the correction left no audit row"
        resource_id, details = row
        assert str(login_id) in str(resource_id)
        assert RIGHT_ADDRESS not in details and WRONG_ADDRESS not in details, details
