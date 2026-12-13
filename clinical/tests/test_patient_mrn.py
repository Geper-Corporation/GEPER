"""
The hospital's own record number for a patient (MRN): `PUT /clinic/patients/{patient_id}/mrn` records or changes it, `GET /clinic/patients?mrn=`
finds the patient by it, and both patient reads carry it. One MRN per patient and one patient per MRN in an organisation; Orderer only; audited
without the number itself. Over the REAL app and a REAL scratch PostgreSQL.
"""

from __future__ import annotations

import uuid

import pytest

from clinical.tests import onb_http_support as _support

app_env = _support.app_env
env = _support.env
make_client = _support.make_client
Hospital = _support.Hospital
logged_in = _support.logged_in

NOT_ORDERER = ("Administrator", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")


def _patient(hospital, orderer_session) -> str:
    pid = hospital.env.dao.create_patient(orderer_session, f"MRN Patient {uuid.uuid4().hex[:10]}", "1984-03-02", "F")
    return str(pid)


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def orderer(env, hospital, make_client):
    _u, email, secret, session = hospital.staff("Orderer")
    return session, logged_in(env, make_client, email, secret)


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestThePatientMrn:
    def test_set_then_find_and_read_it(self, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        r = client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": " H-2026/00417 "})
        assert r.status_code == 200, r.text
        assert r.json() == {"patient_id": pid, "mrn": "H-2026/00417"}
        assert client.get(f"/clinic/patients/{pid}").json()["mrn"] == "H-2026/00417"
        page = client.get("/clinic/patients", params={"mrn": "H-2026/00417"}).json()
        assert [p["patient_id"] for p in page["items"]] == [pid] and page["total"] == 1
        assert page["items"][0]["mrn"] == "H-2026/00417"

    def test_a_patient_without_an_mrn_reads_none_and_no_match_is_an_empty_page(self, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.get(f"/clinic/patients/{pid}").json()["mrn"] is None
        assert client.get("/clinic/patients", params={"mrn": "NOPE-1"}).json()["total"] == 0

    def test_the_match_is_exact(self, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "AB100"}).status_code == 200
        assert client.get("/clinic/patients", params={"mrn": "AB10"}).json()["total"] == 0
        assert client.get("/clinic/patients", params={"mrn": "ab100"}).json()["total"] == 0

    def test_changing_it_replaces_the_old_one(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "OLD-1"}).status_code == 200
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "NEW-1"}).status_code == 200
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "NEW-1"}).status_code == 200  # the same again changes nothing
        assert client.get("/clinic/patients", params={"mrn": "OLD-1"}).json()["total"] == 0
        assert client.get(f"/clinic/patients/{pid}").json()["mrn"] == "NEW-1"
        n = env.scalar("SELECT count(*) FROM external_identifiers WHERE patient_id = %s AND id_type = 'MRN'", (uuid.UUID(pid),))
        assert n == 1

    def test_an_mrn_another_patient_holds_is_a_409(self, hospital, orderer):
        session, client = orderer
        first, second = _patient(hospital, session), _patient(hospital, session)
        assert client.put(f"/clinic/patients/{first}/mrn", json={"mrn": "DUP-9"}).status_code == 200
        r = client.put(f"/clinic/patients/{second}/mrn", json={"mrn": "DUP-9"})
        assert r.status_code == 409, r.text
        assert client.get(f"/clinic/patients/{second}").json()["mrn"] is None

    def test_another_organisation_may_use_the_same_number(self, env, make_client, orderer, hospital):
        session, client = orderer
        assert client.put(f"/clinic/patients/{_patient(hospital, session)}/mrn", json={"mrn": "SHARED-1"}).status_code == 200
        other = Hospital(env, f"Other {uuid.uuid4().hex[:6]}")
        _u, email, secret, other_session = other.staff("Orderer")
        other_client = logged_in(env, make_client, email, secret)
        pid = _patient(other, other_session)
        assert other_client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "SHARED-1"}).status_code == 200
        assert other_client.get("/clinic/patients", params={"mrn": "SHARED-1"}).json()["total"] == 1

    def test_another_organisations_patient_is_a_404(self, env, make_client, orderer):
        _session, client = orderer
        other = Hospital(env, f"Other {uuid.uuid4().hex[:6]}")
        _u, _e, _s, other_session = other.staff("Orderer")
        foreign = _patient(other, other_session)
        assert client.put(f"/clinic/patients/{foreign}/mrn", json={"mrn": "X-1"}).status_code == 404
        assert client.put(f"/clinic/patients/{uuid.uuid4()}/mrn", json={"mrn": "X-1"}).status_code == 404

    @pytest.mark.parametrize("bad", ["", "   ", "-starts-with-dash", "has space", "a" * 65, "semi;colon", "é1"])
    def test_a_malformed_mrn_is_a_400(self, hospital, orderer, bad):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": bad}).status_code == 400
        if bad.strip():
            assert client.get("/clinic/patients", params={"mrn": bad}).status_code == 400

    def test_the_audit_names_the_patient_not_the_number(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        since = env.last_log()
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "AUDIT-77"}).status_code == 200
        rows = env.audit(hospital.org, "patient_mrn_set", since)
        assert len(rows) == 1 and rows[0][1] == session.user_id and rows[0][3] == "success", rows
        assert str(rows[0][4]) == pid
        assert "AUDIT-77" not in env.whole_audit_text()

    def test_it_needs_a_session(self, make_client):
        assert make_client().put(f"/clinic/patients/{uuid.uuid4()}/mrn", json={"mrn": "X-1"}).status_code == 401

    @pytest.mark.parametrize("role", NOT_ORDERER)
    def test_only_an_orderer_may_set_it(self, env, hospital, orderer, make_client, role):
        session, _client = orderer
        pid = _patient(hospital, session)
        _u, email, secret, _s = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "ROLE-1"}).status_code == 403
        assert env.scalar("SELECT count(*) FROM external_identifiers WHERE patient_id = %s", (uuid.UUID(pid),)) == 0

    def test_an_extra_field_is_refused(self, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.put(f"/clinic/patients/{pid}/mrn", json={"mrn": "X-2", "patient_id": pid}).status_code == 422
