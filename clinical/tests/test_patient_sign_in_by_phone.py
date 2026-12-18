# ruff: noqa: F811  (pytest fixtures are imported from the module that defines them: the repo-wide idiom)
"""
`POST /portal/login` with a mobile number: the patient enrolled under migration 0061 signs in with the number they were
enrolled with. Over the REAL app and a REAL scratch PostgreSQL.

WITHOUT THIS THE REST OF 0061 IS A TRAP. Enrolment can now issue a credential to a patient who has no e-mail address; if
sign-in still matched only the address, that credential could never be used by the person it was issued to.

WHAT MUST NOT CHANGE, and what these tests pin: every refusal before the password is proven is the same generic
`AuthenticationError` -- a number no login holds, a wrong password and an address no login holds are indistinguishable --
and the e-mail path behaves exactly as it did.
"""

from __future__ import annotations

import datetime as dt

import pytest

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
NUMBER = "+919876543210"


def _enrolled_by_phone(dao, admin, number=NUMBER, name="Phone Patient"):
    """A patient with a confirmed number and no address, and a password they can actually use."""
    patient = dao.create_patient(admin, name, dt.date(1991, 2, 2), "F")
    login_id = dao.enrol_patient_login(admin, patient, None, GOOD, phone=number, phone_confirmed=True)
    dao.reset_patient_password(admin, login_id, GOOD2)
    return login_id


@pytest.fixture()
def admin(dao, world):
    return dao.login(ADMIN_EMAIL, world["a"], ADMIN_PASSWORD)


class TestSignInWithAMobileNumber:
    def test_a_patient_enrolled_with_a_phone_signs_in_with_it(self, conn, dao, legacy_http, world, people, admin):
        _enrolled_by_phone(dao, admin)
        r = legacy_http.post("/portal/login", json={"phone": NUMBER, "org_id": str(world["a"]), "password": GOOD2})
        assert r.status_code == 204, r.text

    def test_the_number_is_accepted_as_the_patient_types_it(self, conn, dao, legacy_http, world, people, admin):
        """Off their own phone an Indian patient types `+91 98765 43210`. The stored value is E.164."""
        _enrolled_by_phone(dao, admin)
        r = legacy_http.post(
            "/portal/login", json={"phone": "+91 98765 43210", "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 204, r.text

    def test_an_email_only_patient_still_signs_in_with_their_email(self, conn, dao, legacy_http, world, people, admin):
        patient = dao.create_patient(admin, "Email Patient", dt.date(1991, 2, 2), "F")
        login_id = dao.enrol_patient_login(admin, patient, "still.email@mail.test", GOOD)
        dao.reset_patient_password(admin, login_id, GOOD2)
        r = legacy_http.post(
            "/portal/login", json={"email": "still.email@mail.test", "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 204, r.text

    def test_a_number_no_login_holds_is_refused(self, conn, dao, legacy_http, world, people, admin):
        _enrolled_by_phone(dao, admin)
        r = legacy_http.post(
            "/portal/login", json={"phone": "+919000000001", "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 401, r.text

    def test_a_wrong_password_on_a_phone_login_is_refused_the_same_way(
        self, conn, dao, legacy_http, world, people, admin
    ):
        """The two refusals must be indistinguishable: same status and same body."""
        _enrolled_by_phone(dao, admin)
        wrong_password = legacy_http.post(
            "/portal/login", json={"phone": NUMBER, "org_id": str(world["a"]), "password": "not-the-password-1"}
        )
        unknown_number = legacy_http.post(
            "/portal/login", json={"phone": "+919000000002", "org_id": str(world["a"]), "password": GOOD2}
        )
        assert wrong_password.status_code == unknown_number.status_code == 401
        assert wrong_password.json() == unknown_number.json()

    def test_sending_both_a_number_and_an_address_is_refused(self, conn, dao, legacy_http, world, people, admin):
        _enrolled_by_phone(dao, admin)
        r = legacy_http.post(
            "/portal/login",
            json={"phone": NUMBER, "email": "x@mail.test", "org_id": str(world["a"]), "password": GOOD2},
        )
        assert r.status_code in (400, 422), r.text

    def test_sending_neither_is_refused(self, conn, dao, legacy_http, world, people):
        r = legacy_http.post("/portal/login", json={"password": GOOD2})
        assert r.status_code in (400, 422), r.text

    def test_a_local_format_number_is_refused_and_tells_the_patient_nothing_about_any_login(
        self, conn, dao, legacy_http, world, people, admin
    ):
        _enrolled_by_phone(dao, admin)
        r = legacy_http.post(
            "/portal/login", json={"phone": "09876543210", "org_id": str(world["a"]), "password": GOOD2}
        )
        assert r.status_code == 401, r.text


class TestTheDocumentedSecondFactor:
    def test_the_request_model_no_longer_denies_a_second_factor(self):
        """
        A DOCUMENTATION DEFECT THIS BRANCH FIXES. `PatientLoginRequest`'s docstring said "No second factor, and its
        absence is declared rather than forgotten ... this wave does not make it", while the handler twenty lines below
        it calls `_challenge_if_code_needed` and can answer 202 `code_required`. A reader trusting the model learns the
        opposite of what the route does.
        """
        from clinical.auth_endpoints import PatientLoginRequest

        doc = PatientLoginRequest.__doc__ or ""
        # The model must now DOCUMENT the second factor.
        assert "code_required" in doc, doc
        # The old wording may be QUOTED while explaining the correction -- that is what a reader needs -- but it must
        # never be made as a claim, so if it appears at all it appears after the words introducing the quotation.
        denial = doc.find("No second factor")
        assert denial == -1 or "It read" in doc[:denial], doc
