# ruff: noqa: F811
"""INDIA-READINESS / unified report integration: the render gate (docs/india_readiness/07_UNIFIED_REPORT_INTEGRATION_VERIFICATION.md,
gaps U-1 to U-4).

A renderer asks `get_report_render_gate` before rendering anything. Pinned here: the answer is read from the database, never from
the caller; a report renders for the patient ONLY when it is released to the portal, not retracted or tombstoned, its consent holds,
and no released amendment supersedes it; an unreleased report renders for staff only as a marked DRAFT; a withdrawn one does not
render at all; and another organisation's report is not found.
"""

import uuid

import pytest

from clinical.data_access import PORTAL_RELEASE_CONSUMER, AuthorizationError, NotFoundError
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    T0,
    _pipeline,
    _retract,
    _staff_login,
    _tombstone,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    second_approver,
    vcf,
    world,
)

STAFF_COOKIE = "clinical_session"


def _gate(dao, org, report_id):
    return dao.get_report_render_gate(org["staff"], report_id)


@pytest.mark.parametrize("upto", ["draft", "under_review", "approved"])
def test_an_unreleased_report_renders_for_staff_only_as_a_marked_draft(dao, world, vcf, upto):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, upto)
    gate = _gate(dao, org, report_id)
    assert gate["state"] == upto
    assert gate["patient_view_allowed"] is False
    assert gate["clinician_view"] == "draft" and gate["draft_marking_required"] is True
    assert any("not released" in r for r in gate["reasons"])


def test_a_released_report_with_consent_renders_final_for_both(dao, world, vcf):
    org = world["a"]
    order_id, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    gate = _gate(dao, org, report_id)
    assert gate["patient_view_allowed"] is True and gate["clinician_view"] == "final"
    assert gate["reasons"] == [] and gate["order_id"] == order_id and gate["patient_id"] == org["first_patient"]


def test_a_retracted_report_renders_for_nobody(dao, conn, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    _retract(conn, org["org_id"], report_id, "wrong sample")
    gate = _gate(dao, org, report_id)
    assert gate["withdrawn"] is True and gate["patient_view_allowed"] is False and gate["clinician_view"] == "blocked"
    assert any("retracted" in r for r in gate["reasons"])


def test_a_tombstoned_report_renders_for_nobody(dao, conn, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    _tombstone(conn, org["org_id"], report_id)
    gate = _gate(dao, org, report_id)
    assert gate["patient_view_allowed"] is False and gate["clinician_view"] == "blocked"


def test_withdrawing_the_consent_blocks_the_patient_view_of_a_released_report(dao, conn, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT consent_id FROM consents WHERE org_id = %s AND patient_id = %s", (org["org_id"], org["first_patient"]))
        consent_id = cur.fetchone()[0]
    dao.withdraw_consent(org["staff"], consent_id)
    gate = _gate(dao, org, report_id)
    assert gate["consent_holds"] is False
    assert gate["patient_view_allowed"] is False and gate["clinician_view"] == "blocked"
    assert any("consent" in r for r in gate["reasons"])


def test_an_amendment_in_draft_does_not_supersede_and_a_released_one_does(dao, conn, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    amendment_report_id, _ = dao.create_amendment(org["staff"], report_id, "corrected gene symbol")
    assert _gate(dao, org, report_id)["superseded_by"] is None

    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT interpretation_id FROM reports WHERE id = %s", (amendment_report_id,))
        interpretation_id = cur.fetchone()[0]
    dao.record_sole_signatory_claim(
        org["staff"], interpretation_id=interpretation_id, report_id=amendment_report_id, reason="amendment: one signatory concurs"
    )
    dao.submit_for_review(org["staff"], amendment_report_id)
    dao.approve_report(second_approver(dao, org), amendment_report_id)
    assert _gate(dao, org, report_id)["superseded_by"] is None, "an approved but unreleased amendment does not supersede"
    dao._release_report(org["staff"], amendment_report_id, consumer=PORTAL_RELEASE_CONSUMER, actor_id=org["staff"].user_id)
    gate = _gate(dao, org, report_id)
    assert gate["superseded_by"] == amendment_report_id
    assert gate["patient_view_allowed"] is False
    assert any("amendment" in r for r in gate["reasons"])
    assert _gate(dao, org, amendment_report_id)["patient_view_allowed"] is True


def test_another_organisations_report_is_not_found_and_an_unknown_id_too(dao, world, vcf):
    _, report_id = _pipeline(dao, world["b"], world["b"]["first_patient"], vcf, "released")
    with pytest.raises(NotFoundError):
        _gate(dao, world["a"], report_id)
    with pytest.raises(NotFoundError):
        _gate(dao, world["a"], uuid.uuid4())


def test_a_role_without_a_reason_to_render_is_refused(dao, conn, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "released")
    user_id = dao.create_user(org["org_id"], "tech@a.example", PASSWORD)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, 'Lab technician', %s, %s)",
            (user_id, org["org_id"], user_id, T0),
        )
    conn.commit()
    with pytest.raises(AuthorizationError):
        dao.get_report_render_gate(dao.login("tech@a.example", org["org_id"], PASSWORD), report_id)


def test_the_route_reads_the_gate_and_takes_no_state_from_the_caller(client, dao, world, vcf):
    org = world["a"]
    _, report_id = _pipeline(dao, org, org["first_patient"], vcf, "approved")
    cookie = _staff_login(client, org["org_id"], org["staff_email"])
    # a caller-supplied "status" is ignored: the gate is read from the database (U-1)
    response = client.get(f"/review/reports/{report_id}/render-gate?status=released", cookies={STAFF_COOKIE: cookie})
    assert response.status_code == 200, response.text
    assert response.json()["patient_view_allowed"] is False and response.json()["clinician_view"] == "draft"

