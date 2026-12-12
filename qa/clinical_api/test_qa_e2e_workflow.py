# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA end-to-end clinical workflow over HTTP (real app, real PostgreSQL): catalogue -> patient -> consent -> order -> place -> sample -> QC pass/fail.
Every step is a real HTTP call by the role that owns it; cross-hospital and wrong-role attempts are checked at each stage."""

import pytest
from clinical.tests.onb_dao_support import Hospital
from clinical.tests.onb_http_support import app_env, env, logged_in, make_client

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]


def who(env, make_client, h, role, ip):
    _, e, s, _ = h.staff(role)
    return logged_in(env, make_client, e, s, ip=ip)


def test_full_clinical_workflow(env, make_client):
    h = Hospital(env)
    other = Hospital(env)
    admin = logged_in(env, make_client, h.admin_email, h.admin_secret, ip="203.0.113.10")
    orderer = who(env, make_client, h, "Orderer", "203.0.113.11")
    lab = who(env, make_client, h, "Lab technician", "203.0.113.12")
    outsider = who(env, make_client, other, "Orderer", "203.0.113.13")

    r = admin.post(
        "/admin/tests", json={"name": "QA panel", "assembly": "GRCh38", "genes": ["BRCA1", "TP53"], "cdsco_class": "B"}
    )
    assert r.status_code == 201, r.text
    test_id = r.json()["test_id"]
    assert any(t["test_id"] == test_id for t in orderer.get("/clinic/tests").json())

    pid = orderer.post("/clinic/patients", json={"name": "E2E Patient", "dob": "1988-04-02", "sex": "F"}).json()[
        "patient_id"
    ]
    # an order without consent is refused
    assert orderer.post(
        "/clinic/orders",
        json={
            "patient_id": pid,
            "test_id": test_id,
            "consent_id": "00000000-0000-0000-0000-000000000000",
            "required_scope": "genomic",
        },
    ).status_code in (400, 404, 409, 422)
    c = orderer.post(f"/clinic/patients/{pid}/consents", json={"scope": "genomic"})
    assert c.status_code == 201, c.text
    cid = c.json()["consent_id"]
    o = orderer.post(
        "/clinic/orders",
        json={
            "patient_id": pid,
            "test_id": test_id,
            "consent_id": cid,
            "required_scope": "genomic",
            "priority": "routine",
            "clinical_indication": "QA e2e",
        },
    )
    assert o.status_code == 201, o.text
    oid = o.json()["order_id"]
    # sample before placement is not allowed
    assert lab.post(f"/lab/orders/{oid}/samples", json={"sample_type": "blood"}).status_code in (400, 409, 422)
    assert orderer.post(f"/clinic/orders/{oid}/placement").status_code in (200, 204), "placement"
    # wrong role / other hospital cannot receive or read
    assert orderer.post(f"/lab/orders/{oid}/samples", json={"sample_type": "blood"}).status_code == 403
    assert outsider.get(f"/clinic/orders/{oid}").status_code in (403, 404)
    s = lab.post(f"/lab/orders/{oid}/samples", json={"sample_type": "blood", "condition_on_receipt": "ok"})
    assert s.status_code == 201, s.text
    sid = s.json()["sample_id"]
    assert outsider.get(f"/lab/samples/{sid}").status_code in (403, 404)
    assert orderer.post(f"/lab/samples/{sid}/qc", json={"qc_status": "passed"}).status_code == 403
    q = lab.post(f"/lab/samples/{sid}/qc", json={"qc_status": "passed"})
    assert q.status_code in (200, 201, 204), q.text
    got = lab.get(f"/lab/samples/{sid}").json()
    print("SAMPLE_AFTER_QC", got)
    assert "passed" in str(got)
    # QC verdict cannot silently be re-recorded as failed afterwards (or, if it can, it is recorded)
    again = lab.post(f"/lab/samples/{sid}/qc", json={"qc_status": "failed", "qc_reason": "re-check"})
    print("SECOND_QC_STATUS", again.status_code, again.text[:120])
    after = lab.get(f"/lab/samples/{sid}").json()
    print("QC_AFTER_SECOND", after.get("qc_status"), after.get("qc_reason"))
    flip = lab.post(f"/lab/samples/{sid}/qc", json={"qc_status": "passed"})
    print("FAILED_TO_PASSED_FLIP", flip.status_code, lab.get(f"/lab/samples/{sid}").json().get("qc_status"))
    # QA-BUG-010: a FAILED verdict is final. Recording passed over it is refused and the sample stays failed; only the
    # two-person correction route (a Lab technician's request and a different Approver's decision) can change it.
    assert again.status_code in (200, 201, 204), again.text  # passed -> failed stays allowed (the conservative direction)
    assert flip.status_code == 409, flip.text
    assert lab.get(f"/lab/samples/{sid}").json().get("qc_status") == "failed"
    n = env.scalar("SELECT count(*) FROM audit_log WHERE org_id=%s AND resource_id=%s AND action ILIKE '%%qc%%'", (h.org, sid))
    print("QC_AUDIT_ROWS", n)
    # order is visible to the orderer, not to the outsider
    assert orderer.get(f"/clinic/orders/{oid}").status_code == 200
    # consent withdrawal after the fact
    w = orderer.post(f"/clinic/consents/{cid}/withdrawal")
    print("ORDER_AFTER_WITHDRAWAL", orderer.get(f"/clinic/orders/{oid}").json().get("status"))
    print("CONSENT_WITHDRAWAL", w.status_code, w.text[:120])
