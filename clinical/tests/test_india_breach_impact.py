# ruff: noqa: F811
"""INDIA-READINESS engineering: BREACH IMPACT IDENTIFICATION over the real application (scripts/compliance/breach_impact.py).

A synthetic account is "compromised" and does real things over HTTP; the identification must name exactly the people it touched.
It is the answer to the breach simulation's gaps G-1 (staff and non-patient personal data) and G-2 (a read route with no audit row):

  * a TARGETED read of one patient, through ANY route (patient, order, sample, consent, report ...) confirms that patient and no one else;
  * a BULK read (a list, a worklist, an audit-trail read) marks every patient of the organisation as POSSIBLE, never fewer;
  * staff reads confirm the named staff account or mark the whole directory possible;
  * a portal (patient-login) compromise confirms that patient;
  * REPLAYING EVERY GET ROUTE leaves nothing unmapped: a new audited resource type that the scope code cannot resolve fails here;
  * another organisation's people never appear; another user's acts and acts outside the window are excluded;
  * the summary carries counts, no identifier.

Synthetic data only. This tests that the scope is complete and correct against the audit trail. It does not decide whether anything is a
notifiable breach, and it keeps the CERT-In 6-hour and DPDP Rule 7 clocks (scripts/compliance/breach_clock.py) separate and untouched.
"""

import datetime as dt
import re
import uuid

import pytest

from clinical.tests.test_india_audit_coverage import QUERY, EXEMPT, as_patient, as_staff, fill, get_routes
from clinical.tests.test_w136_trends_retraction import (
    _pipeline,
    _portal_login,
    _staff,
    _staff_login,
    client,  # noqa: F401  (fixture)
    clinical_dsn,  # noqa: F401  (fixture)
    conn,  # noqa: F401  (fixture)
    dao,  # noqa: F401  (fixture)
    reset_the_login_throttle,  # noqa: F401  (fixture)
    vcf,  # noqa: F401  (fixture)
    world,  # noqa: F401  (fixture)
)
from scripts.compliance import breach_impact

UTC = dt.timezone.utc


def window():
    now = dt.datetime.now(UTC)
    return now - dt.timedelta(days=1), now + dt.timedelta(days=1)


@pytest.fixture()
def scene(world, client, conn, dao, vcf):
    a = world["a"]
    run = _pipeline(dao, a, a["first_patient"], vcf, upto="released")
    conn.commit()
    attacker = _staff(dao, conn, a["org_id"], "attacker@a.example")
    bystander = _staff(dao, conn, a["org_id"], "bystander@a.example")
    cookies = {
        "attacker": _staff_login(client, a["org_id"], "attacker@a.example"),
        "bystander": _staff_login(client, a["org_id"], "bystander@a.example"),
    }
    with conn.cursor() as cur:
        cur.execute("SELECT consent_id FROM consents WHERE patient_id = %s", (a["first_patient"],))
        consent_id = cur.fetchone()[0]
    conn.commit()
    return dict(a=a, b=world["b"], run=run, attacker=attacker, bystander=bystander, cookies=cookies, consent_id=consent_id)


def ident(conn, scene, **kw):
    t0, t1 = window()
    kw.setdefault("users", [scene["attacker"].user_id])
    return breach_impact.identify(conn, scene["a"]["org_id"], t0, t1, **kw)


def test_a_targeted_read_confirms_exactly_that_patient_through_any_resource(scene, client, conn):
    a, run = scene["a"], scene["run"]
    as_staff(client, scene["cookies"]["attacker"])
    for path in (
        f"/lab/samples/{run['sample_id']}",  # a SAMPLE id, not a patient id
        f"/review/reports/{run['report_id']}",  # a REPORT id
    ):
        assert client.get(path).status_code == 200, path
    impact = ident(conn, scene)
    assert impact.patients_confirmed == {a["first_patient"]}
    assert a["second_patient"] not in impact.patients_to_review()
    assert not impact.patients_possible and not impact.unmapped


def test_a_bulk_read_marks_every_patient_of_the_organisation_possible_and_never_another_organisations(scene, client, conn):
    a, b = scene["a"], scene["b"]
    as_staff(client, scene["cookies"]["attacker"])
    assert client.get("/clinic/patients").status_code == 200
    impact = ident(conn, scene)
    with conn.cursor() as cur:
        cur.execute("SELECT patient_id FROM patients WHERE org_id = %s", (a["org_id"],))
        everyone = {r[0] for r in cur.fetchall()}
    conn.commit()
    assert everyone >= {a["first_patient"], a["second_patient"]}
    assert impact.patients_possible == everyone
    assert not ({b["first_patient"], b["second_patient"]} & impact.patients_to_review())
    assert "staff_patient_list" in impact.bulk_actions


