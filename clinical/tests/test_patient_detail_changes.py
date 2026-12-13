"""
Staff correct a patient's details: `PATCH /clinic/patients/{patient_id}` with any of name, dob, sex and a reason. Orderer only; the earlier
details, the reason, who and when are kept in `patient_detail_changes` (migration 0048); the audit row names the patient and the fields, never
the values (AUTH-07). Over the REAL app and a REAL scratch PostgreSQL.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from clinical.tests import onb_http_support as _support

app_env = _support.app_env
env = _support.env
make_client = _support.make_client
Hospital = _support.Hospital
logged_in = _support.logged_in

NOT_ORDERER = ("Administrator", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")


def _name() -> str:
    return f"Detail Patient {uuid.uuid4().hex[:10]}"


def _patient(hospital, orderer_session, name=None, dob="1984-03-02", sex="F") -> str:
    return str(hospital.env.dao.create_patient(orderer_session, name or _name(), dob, sex))


def _changes(env, pid):
    return env.rows(
        "SELECT previous_name, previous_dob, previous_sex, new_name, new_dob, new_sex, reason, changed_by FROM patient_detail_changes "
        "WHERE patient_id = %s ORDER BY changed_at",
        (uuid.UUID(pid),),
    )


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def orderer(env, hospital, make_client):
    _u, email, secret, session = hospital.staff("Orderer")
    return session, logged_in(env, make_client, email, secret)


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestCorrectingPatientDetails:
    def test_correct_the_name_and_keep_the_old_one(self, env, hospital, orderer):
        session, client = orderer
        old = _name()
        pid = _patient(hospital, session, name=old)
        new = _name()
        r = client.patch(f"/clinic/patients/{pid}", json={"name": new, "reason": "Spelling on the referral form"})
        assert r.status_code == 200, r.text
        assert r.json() == {"patient_id": pid, "name": new, "dob": "1984-03-02", "sex": "F"}
        assert client.get(f"/clinic/patients/{pid}").json()["name"] == new
        rows = _changes(env, pid)
        assert rows == [(old, dt.date(1984, 3, 2), "F", new, dt.date(1984, 3, 2), "F", "Spelling on the referral form", session.user_id)]

    def test_correct_dob_and_sex_together(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        r = client.patch(f"/clinic/patients/{pid}", json={"dob": "1985-03-02", "sex": "M", "reason": "Wrong year entered"})
        assert r.status_code == 200, r.text
        body = client.get(f"/clinic/patients/{pid}").json()
        assert body["dob"].startswith("1985-03-02") and body["sex"] == "M"
        assert len(_changes(env, pid)) == 1

    def test_each_correction_is_its_own_record(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.patch(f"/clinic/patients/{pid}", json={"sex": "M", "reason": "first"}).status_code == 200
        assert client.patch(f"/clinic/patients/{pid}", json={"sex": "U", "reason": "second"}).status_code == 200
        assert [(r[2], r[5]) for r in _changes(env, pid)] == [("F", "M"), ("M", "U")]

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": "nothing to change"},
            {"name": "x"},
            {"name": "x", "reason": "   "},
            {"name": "", "reason": "r"},
            {"name": "a" * 301, "reason": "r"},
            {"dob": "02/03/1984", "reason": "r"},
            {"dob": "2999-01-01", "reason": "r"},
            {"sex": "X", "reason": "r"},
            {"name": "x", "reason": "r" * 1001},
        ],
    )
    def test_bad_requests_are_a_400_and_change_nothing(self, env, hospital, orderer, body):
        session, client = orderer
        pid = _patient(hospital, session)
        if "reason" not in body:
            assert client.patch(f"/clinic/patients/{pid}", json=body).status_code == 422
        else:
            assert client.patch(f"/clinic/patients/{pid}", json=body).status_code == 400
        assert _changes(env, pid) == []

    def test_the_same_details_again_is_a_400(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.patch(f"/clinic/patients/{pid}", json={"sex": "F", "reason": "no change"}).status_code == 400
        assert _changes(env, pid) == []

    def test_matching_another_patient_is_a_409_and_changes_nothing(self, env, hospital, orderer):
        session, client = orderer
        taken = _name()
        other = _patient(hospital, session, name=taken)
        pid = _patient(hospital, session)
        r = client.patch(f"/clinic/patients/{pid}", json={"name": taken, "reason": "merge attempt"})
        assert r.status_code == 409, r.text
        assert [c["patient_id"] for c in r.json()["detail"]["candidates"]] == [other]
        assert client.get(f"/clinic/patients/{pid}").json()["name"] != taken
        assert _changes(env, pid) == []

    def test_another_organisations_patient_is_a_404(self, env, orderer):
        _session, client = orderer
        other = Hospital(env, f"Other {uuid.uuid4().hex[:6]}")
        _u, _e, _s, other_session = other.staff("Orderer")
        foreign = _patient(other, other_session)
        assert client.patch(f"/clinic/patients/{foreign}", json={"sex": "M", "reason": "r"}).status_code == 404
        assert client.patch(f"/clinic/patients/{uuid.uuid4()}", json={"sex": "M", "reason": "r"}).status_code == 404
        assert _changes(env, foreign) == []

    def test_the_audit_names_the_fields_not_the_values(self, env, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        new = _name()
        since = env.last_log()
        assert client.patch(f"/clinic/patients/{pid}", json={"name": new, "dob": "1980-01-01", "reason": "Secret reason 4417"}).status_code == 200
        rows = env.audit(hospital.org, "patient_details_updated", since)
        assert len(rows) == 1 and rows[0][1] == session.user_id and rows[0][3] == "success", rows
        assert str(rows[0][4]) == pid
        assert rows[0][5] == {"fields": ["dob", "name"], "reason_recorded": True}
        text = env.whole_audit_text()
        assert new not in text and "1980-01-01" not in text and "Secret reason 4417" not in text

    def test_it_needs_a_session(self, make_client):
        assert make_client().patch(f"/clinic/patients/{uuid.uuid4()}", json={"sex": "M", "reason": "r"}).status_code == 401

    @pytest.mark.parametrize("role", NOT_ORDERER)
    def test_only_an_orderer_may_correct(self, env, hospital, orderer, make_client, role):
        session, _client = orderer
        pid = _patient(hospital, session)
        _u, email, secret, _s = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        assert client.patch(f"/clinic/patients/{pid}", json={"sex": "M", "reason": "r"}).status_code == 403
        assert _changes(env, pid) == []

    def test_an_extra_field_is_refused(self, hospital, orderer):
        session, client = orderer
        pid = _patient(hospital, session)
        assert client.patch(f"/clinic/patients/{pid}", json={"sex": "M", "reason": "r", "disabled": True}).status_code == 422
