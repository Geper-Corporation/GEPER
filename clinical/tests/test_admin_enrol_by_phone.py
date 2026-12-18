# ruff: noqa: F811  (pytest fixtures are imported from the module that defines them: the repo-wide idiom)
"""
`POST /admin/patients/{id}/logins/phone-code` then `POST /admin/patients/{id}/logins` with a mobile number:
an Administrator enrols a patient who has a phone and no e-mail address. Over the REAL app and a REAL scratch PostgreSQL.

THE NUMBER IS CONFIRMED AT THE DESK, while the patient is standing there. The schema refuses to hold an unverified number
(`patient_logins_phone_verified_together`, kept by migration 0061), and the reports behind this credential are genomic: a
number nobody proved may belong to someone else. So enrolment is two calls -- send a code to the number, then enrol quoting
the code -- and the handler passes the number `phone_verify.confirm` RETURNS, never the one the body repeats.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import phone_verify
from clinical.tests import onb_http_support as _support

app_env = _support.app_env
env = _support.env
make_client = _support.make_client
Hospital = _support.Hospital
logged_in = _support.logged_in

PORTAL_PASSWORD = "Portal-pass-2026-long-enough"
NUMBER = "+919876543210"


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def admin(env, hospital, make_client):
    return logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)


@pytest.fixture(autouse=True)
def _a_gateway_that_sends(monkeypatch):
    """The code goes nowhere real. `sent` collects (number, code) so a test can quote the code back."""
    sent = []
    phone_verify.reset()

    def _send(number, message):
        sent.append((number, message))

    monkeypatch.setattr("clinical.sms_gateway.enabled", lambda: True)
    monkeypatch.setattr("clinical.sms_gateway.send", _send)
    return sent


def _patient(env, hospital) -> str:
    _u, _email, _secret, orderer = hospital.staff("Orderer")
    return str(env.dao.create_patient(orderer, f"Phone Patient {uuid.uuid4().hex[:10]}", "1984-03-02", "F"))


def _code(sent) -> str:
    """The code as the gateway saw it."""
    assert sent, "no code was sent"
    import re

    # SIX digits exactly: the message also says how many minutes the code lasts, and a looser scan picks that up.
    codes = re.findall(r"\b\d{6}\b", sent[-1][1])
    assert len(codes) == 1, f"expected one six-digit code in {sent[-1][1]!r}, found {codes}"
    return codes[0]


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestEnrolByPhone:
    def test_a_code_is_sent_and_the_patient_is_enrolled(self, env, hospital, admin, _a_gateway_that_sends):
        pid = _patient(env, hospital)
        asked = admin.post(f"/admin/patients/{pid}/logins/phone-code", json={"phone": NUMBER})
        assert asked.status_code == 202, asked.text
        made = admin.post(
            f"/admin/patients/{pid}/logins",
            json={"phone": NUMBER, "phone_code": _code(_a_gateway_that_sends), "password": PORTAL_PASSWORD},
        )
        assert made.status_code == 201, made.text
        assert made.json()["patient_login_id"]

    def test_enrolling_without_a_code_is_refused(self, env, hospital, admin):
        pid = _patient(env, hospital)
        r = admin.post(f"/admin/patients/{pid}/logins", json={"phone": NUMBER, "password": PORTAL_PASSWORD})
        assert r.status_code == 400, r.text

    def test_a_wrong_code_is_refused_and_is_not_a_401(self, env, hospital, admin, _a_gateway_that_sends):
        """The Administrator IS authenticated; a 401 here would tell their client to sign them in again."""
        pid = _patient(env, hospital)
        admin.post(f"/admin/patients/{pid}/logins/phone-code", json={"phone": NUMBER})
        r = admin.post(
            f"/admin/patients/{pid}/logins",
            json={"phone": NUMBER, "phone_code": "000000", "password": PORTAL_PASSWORD},
        )
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "wrong_code"

    def test_neither_contact_is_refused(self, env, hospital, admin):
        pid = _patient(env, hospital)
        r = admin.post(f"/admin/patients/{pid}/logins", json={"password": PORTAL_PASSWORD})
        assert r.status_code == 400, r.text

    def test_an_email_only_enrolment_is_unchanged(self, env, hospital, admin):
        pid = _patient(env, hospital)
        r = admin.post(
            f"/admin/patients/{pid}/logins",
            json={"email": f"p-{uuid.uuid4().hex[:8]}@example.org", "password": PORTAL_PASSWORD},
        )
        assert r.status_code == 201, r.text

    def test_a_number_another_login_holds_is_a_409(self, env, hospital, admin, _a_gateway_that_sends):
        first, second = _patient(env, hospital), _patient(env, hospital)
        admin.post(f"/admin/patients/{first}/logins/phone-code", json={"phone": NUMBER})
        assert (
            admin.post(
                f"/admin/patients/{first}/logins",
                json={"phone": NUMBER, "phone_code": _code(_a_gateway_that_sends), "password": PORTAL_PASSWORD},
            ).status_code
            == 201
        )
        admin.post(f"/admin/patients/{second}/logins/phone-code", json={"phone": NUMBER})
        clash = admin.post(
            f"/admin/patients/{second}/logins",
            json={"phone": NUMBER, "phone_code": _code(_a_gateway_that_sends), "password": PORTAL_PASSWORD},
        )
        assert clash.status_code == 409, clash.text

    def test_a_local_format_number_is_refused_when_the_code_is_asked_for(self, env, hospital, admin):
        pid = _patient(env, hospital)
        r = admin.post(f"/admin/patients/{pid}/logins/phone-code", json={"phone": "09876543210"})
        assert r.status_code in (400, 409), r.text

    @pytest.mark.parametrize("role", ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor"))
    def test_only_an_administrator_may_send_the_code(self, env, hospital, make_client, role):
        _u, email, secret, _session = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        pid = _patient(env, hospital)
        r = client.post(f"/admin/patients/{pid}/logins/phone-code", json={"phone": NUMBER})
        assert r.status_code == 403, r.text

    def test_the_code_route_does_not_say_whether_the_patient_exists_in_another_organisation(self, env, hospital, admin):
        r = admin.post(f"/admin/patients/{uuid.uuid4()}/logins/phone-code", json={"phone": NUMBER})
        assert r.status_code == 404, r.text