def test_staff_reads_are_scoped_the_directory_listing_marks_all_staff_possible(scene, client, conn):
    a = scene["a"]
    as_staff(client, scene["cookies"]["attacker"])
    assert client.get(f"/admin/users/{scene['bystander'].user_id}").status_code == 200
    impact = ident(conn, scene)
    assert impact.staff_confirmed == {scene["bystander"].user_id}
    assert not impact.staff_possible
    assert client.get("/admin/users").status_code == 200
    impact = ident(conn, scene)
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM users WHERE org_id = %s", (a["org_id"],))
        staff = {r[0] for r in cur.fetchall()}
    conn.commit()
    assert impact.staff_possible == staff
    assert impact.staff_confirmed == {scene["bystander"].user_id}


def test_replaying_every_get_route_leaves_nothing_unmapped_and_nothing_foreign(scene, client, conn):
    a, run = scene["a"], scene["run"]
    ids = {
        "patient_id": str(a["first_patient"]),
        "order_id": str(run["order_id"]),
        "sample_id": str(run["sample_id"]),
        "report_id": str(run["report_id"]),
        "consent_id": str(scene["consent_id"]),
        "user_id": str(scene["bystander"].user_id),
    }
    as_staff(client, scene["cookies"]["attacker"])
    for path, deps in sorted(get_routes().items()):
        if path in EXEMPT or "_get_patient_session" in deps:
            continue
        client.get(fill(path, **ids) + QUERY.get(path, ""))
    impact = ident(conn, scene)
    assert not impact.unmapped, f"audited acts the scope code cannot resolve (teach breach_impact): {impact.unmapped}"
    assert a["first_patient"] in impact.patients_confirmed
    assert impact.patients_possible >= {a["first_patient"], a["second_patient"]}
    assert not ({scene["b"]["first_patient"], scene["b"]["second_patient"]} & impact.patients_to_review())
    assert impact.staff_possible and scene["bystander"].user_id in impact.staff_to_review()


def test_a_patient_login_compromise_confirms_that_patient(scene, client, conn):
    a = scene["a"]
    cookie = _portal_login(client, a["org_id"], a["first_email"])
    as_patient(client, cookie)
    for path in ("/portal/me", "/portal/me/tests", "/portal/me/reports"):
        assert client.get(path).status_code == 200
    with conn.cursor() as cur:
        cur.execute("SELECT patient_login_id FROM patient_logins WHERE org_id = %s AND patient_id = %s", (a["org_id"], a["first_patient"]))
        login_id = cur.fetchone()[0]
    conn.commit()
    t0, t1 = window()
    impact = breach_impact.identify(conn, a["org_id"], t0, t1, patient_logins=[login_id])
    assert impact.patients_confirmed == {a["first_patient"]}
    assert not impact.unmapped


def test_other_users_and_acts_outside_the_window_are_excluded(scene, client, conn):
    a = scene["a"]
    as_staff(client, scene["cookies"]["bystander"])  # the bystander reads; the attacker does nothing
    assert client.get(f"/clinic/patients/{a['second_patient']}").status_code == 200
    impact = ident(conn, scene)
    assert impact.acts_in_scope == 0 or not impact.patients_to_review()
    # the attacker's act, but 3 days ago: outside a one-day window
    with conn.cursor() as cur:
        cur.execute(
            'INSERT INTO audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details) '
            "VALUES (%s, %s, now() - interval '3 days', 'Orderer', 'staff_patient_read', 'patient', %s, 'success', '{}'::jsonb)",
            (a["org_id"], scene["attacker"].user_id, str(a["first_patient"])),
        )
    conn.commit()
    assert not ident(conn, scene).patients_to_review()
    t0 = dt.datetime.now(UTC) - dt.timedelta(days=5)
    wide = breach_impact.identify(conn, a["org_id"], t0, dt.datetime.now(UTC) + dt.timedelta(days=1), users=[scene["attacker"].user_id])
    assert wide.patients_confirmed == {a["first_patient"]}


def test_refused_reads_are_listed_not_counted_as_exposure(scene, client, conn):
    b = scene["b"]
    as_staff(client, scene["cookies"]["attacker"])
    assert client.get(f"/clinic/patients/{b['first_patient']}").status_code == 404  # another organisation's patient
    impact = ident(conn, scene)
    assert not impact.patients_to_review()
    assert any(d["action"] == "staff_patient_read" for d in impact.denied_attempts)


def test_the_summary_carries_counts_and_no_identifier_and_inputs_are_validated(scene, client, conn):
    as_staff(client, scene["cookies"]["attacker"])
    client.get(f"/clinic/patients/{scene['a']['first_patient']}")
    summary = ident(conn, scene).summary()
    assert summary["patients_confirmed"] == 1
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", repr(summary))
    now = dt.datetime.now(UTC)
    with pytest.raises(ValueError):
        breach_impact.identify(conn, scene["a"]["org_id"], now.replace(tzinfo=None), now, users=[uuid.uuid4()])
    with pytest.raises(ValueError):
        breach_impact.identify(conn, scene["a"]["org_id"], now - dt.timedelta(1), now)
