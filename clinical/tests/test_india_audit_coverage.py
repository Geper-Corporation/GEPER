# ruff: noqa: F811
"""INDIA-READINESS engineering: AUDIT COVERAGE OF EVERY READ ROUTE, through the real HTTP application.

WHY THIS FILE EXISTS. The breach-response runbook (docs/india_readiness/10) finds affected people from `audit_log`. A read that
writes no row is invisible to it. The breach simulation (doc 22, gap G-2) showed that nothing proved every read route leaves a row.
This module proves it from the app itself, so a new read route that forgets its audit row FAILS HERE until it audits or is
listed, with a reason, in `EXEMPT`.

WHAT IT DOES
  * walks `app.routes` (descending into included routers) and takes every GET route;
  * calls each one as a real logged-in caller (an all-roles staff account; a portal patient for the `/portal` routes) and
    requires at least one new `audit_log` row in the caller's OWN organisation, naming the caller;
  * does so again with REAL data (a released report, an order, a sample, a consent) so the SUCCESS path is covered, not just a
    refusal, and checks the resource identifier on the row;
  * proves a second organisation's staff reading the first organisation's ids is refused, writes its refusal in ITS OWN
    organisation, and leaves the first organisation's log untouched (organisation isolation of the audit trail);
  * proves a role the route refuses is recorded as `denied`;
  * proves the audit table cannot be altered by the application role.

WHAT IT DOES NOT SHOW. That the log is complete against a determined attacker with database access, that every WRITE route
audits (the existing w120/w121/onb scans cover that), or any legal sufficiency of the log. Synthetic data only.
"""

import re
import uuid


from clinical.tests.test_w136_trends_retraction import (
    PATIENT_COOKIE,
    STAFF_COOKIE,
    _pipeline,
    _portal_login,
    _staff_login,
    client,  # noqa: F401  (fixture)
    clinical_dsn,  # noqa: F401  (fixture)
    conn,  # noqa: F401  (fixture)
    dao,  # noqa: F401  (fixture)
    reset_the_login_throttle,  # noqa: F401  (fixture)
    vcf,  # noqa: F401  (fixture)
    world,  # noqa: F401  (fixture)
)

# GET routes that deliberately leave no audit row, each with the reason. A route listed here that no longer exists fails the
# census, so this cannot rot into a list of paths that mean nothing.
EXEMPT = {
    "/": "service banner; no data",
    "/healthz": "liveness probe; no data",
    "/readyz": "readiness probe; no data",
    "/auth/me": "the caller's own session identity (role names); no patient data, no other person",
    "/auth/me/signing-identity": "the caller's own signing identity; no patient data",
    "/auth/me/roles": "the caller's own roles and the capabilities they grant (the same data as /auth/me); no patient data, no other person",
    "/clinic/tests": "the organisation's test CATALOGUE: no patient and no person",
    "/admin/organisation/retention-policy": "the organisation's retention SETTINGS; no patient and no person",
    "/review/final-report/renderer-status": "whether the PDF renderer is installed; a service capability, no data",
    # the patient portal port: the sign-in steps that come BEFORE a session exists have no organisation to write a row in; each answers by a signed cookie
    "/portal/login/code": "whether a sign-in code is waiting, by the signed challenge cookie; no patient data",
    "/portal/oauth/providers": "which outside sign-ins the deployment offers; no data",
    # migration 0051 (hospital network only): asked BEFORE a staff sign-in; no session, so no organisation to write a row in
    "/auth/staff-network": "whether staff sign-in is available from the caller's network: one boolean, before any session; no data",
    # migration 0058 (hospital computers only): asked BEFORE a staff sign-in; the browser's key is looked up, no session and so no organisation to write a row in
    "/auth/computer": "whether this browser is a registered hospital computer: one boolean, before any session; no data",
    "/portal/oauth/{provider}/start": "redirect to the outside provider; no data, no session yet",
    "/portal/oauth/{provider}/callback": "the way back from the outside provider; its sign-in outcome is recorded by the login itself",
    "/portal/phone": "the patient's own sign-in phone state: a masked hint and whether a code is waiting; no report and no other person",
}
QUERY = {"/exceptions/worklist": "?owner=orderer"}
SUBSTITUTE = {"name": "1", "kind": "results-json", "analysis_type": "pathways"}


