"""
`POST /admin/patients/lookup {"mrn": ...}`: an Administrator setting up a patient's portal login finds the patient by the EXACT hospital record
number (MRN) and gets back only the patient's id and their portal login, if any. Administrators read no patient record, so nothing else comes
back: no name, no date of birth, nothing clinical. Administrator only, own organisation only, exact match only, audited without the number.
Over the REAL app and a REAL scratch PostgreSQL.
"""

from __future__ import annotations

import json
import uuid

import pytest

from clinical.tests import onb_http_support as _support

app_env = _support.app_env
env = _support.env
make_client = _support.make_client
Hospital = _support.Hospital
logged_in = _support.logged_in

NOT_ADMINISTRATOR = ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor")
PORTAL_PASSWORD = "Portal-pass-2026-long-enough"


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def admin(env, hospital, make_client):
    return logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)


def _patient_with_mrn(env, hospital, mrn: str) -> str:
    _u, _email, _secret, orderer = hospital.staff("Orderer")
    pid = env.dao.create_patient(orderer, f"Lookup Patient {uuid.uuid4().hex[:10]}", "1984-03-02", "F")
    env.dao.set_patient_mrn(orderer, pid, mrn)
    return str(pid)


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestAdministratorPatientLookup:
    def test_finds_the_patient_id_and_nothing_else(self, env, hospital, admin):
        pid = _patient_with_mrn(env, hospital, "H-2026/00417")
        r = admin.post("/admin/patients/lookup", json={"mrn": " H-2026/00417 "})
        assert r.status_code == 200, r.text
        assert r.json() == {"patient_id": pid, "patient_login_id": None, "portal_login_disabled": None}

    def test_then_the_login_it_already_has(self, env, hospital, admin):
        pid = _patient_with_mrn(env, hospital, "H-2026/00418")
        made = admin.post(f"/admin/patients/{pid}/logins", json={"email": f"p-{uuid.uuid4().hex[:8]}@example.org", "password": PORTAL_PASSWORD})
        assert made.status_code == 201, made.text
        body = admin.post("/admin/patients/lookup", json={"mrn": "H-2026/00418"}).json()
        assert body == {"patient_id": pid, "patient_login_id": made.json()["patient_login_id"], "portal_login_disabled": False}

    def test_the_match_is_exact_and_stays_in_the_organisation(self, env, hospital, admin):
        _patient_with_mrn(env, hospital, "H-2026/00419")
        for wrong in ("H-2026/0041", "h-2026/00419", "H-2026/00419X"):
            assert admin.post("/admin/patients/lookup", json={"mrn": wrong}).status_code == 404
        other = Hospital(env)
        _patient_with_mrn(env, other, "OTHER-77")
        assert admin.post("/admin/patients/lookup", json={"mrn": "OTHER-77"}).status_code == 404
        assert admin.post("/admin/patients/lookup", json={"mrn": "not valid!"}).status_code == 400

    def test_only_an_administrator(self, env, hospital, make_client):
        _patient_with_mrn(env, hospital, "H-2026/00420")
        for role in NOT_ADMINISTRATOR:
            _u, email, secret, _s = hospital.staff(role)
            client = logged_in(env, make_client, email, secret)
            assert client.post("/admin/patients/lookup", json={"mrn": "H-2026/00420"}).status_code == 403, role

    def test_audited_without_the_number(self, env, hospital, admin):
        pid = _patient_with_mrn(env, hospital, "H-2026/00421")
        assert admin.post("/admin/patients/lookup", json={"mrn": "H-2026/00421"}).status_code == 200
        rows = env.rows(
            "SELECT resource_type, resource_id, outcome, details FROM audit_log WHERE org_id = %s AND action = 'patient_found_by_mrn'", (hospital.org,)
        )
        assert [(t, r, o) for t, r, o, _d in rows] == [("patient", pid, "success")]
        assert "00421" not in json.dumps([d for *_x, d in rows])
