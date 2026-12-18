"""
Patient sign-in with e-mail and password only, and the three read-only portal routes (account, test details, consents).

Every HTTP case runs on the PRODUCTION default: `clinical_auth` verifies and mints, `clinical_web` reads under a database-bound tenant.
"""

# ruff: noqa: F811  (fixtures are imported by name and requested as parameters, the repo idiom)

import datetime as dt

import pytest

from clinical.tests import test_w136_trends_retraction as w136
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import (  # noqa: F401  (fixtures)
    bound_http,
    owner_conn,
)
from clinical.tests.test_w136_trends_retraction import PASSWORD, PATIENT_COOKIE, _pipeline, vcf  # noqa: F401

OTHER = "another sufficiently long password"
SHARED = "shared@portal.example"


@pytest.fixture()
def orgs(bound_http, owner_conn):
    """Two organisations. `SHARED` has an account in both with the SAME password; each also has one account of its own."""
    from clinical.data_access import BcryptHasher, DataAccess

    dao = DataAccess(owner_conn, password_hasher=BcryptHasher(rounds=4))
    out = {}
    for tag in ("a", "b"):
        org_id = dao.create_organisation(f"Hospital {tag}")
        staff = w136._staff(dao, owner_conn, org_id, f"admin@{tag}.example")
        test_id = w136._catalogue_test(owner_conn, org_id)
        shared = dao.create_patient(staff, f"Shared {tag}", dt.date(1990, 1, 1), "F")
        own = dao.create_patient(staff, f"Own {tag}", dt.date(1985, 5, 5), "M")
        dao.enrol_patient_login(staff, shared, SHARED, PASSWORD)
        dao.enrol_patient_login(staff, own, f"Own.{tag.upper()}@Portal.Example", PASSWORD)
        out[tag] = {
            "org_id": org_id,
            "staff": staff,
            "test_id": test_id,
            "first_patient": shared,
            "own": own,
            "dao": dao,
        }
    owner_conn.commit()
    return out


def _login(client, email, password=PASSWORD, org_id=None):
    client.cookies.clear()
    body = {"email": email, "password": password}
    if org_id is not None:
        body["org_id"] = str(org_id)
    return client.post("/portal/login", json=body)


def _failed_attempts(conn, email):
    with conn.cursor() as cur:
        cur.execute("SELECT org_id, failed_login_attempts FROM patient_logins WHERE lower(email) = lower(%s)", (email,))
        rows = dict(cur.fetchall())
    conn.rollback()
    return rows


@pytest.mark.bound_tenancy
class TestEmailAndPasswordOnly:
    def test_the_organisation_is_resolved_and_the_session_is_that_patients(self, bound_http, orgs):
        response = _login(bound_http, "own.a@portal.example")
        assert response.status_code == 204, response.text
        cookie = response.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("httponly", "secure", "samesite=strict", "path=/portal"))
        assert bound_http.get("/portal/me").json()["name"] == "Own a"
        assert bound_http.get("/portal/me/account").json()["organisation_name"] == "Hospital a"

    def test_case_and_surrounding_space_do_not_matter(self, bound_http, orgs):
        assert _login(bound_http, "  OWN.B@portal.EXAMPLE ").status_code == 204
        assert bound_http.get("/portal/me").json()["name"] == "Own b"

    def test_an_address_in_two_hospitals_is_never_chosen_for_the_person(self, bound_http, orgs):
        response = _login(bound_http, SHARED)
        assert response.status_code == 409, response.text
        assert "set-cookie" not in response.headers
        body = response.json()
        assert body["detail"] == "organisation_choice_required"
        assert sorted(o["name"] for o in body["organisations"]) == ["Hospital a", "Hospital b"]
        assert response.headers["cache-control"] == "no-store"
        for tag in ("a", "b"):
            assert _login(bound_http, SHARED.upper(), org_id=orgs[tag]["org_id"]).status_code == 204
            assert bound_http.get("/portal/me").json()["name"] == f"Shared {tag}"

    def test_the_choice_is_only_offered_after_the_password_is_proven(self, bound_http, orgs):
        wrong = _login(bound_http, SHARED, OTHER)
        unknown = _login(bound_http, "nobody@portal.example", OTHER)
        assert (wrong.status_code, wrong.content) == (unknown.status_code, unknown.content)
        assert wrong.status_code == 401 and "Hospital" not in wrong.text

    def test_naming_another_hospital_does_not_open_it(self, bound_http, orgs):
        assert _login(bound_http, "own.a@portal.example", org_id=orgs["b"]["org_id"]).status_code == 401

    def test_a_different_password_per_hospital_signs_into_the_one_it_opens(self, bound_http, orgs, owner_conn):
        dao = orgs["b"]["dao"]
        with owner_conn.cursor() as cur:
            cur.execute(
                "UPDATE patient_logins SET password_hash = %s WHERE org_id = %s AND email = %s",
                (dao._hasher.hash(OTHER), orgs["b"]["org_id"], SHARED),
            )
        owner_conn.commit()
        assert _login(bound_http, SHARED, OTHER).status_code == 204
        assert bound_http.get("/portal/me").json()["name"] == "Shared b"
        assert set(_failed_attempts(owner_conn, SHARED).values()) == {0}, "a successful sign-in counts against nobody"

    def test_wrong_passwords_lock_the_account_with_the_same_answer(self, bound_http, orgs, owner_conn):
        from clinical.data_access import MAX_FAILED_LOGIN_ATTEMPTS

        first = _login(bound_http, "own.a@portal.example", OTHER)
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS - 1):
            _login(bound_http, "own.a@portal.example", OTHER)
        locked = _login(bound_http, "own.a@portal.example", PASSWORD)
        assert (locked.status_code, locked.content) == (401, first.content)
        assert _failed_attempts(owner_conn, "own.a@portal.example")[orgs["a"]["org_id"]] == MAX_FAILED_LOGIN_ATTEMPTS

    @pytest.mark.parametrize("column", ["login", "organisation"])
    def test_disabled_login_or_hospital_is_the_generic_refusal(self, bound_http, orgs, owner_conn, column):
        with owner_conn.cursor() as cur:
            if column == "login":
                cur.execute("UPDATE patient_logins SET disabled = TRUE WHERE org_id = %s", (orgs["a"]["org_id"],))
            else:
                cur.execute("UPDATE organisations SET disabled = TRUE WHERE org_id = %s", (orgs["a"]["org_id"],))
        owner_conn.commit()
        response = _login(bound_http, "own.a@portal.example")
        assert response.status_code == 401 and response.json() == {"detail": "Authentication failed."}

    def test_attempts_are_rate_limited(self, bound_http, orgs):
        codes = [_login(bound_http, f"x{i}@portal.example").status_code for i in range(12)]
        assert codes[0] == 401 and codes[-1] == 429

    def test_a_malformed_request_does_not_echo_the_password(self, bound_http, orgs):
        response = bound_http.post("/portal/login", json={"password": "do-not-echo-this-password"})
        # 0061 changed this status from 422 to 400, and the change is deliberate. `email` became optional on the wire so
        # that every client written against the e-mail-only shape keeps working when `phone` joined it, so a body naming
        # NEITHER is no longer a pydantic shape error but the handler's own refusal. WHAT THIS TEST IS FOR -- that a
        # malformed request never echoes the password and is never cached -- is asserted below and unchanged.
        assert response.status_code == 400
        assert "do-not-echo-this-password" not in response.text
        assert response.headers["cache-control"] == "no-store"

    def test_a_cross_origin_sign_in_is_refused(self, bound_http, orgs):
        response = bound_http.post(
            "/portal/login", json={"email": SHARED, "password": PASSWORD}, headers={"Origin": "https://evil.example"}
        )
        assert response.status_code == 403 and "set-cookie" not in response.headers

    def test_enrolment_refuses_the_same_address_in_another_case(self, bound_http, orgs):
        from clinical.data_access import PatientLoginEmailInUseError

        org = orgs["a"]
        patient = org["dao"].create_patient(org["staff"], "Second", dt.date(2000, 1, 1), "O")
        with pytest.raises(PatientLoginEmailInUseError):
            org["dao"].enrol_patient_login(org["staff"], patient, SHARED.upper(), PASSWORD)