def get_routes():
    from clinical.app import app

    found = {}

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
                continue
            children = getattr(route, "routes", None)
            if children:
                walk(children)
                continue
            dependant = getattr(route, "dependant", None)
            if dependant is None or "GET" not in (getattr(route, "methods", None) or ()):
                continue
            found[route.path] = {d.call.__name__ for d in dependant.dependencies}

    walk(app.routes)
    assert found, "no GET route found: the census would be vacuous"
    return found


def fill(path, **ids):
    return re.sub(r"\{(\w+)\}", lambda m: ids.get(m.group(1)) or SUBSTITUTE.get(m.group(1)) or str(uuid.uuid4()), path)


def audit_since(conn, mark):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT org_id, user_id, action, outcome, resource_type, resource_id FROM audit_log WHERE log_id > %s ORDER BY log_id",
            (mark,),
        )
        rows = cur.fetchall()
    conn.commit()
    return rows


def mark(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT coalesce(max(log_id), 0) FROM audit_log")
        value = cur.fetchone()[0]
    conn.commit()
    return value


def as_staff(client, cookie):
    client.cookies.clear()
    client.cookies.set(STAFF_COOKIE, cookie)


def as_patient(client, cookie):
    client.cookies.clear()
    client.cookies.set(PATIENT_COOKIE, cookie)


def test_every_get_route_is_audited_or_exempt_with_a_reason(world, client, conn):
    org = world["a"]
    routes = get_routes()
    assert set(EXEMPT) <= set(routes), f"EXEMPT names a route that no longer exists: {sorted(set(EXEMPT) - set(routes))}"
    staff_cookie = _staff_login(client, org["org_id"], org["staff_email"])
    patient_cookie = _portal_login(client, org["org_id"], org["first_email"])
    staff_user = org["staff"].user_id
    silent, covered = [], []
    for path, deps in sorted(routes.items()):
        if path in EXEMPT:
            continue
        portal = "_get_patient_session" in deps
        (as_patient if portal else as_staff)(client, patient_cookie if portal else staff_cookie)
        before = mark(conn)
        response = client.get(fill(path) + QUERY.get(path, ""))
        rows = audit_since(conn, before)
        mine = [r for r in rows if r[0] == org["org_id"]]
        if not mine:
            silent.append((path, response.status_code))
            continue
        assert all(r[0] == org["org_id"] for r in rows if r[0] is not None), f"{path}: a row in ANOTHER organisation"
        if not portal:
            assert any(r[1] == staff_user for r in mine), f"{path}: no audit row names the calling user"
        covered.append(path)
    assert not silent, "GET routes that wrote no audit row (audit them, or list them in EXEMPT with a reason): " + repr(silent)
    assert len(covered) + len(EXEMPT) == len(routes)


def test_the_success_path_of_each_patient_data_read_is_audited_with_its_resource_id(world, client, conn, dao, vcf):
    org = world["a"]
    patient = org["first_patient"]
    run = _pipeline(dao, org, patient, vcf, upto="released")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT consent_id FROM consents WHERE patient_id = %s", (patient,))
        consent_id = cur.fetchone()[0]
    conn.commit()
    staff_cookie = _staff_login(client, org["org_id"], org["staff_email"])
    patient_cookie = _portal_login(client, org["org_id"], org["first_email"])

    expected = {  # path -> (success action, resource id the row must carry, or None for a list)
        f"/clinic/patients/{patient}": ("staff_patient_read", str(patient)),
        f"/clinic/orders/{run['order_id']}": ("staff_order_read", str(run["order_id"])),
        f"/clinic/consents/{consent_id}": ("staff_consent_read", str(consent_id)),
        f"/lab/samples/{run['sample_id']}": ("staff_sample_read", str(run["sample_id"])),
        f"/review/reports/{run['report_id']}": ("report_status_read", str(run["report_id"])),
        f"/review/reports/{run['report_id']}/render-gate": ("report_render_gate_read", str(run["report_id"])),
        f"/review/reports/{run['report_id']}/review-history": ("review_history_read", str(run["report_id"])),
        "/clinic/patients": ("staff_patient_list", None),
        "/review/data-principal-requests": ("data_principal_requests_read", None),
        "/review/legal-holds": ("legal_hold_read", None),
        "/review/retraction-notifications": ("retraction_notifications_listed", None),
        "/review/retraction-reviews": ("retraction_reviews_listed", None),
        "/admin/audit": ("audit_read", None),
        "/admin/activity": ("administration_activity_read", None),
    }
    as_staff(client, staff_cookie)
    for path, (action, resource_id) in expected.items():
        before = mark(conn)
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code, response.text[:200])
        rows = [r for r in audit_since(conn, before) if r[0] == org["org_id"] and r[2] == action]
        assert rows, f"{path}: no `{action}` row"
        assert all(r[3] == "success" for r in rows), (path, rows)
        if resource_id is not None:
            assert rows[0][5] == resource_id, (path, rows[0])

    as_patient(client, patient_cookie)
    portal = {
        "/portal/me": "portal_patient_record_read",
        "/portal/me/tests": "portal_orders_read",
        "/portal/me/trends": "portal_report_trend_read",
        "/portal/me/reports": "portal_reports_read",
        "/portal/me/data-summary": "portal_data_summary_read",
        "/portal/me/requests": "portal_data_principal_requests_read",
        f"/portal/me/reports/{run['report_id']}": "portal_report_read",
    }
    for path, action in portal.items():
        before = mark(conn)
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code, response.text[:200])
        rows = [r for r in audit_since(conn, before) if r[0] == org["org_id"] and r[2] == action]
        assert rows and all(r[3] == "success" for r in rows), (path, rows)
        with conn.cursor() as cur:  # the actor of a portal read is the patient login, named in `details`, with no clinical content
            cur.execute("SELECT details FROM audit_log WHERE log_id > %s AND action = %s", (before, action))
            details = [d[0] for d in cur.fetchall()]
        conn.commit()
        assert details and all(str(d.get("actor", "")).startswith("patient_login:") for d in details), (path, details)
        assert all(str(patient) in str(d.get("patient_id")) for d in details), (path, details)


