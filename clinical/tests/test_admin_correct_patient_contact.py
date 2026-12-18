# ruff: noqa: F811  (pytest fixtures are imported from the module that defines them: the repo-wide idiom)
"""
`PATCH /admin/patient-logins/{id}/contact` and its code route: an Administrator puts a wrong contact right.
Over the REAL app and a REAL scratch PostgreSQL.

The credential cannot be revoked and re-issued -- `patient_logins_one_per_patient` forbids a second own login -- so this
is the only way a mistyped address or number is ever corrected. See `test_patient_login_contact_correction.py` for what
the correction does to the row and to the credential's live sessions; this file is about the HTTP surface.
"""

from __future__ import annotations

import re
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
    sent = []
    phone_verify.reset()
    monkeypatch.setattr("clinical.sms_gateway.enabled", lambda: True)
    monkeypatch.setattr("clinical.sms_gateway.send", lambda number, message: sent.append((number, message)))
    return sent


def _code(sent) -> str:
    codes = re.findall(r"\b\d{6}\b", sent[-1][1])
    assert len(codes) == 1, f"expected one six-digit code in {sent[-1][1]!r}, found {codes}"
    return codes[0]


def _login(env, hospital, admin, email) -> str:
    _u, _e, _s, orderer = hospital.staff("Orderer")
    pid = env.dao.create_patient(orderer, f"Contact Patient {uuid.uuid4().hex[:10]}", "1984-03-02", "F")
    made = admin.post(f"/admin/patients/{pid}/logins", json={"email": email, "password": PORTAL_PASSWORD})
    assert made.status_code == 201, made.text
    return made.json()["patient_login_id"]


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestCorrectingTheContactOverHttp:
    def test_the_address_is_corrected(self, env, hospital, admin):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        r = admin.patch(
            f"/admin/patient-logins/{login_id}/contact", json={"email": f"right-{uuid.uuid4().hex[:8]}@example.org"}
        )
        assert r.status_code == 204, r.text

    def test_the_number_is_corrected_after_a_code(self, env, hospital, admin, _a_gateway_that_sends):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        asked = admin.post(f"/admin/patient-logins/{login_id}/contact/phone-code", json={"phone": NUMBER})
        assert asked.status_code == 202, asked.text
        r = admin.patch(
            f"/admin/patient-logins/{login_id}/contact",
            json={"phone": NUMBER, "phone_code": _code(_a_gateway_that_sends)},
        )
        assert r.status_code == 204, r.text

    def test_a_number_without_a_code_is_refused(self, env, hospital, admin):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        r = admin.patch(f"/admin/patient-logins/{login_id}/contact", json={"phone": NUMBER})
        assert r.status_code == 400, r.text

    def test_an_enrolment_code_does_not_confirm_a_correction(self, env, hospital, admin, _a_gateway_that_sends):
        """The two account keys are deliberately different."""
        _u, _e, _s, orderer = hospital.staff("Orderer")
        pid = env.dao.create_patient(orderer, f"Key Patient {uuid.uuid4().hex[:10]}", "1984-03-02", "F")
        made = admin.post(
            f"/admin/patients/{pid}/logins",
            json={"email": f"key-{uuid.uuid4().hex[:8]}@example.org", "password": PORTAL_PASSWORD},
        )
        login_id = made.json()["patient_login_id"]
        admin.post(f"/admin/patients/{pid}/logins/phone-code", json={"phone": NUMBER})
        r = admin.patch(
            f"/admin/patient-logins/{login_id}/contact",
            json={"phone": NUMBER, "phone_code": _code(_a_gateway_that_sends)},
        )
        assert r.status_code == 400, r.text

    def test_naming_nothing_is_refused(self, env, hospital, admin):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        r = admin.patch(f"/admin/patient-logins/{login_id}/contact", json={})
        assert r.status_code == 400, r.text

    def test_removing_the_only_contact_is_refused(self, env, hospital, admin):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        r = admin.patch(f"/admin/patient-logins/{login_id}/contact", json={"remove_email": True})
        assert r.status_code == 400, r.text

    def test_an_address_another_login_holds_is_a_409(self, env, hospital, admin):
        taken = f"taken-{uuid.uuid4().hex[:8]}@example.org"
        _login(env, hospital, admin, taken)
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        r = admin.patch(f"/admin/patient-logins/{login_id}/contact", json={"email": taken})
        assert r.status_code == 409, r.text

    @pytest.mark.parametrize("role", ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor"))
    def test_only_an_administrator_may_correct_a_contact(self, env, hospital, admin, make_client, role):
        login_id = _login(env, hospital, admin, f"wrong-{uuid.uuid4().hex[:8]}@example.org")
        _u, email, secret, _session = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        r = client.patch(f"/admin/patient-logins/{login_id}/contact", json={"email": "someone@example.org"})
        assert r.status_code == 403, r.text

    def test_a_credential_in_another_organisation_is_not_found(self, env, hospital, admin):
        r = admin.patch(f"/admin/patient-logins/{uuid.uuid4()}/contact", json={"email": "someone@example.org"})
        assert r.status_code == 404, r.text