@pytest.mark.bound_tenancy
class TestTheNewReadsAreSessionBound:
    PATHS = ("/portal/me/account", "/portal/me/test-details", "/portal/me/consents")

    def test_anonymous_is_refused_and_not_stored(self, bound_http, orgs):
        bound_http.cookies.clear()
        for path in self.PATHS + ("/portal/me", "/portal/me/tests", "/portal/me/reports", "/portal/me/trends"):
            response = bound_http.get(path)
            assert response.status_code == 401, path
            assert response.headers["cache-control"] == "no-store", path

    def test_each_patient_sees_only_their_own(self, bound_http, orgs, owner_conn, vcf):
        a, b = orgs["a"], orgs["b"]
        mine = _pipeline(a["dao"], a, a["first_patient"], vcf, "released")
        theirs = _pipeline(b["dao"], b, b["first_patient"], vcf, "released")
        owner_conn.commit()

        assert _login(bound_http, SHARED, org_id=a["org_id"]).status_code == 204
        details = bound_http.get("/portal/me/test-details")
        assert details.status_code == 200, details.text
        assert details.headers["cache-control"] == "no-store"
        assert [d["order_id"] for d in details.json()] == [str(mine["order_id"])]
        assert set(details.json()[0]) == {
            "order_id",
            "test_name",
            "sample_received_at",
            "quality_checked_at",
            "analysis_completed_at",
        }
        consents = bound_http.get("/portal/me/consents").json()
        assert consents and all(
            set(c) == {"scope", "recorded_at", "withdrawn_at", "status", "notice_version"} for c in consents
        )  # notice_version: migration 0060
        account = bound_http.get("/portal/me/account").json()
        assert account["email"] == SHARED and account["organisation_name"] == "Hospital a"

        # another organisation's report id, with this session, is the anonymous refusal
        foreign = bound_http.get(f"/portal/me/reports/{theirs['report_id']}")
        assert foreign.status_code == 401
        # and a query string cannot name anybody
        again = bound_http.get(f"/portal/me/test-details?patient_id={b['first_patient']}&org_id={b['org_id']}")
        assert again.json() == details.json()

        assert _login(bound_http, "own.a@portal.example").status_code == 204
        assert bound_http.get("/portal/me/test-details").json() == []
        assert bound_http.get("/portal/me/consents").json() == []

    def test_logout_ends_the_session_server_side(self, bound_http, orgs):
        assert _login(bound_http, "own.a@portal.example").status_code == 204
        cookie = bound_http.cookies.get(PATIENT_COOKIE)
        assert bound_http.post("/portal/logout").status_code == 204
        bound_http.cookies.clear()
        replay = bound_http.get("/portal/me/account", headers={"Authorization": f"Bearer {cookie}"})
        assert replay.status_code == 401

    def test_a_staff_session_is_not_a_patient_session(self, bound_http, orgs):
        bound_http.cookies.clear()
        for path in self.PATHS:
            response = bound_http.get(path, cookies={PATIENT_COOKIE: str(orgs["a"]["staff"].session_id)})
            assert response.status_code == 401, path