def test_another_organisations_staff_cannot_read_and_leave_their_trace_in_their_own_organisation(world, client, conn, dao, vcf):
    a, b = world["a"], world["b"]
    run = _pipeline(dao, a, a["first_patient"], vcf, upto="released")
    conn.commit()
    b_cookie = _staff_login(client, b["org_id"], b["staff_email"])
    as_staff(client, b_cookie)
    targets = [
        f"/clinic/patients/{a['first_patient']}",
        f"/clinic/orders/{run['order_id']}",
        f"/lab/samples/{run['sample_id']}",
        f"/review/reports/{run['report_id']}",
        f"/review/reports/{run['report_id']}/render-gate",
        f"/review/reports/{run['report_id']}/final-report-record",
    ]
    for path in targets:
        before = mark(conn)
        response = client.get(path)
        assert response.status_code == 404, (path, response.status_code)
        rows = audit_since(conn, before)
        assert rows, f"{path}: a refused cross-organisation read left no audit row"
        assert all(r[0] == b["org_id"] for r in rows), f"{path}: the refusal was written outside the caller's organisation: {rows}"
        assert all(r[3] != "success" for r in rows), (path, rows)
    # and nothing of A's was read: organisation A's log carries no row naming B's user
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM audit_log WHERE org_id = %s AND user_id = %s", (a["org_id"], b["staff"].user_id))
        assert cur.fetchone()[0] == 0
    conn.commit()


def test_a_role_the_route_refuses_is_recorded_as_denied(world, client, conn, dao):
    org = world["a"]
    patient = org["first_patient"]
    # an Auditor-only account: the patient-record reader requires Orderer, Interpreter or Approver
    auditor = dao.create_user(org["org_id"], "auditor-only@a.example", "pw-Strong-1234567")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) "
            "VALUES (%s, %s, 'Auditor', %s, now())",
            (auditor, org["org_id"], org["staff"].user_id),
        )
    conn.commit()
    from clinical.tests import test_w136_trends_retraction as w136

    cookie = None
    try:
        w136.PASSWORD, saved = "pw-Strong-1234567", w136.PASSWORD
        cookie = _staff_login(client, org["org_id"], "auditor-only@a.example")
    finally:
        w136.PASSWORD = saved
    as_staff(client, cookie)
    before = mark(conn)
    response = client.get(f"/clinic/patients/{patient}")
    assert response.status_code == 403, response.status_code
    rows = [r for r in audit_since(conn, before) if r[0] == org["org_id"]]
    assert any(r[3] == "denied" and r[1] == auditor for r in rows), rows


def test_the_application_role_cannot_alter_or_delete_the_audit_trail(conn):
    with conn.cursor() as cur:
        for role in ("clinical_app", "clinical_web", "clinical_worker", "clinical_auth", "clinical_retention"):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cur.fetchone() is None:
                continue
            for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                cur.execute("SELECT has_table_privilege(%s, 'audit_log', %s)", (role, privilege))
                assert cur.fetchone()[0] is False, f"{role} holds {privilege} on audit_log"
    conn.commit()
