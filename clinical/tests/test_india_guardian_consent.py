# ruff: noqa: F811
"""INDIA-READINESS engineering: CONSENT FOR A CHILD THROUGH A GUARDIAN (migration 0029; DPDP Act s.9, Rules 10-12).

WHAT IS PROVEN HERE is the MECHANISM, and that it fails closed:
  * by default a minor's consent is refused (no method is accepted until the organisation lists one), an adult's is untouched;
  * an authorisation is PENDING until a DIFFERENT person verifies it, by a method the organisation's policy lists;
  * it can be rejected, withdrawn (the consents resting on it are withdrawn with it), can expire, and must cover the scope;
  * the whole history is kept and readable, nothing is overwritten (a policy change is a new version);
  * a patient who reaches the age of majority is flagged for their own consent;
  * a minor cannot submit a portal request, or be given a portal credential, without a valid authorisation;
  * every act is audited WITHOUT the guardian's name or contact, and no organisation can see or act on another's.

WHAT IS NOT PROVEN, AND CANNOT BE BY ENGINEERING: that any method listed here is a legally sufficient verification under Rule 10, or that
the Fourth Schedule exemption does or does not apply. The tests use an invented method code, `desk_register_check`, only as a label.
Synthetic data only.
"""

import datetime as dt
import uuid

import pytest

from clinical.data_access import AuthorizationError, GuardianConsentError, GuardianConsentRequired, NotFoundError
from clinical.tests.test_india_audit_coverage import as_staff, audit_since, mark
from clinical.tests.test_w136_trends_retraction import (
    PASSWORD,
    _portal_login,
    _staff,
    _staff_login,
    client,  # noqa: F401  (fixture)
    clinical_dsn,  # noqa: F401  (fixture)
    conn,  # noqa: F401  (fixture)
    dao,  # noqa: F401  (fixture)
    reset_the_login_throttle,  # noqa: F401  (fixture)
    world,  # noqa: F401  (fixture)
)

METHOD = "desk_register_check"  # an invented LABEL: no legal sufficiency is implied
SCOPE = "testing"
GUARDIAN_NAME = "Guardian-Name-Must-Not-Reach-The-Audit-Log"
GUARDIAN_CONTACT = "guardian-contact-must-not-reach-the-audit-log@example.org"


def today():
    return dt.datetime.now(dt.timezone.utc).date()


def years_ago(n):
    t = today()
    return t.replace(year=t.year - n, day=min(t.day, 28))


@pytest.fixture()
def scene(world, dao, conn):
    org = world["a"]
    staff = org["staff"]  # holds every role, including Orderer and Administrator
    second = _staff(dao, conn, org["org_id"], "second@a.example")  # a DIFFERENT person for verification
    child = dao.create_patient(staff, "Child Patient", years_ago(9), "F")
    adult = dao.create_patient(staff, "Adult Patient", years_ago(40), "M")
    conn.commit()
    return dict(org=org, staff=staff, second=second, child=child, adult=adult, other=world["b"])


def set_policy(dao, session, **over):
    args = dict(
        mode="enforce",
        age_of_majority=18,
        verification_required=True,
        accepted_methods=[METHOD],
        require_separate_verifier=True,
        authorisation_valid_days=None,
        legal_basis_note="",
    )
    args.update(over)
    return dao.set_guardian_consent_policy(session, **args)


def authorised(dao, sc, scope=SCOPE, verify=True):
    g = dao.record_guardian(sc["staff"], sc["child"], GUARDIAN_NAME, "mother", GUARDIAN_CONTACT, "REG-1")
    a = dao.record_guardian_authorisation(sc["staff"], sc["child"], g["guardian_id"], scope, METHOD)
    if verify:
        dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "verified", "EVIDENCE-1", "checked at the desk")
    return g, a


def test_the_default_policy_fails_closed_for_a_minor_and_leaves_an_adult_alone(scene, dao, conn):
    sc = scene
    assert dao.get_guardian_consent_policy(sc["staff"])["is_default"] is True
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], SCOPE)
    assert dao.record_consent(sc["staff"], sc["adult"], SCOPE)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM consents WHERE patient_id = %s", (sc["child"],))
        assert cur.fetchone()[0] == 0
    conn.commit()


def test_an_authorisation_is_pending_until_a_different_person_verifies_it(scene, dao):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc, verify=False)
    assert a["status"] == "pending"
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], SCOPE)
    with pytest.raises(GuardianConsentError, match="different person"):
        dao.verify_guardian_authorisation(sc["staff"], a["authorisation_id"], "verified", "EVIDENCE-1", "self-verification")
    dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "verified", "EVIDENCE-1", "checked at the desk")
    consent = dao.record_consent(sc["staff"], sc["child"], SCOPE)
    listing = dao.list_guardian_authorisations(sc["staff"], sc["child"])
    assert listing["patient_is_minor"] is True
    only = listing["authorisations"][0]
    assert only["status"] == "verified" and [e["event"] for e in only["events"]] == ["verified"]
    assert [c["consent_id"] for c in only["consents"]] == [consent]
    with pytest.raises(GuardianConsentError, match="already been judged"):
        dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "rejected", None, "again")


def test_only_methods_the_organisation_lists_can_be_used_and_verification_needs_evidence(scene, dao):
    sc = scene
    g = dao.record_guardian(sc["staff"], sc["child"], GUARDIAN_NAME, "father")
    with pytest.raises(GuardianConsentError, match="not accepted"):  # the default policy lists nothing
        dao.record_guardian_authorisation(sc["staff"], sc["child"], g["guardian_id"], SCOPE, METHOD)
    set_policy(dao, sc["staff"])
    a = dao.record_guardian_authorisation(sc["staff"], sc["child"], g["guardian_id"], SCOPE, METHOD)
    with pytest.raises(GuardianConsentError, match="verification_ref"):
        dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "verified", None, "no evidence")
    with pytest.raises(GuardianConsentError, match="applies to a verification only"):
        dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "rejected", "REF", "bad")
    with pytest.raises(GuardianConsentError):
        dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "approved", "REF", "bad outcome")


def test_a_rejected_authorisation_never_authorises(scene, dao):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc, verify=False)
    dao.verify_guardian_authorisation(sc["second"], a["authorisation_id"], "rejected", None, "could not establish the relationship")
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], SCOPE)


def test_the_authorisation_must_cover_the_scope(scene, dao):
    sc = scene
    set_policy(dao, sc["staff"])
    authorised(dao, sc, scope="testing")
    assert dao.record_consent(sc["staff"], sc["child"], "testing")
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], "research")


def test_an_expired_authorisation_stops_authorising(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    conn.rollback()
    with conn.cursor() as cur:  # the owner connection moves time: the application roles cannot update this table
        cur.execute("UPDATE guardian_authorisations SET valid_until = now() - interval '1 hour' WHERE authorisation_id = %s", (a["authorisation_id"],))
    conn.commit()
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], SCOPE)
    assert dao.list_guardian_authorisations(sc["staff"], sc["child"])["authorisations"][0]["status"] == "expired"


def test_the_policy_validity_period_is_applied_and_a_past_valid_until_is_refused(scene, dao):
    sc = scene
    set_policy(dao, sc["staff"], authorisation_valid_days=30)
    g = dao.record_guardian(sc["staff"], sc["child"], GUARDIAN_NAME, "mother")
    a = dao.record_guardian_authorisation(sc["staff"], sc["child"], g["guardian_id"], SCOPE, METHOD)
    assert 29 <= (a["valid_until"] - dt.datetime.now(dt.timezone.utc)).days <= 30
    with pytest.raises(GuardianConsentError, match="future"):
        dao.record_guardian_authorisation(
            sc["staff"], sc["child"], g["guardian_id"], SCOPE, METHOD, dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
        )


def test_withdrawal_withdraws_the_consents_resting_on_it_and_keeps_the_history(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    c1, c2 = dao.record_consent(sc["staff"], sc["child"], SCOPE), dao.record_consent(sc["staff"], sc["child"], SCOPE)
    result = dao.withdraw_guardian_authorisation(sc["staff"], a["authorisation_id"], "the guardian withdrew in person")
    assert result["status"] == "withdrawn" and result["consents_withdrawn"] == 2
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM consents WHERE authorised_by = %s AND withdrawn_at IS NOT NULL", (a["authorisation_id"],))
        assert cur.fetchone()[0] == 2
    conn.commit()
    history = dao.list_guardian_authorisations(sc["staff"], sc["child"])["authorisations"][0]
    assert history["status"] == "withdrawn"
    assert [e["event"] for e in history["events"]] == ["verified", "withdrawn"]
    assert {c["consent_id"] for c in history["consents"]} == {c1, c2}  # the consents stay as history
    with pytest.raises(GuardianConsentError, match="already been withdrawn"):
        dao.withdraw_guardian_authorisation(sc["staff"], a["authorisation_id"], "again")
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], SCOPE)


def test_the_policy_is_versioned_relaxing_needs_a_recorded_basis_and_modes_behave(scene, dao, conn):
    sc = scene
    with pytest.raises(GuardianConsentError, match="legal_basis_note"):
        set_policy(dao, sc["staff"], mode="off")
    with pytest.raises(GuardianConsentError, match="legal_basis_note"):
        set_policy(dao, sc["staff"], verification_required=False)
    for bad in (dict(mode="maybe"), dict(age_of_majority=0), dict(age_of_majority=True), dict(accepted_methods=["Bad Code!"]),
                dict(accepted_methods=[METHOD, METHOD]), dict(authorisation_valid_days=0)):  # fmt: skip
        with pytest.raises(GuardianConsentError):
            set_policy(dao, sc["staff"], **bad)
    set_policy(dao, sc["staff"], mode="record_only", legal_basis_note="counsel advised record-only while Rule 10 is not in force")
    child_consent = dao.record_consent(sc["staff"], sc["child"], SCOPE)  # recorded without an authorisation
    with conn.cursor() as cur:
        cur.execute("SELECT authorised_by FROM consents WHERE consent_id = %s", (child_consent,))
        assert cur.fetchone()[0] is None
    conn.commit()
    set_policy(dao, sc["staff"], mode="off", legal_basis_note="counsel advised the exemption applies")
    assert dao.record_consent(sc["staff"], sc["child"], "other")
    set_policy(dao, sc["staff"])  # back to enforce
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], "third")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM guardian_consent_policy_versions WHERE org_id = %s", (sc["org"]["org_id"],))
        assert cur.fetchone()[0] == 3  # three NEW versions (the rejected ones wrote nothing); none overwritten
    conn.commit()
    assert dao.get_guardian_consent_policy(sc["staff"])["mode"] == "enforce"


def test_the_age_of_majority_is_configurable_and_reaching_it_flags_the_consent_for_renewal(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    authorised(dao, sc)
    dao.record_consent(sc["staff"], sc["child"], SCOPE)
    assert dao.list_consents_needing_reconsent(sc["staff"]) == []
    with conn.cursor() as cur:  # the owner connection ages the patient: they are now 19
        cur.execute("UPDATE patients SET dob = %s WHERE patient_id = %s", (years_ago(19), sc["child"]))
    conn.commit()
    due = dao.list_consents_needing_reconsent(sc["staff"])
    assert [d["patient_id"] for d in due] == [sc["child"]]
    assert dao.record_consent(sc["staff"], sc["child"], "new-scope")  # an adult no longer needs a guardian
    set_policy(dao, sc["staff"], age_of_majority=21)  # the threshold is data, not code
    with pytest.raises(GuardianConsentRequired):
        dao.record_consent(sc["staff"], sc["child"], "another-scope")


def test_a_minor_cannot_be_given_a_portal_credential_or_submit_a_request_without_authorisation(scene, dao, conn, client):
    sc = scene
    org = sc["org"]
    with pytest.raises(GuardianConsentRequired):
        dao.enrol_patient_login(sc["staff"], sc["child"], "child-portal@a.example", PASSWORD)
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    dao.enrol_patient_login(sc["staff"], sc["child"], "child-portal@a.example", PASSWORD)
    cookie = _portal_login(client, org["org_id"], "child-portal@a.example")
    client.cookies.clear()
    client.cookies.set("clinical_patient_session", cookie)
    from clinical.tests.test_w136_trends_retraction import PATIENT_COOKIE

    client.cookies.clear()
    client.cookies.set(PATIENT_COOKIE, cookie)
    body = {"kind": "access", "details": "I would like a copy of my data"}
    assert client.post("/portal/me/requests", json=body).status_code == 201
    dao.withdraw_guardian_authorisation(sc["staff"], a["authorisation_id"], "the guardian withdrew")
    refused = client.post("/portal/me/requests", json=body)
    assert refused.status_code == 403 and "parent or guardian" in refused.text
    # an adult's portal is untouched
    cookie_a = _portal_login(client, org["org_id"], org["first_email"])
    client.cookies.clear()
    client.cookies.set(PATIENT_COOKIE, cookie_a)
    assert client.post("/portal/me/requests", json=body).status_code == 201


def test_roles_are_enforced(scene, dao, conn):
    sc = scene
    org_id = sc["org"]["org_id"]
    set_policy(dao, sc["staff"])

    def single(role, email):
        user = dao.create_user(org_id, email, PASSWORD)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, now())",
                (user, org_id, role, sc["staff"].user_id),
            )
        conn.commit()
        return dao.login(email, org_id, PASSWORD)

    tech, auditor, orderer = single("Lab technician", "t@a.example"), single("Auditor", "au@a.example"), single("Orderer", "o@a.example")
    g = dao.record_guardian(orderer, sc["child"], GUARDIAN_NAME, "mother")
    a = dao.record_guardian_authorisation(orderer, sc["child"], g["guardian_id"], SCOPE, METHOD)
    for call in (
        lambda: dao.record_guardian(tech, sc["child"], "x", "mother"),
        lambda: dao.record_guardian(auditor, sc["child"], "x", "mother"),
        lambda: dao.record_guardian_authorisation(auditor, sc["child"], g["guardian_id"], SCOPE, METHOD),
        lambda: dao.verify_guardian_authorisation(orderer, a["authorisation_id"], "verified", "R", "n"),  # an Orderer cannot verify
        lambda: dao.verify_guardian_authorisation(auditor, a["authorisation_id"], "verified", "R", "n"),
        lambda: dao.withdraw_guardian_authorisation(auditor, a["authorisation_id"], "r"),
        lambda: dao.set_guardian_consent_policy(orderer, "enforce", 18, True, [METHOD], True, None, ""),  # Administrator only
        lambda: dao.list_guardian_authorisations(tech, sc["child"]),
    ):
        with pytest.raises(AuthorizationError):
            call()
    assert dao.list_guardian_authorisations(auditor, sc["child"])["authorisations"]  # an Auditor may read


def test_another_organisation_can_neither_see_nor_act_and_isolation_is_by_rls(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    other = sc["other"]["staff"]
    for call in (
        lambda: dao.record_guardian(other, sc["child"], "x", "mother"),
        lambda: dao.list_guardian_authorisations(other, sc["child"]),
        lambda: dao.verify_guardian_authorisation(other, a["authorisation_id"], "verified", "R", "n"),
        lambda: dao.withdraw_guardian_authorisation(other, a["authorisation_id"], "r"),
        lambda: dao.record_guardian_authorisation(other, sc["child"], g["guardian_id"], SCOPE, METHOD),
    ):
        with pytest.raises(NotFoundError):
            call()
    assert dao.get_guardian_consent_policy(other)["is_default"] is True  # org A's policy is not org B's


def test_every_act_is_audited_without_the_guardians_name_or_contact(scene, dao, conn):
    sc = scene
    before = mark(conn)
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    dao.record_consent(sc["staff"], sc["child"], SCOPE)
    dao.list_guardian_authorisations(sc["staff"], sc["child"])
    dao.list_consents_needing_reconsent(sc["staff"])
    dao.withdraw_guardian_authorisation(sc["staff"], a["authorisation_id"], "withdrawn by the guardian")
    rows = audit_since(conn, before)
    actions = {r[2] for r in rows if r[3] == "success"}
    assert {
        "guardian_policy_set", "guardian_recorded", "guardian_authorisation_recorded", "guardian_authorisation_judged",
        "guardian_authorisations_read", "guardian_reconsent_due_read", "guardian_authorisation_withdrawn",
    } <= actions  # fmt: skip
    with conn.cursor() as cur:
        cur.execute("SELECT details::text FROM audit_log WHERE log_id > %s", (before,))
        text = " ".join(r[0] for r in cur.fetchall())
    conn.commit()
    assert GUARDIAN_NAME not in text and GUARDIAN_CONTACT not in text and "EVIDENCE-1" not in text


def test_the_new_tables_cannot_be_altered_or_deleted_by_an_application_role(conn):
    tables = ("guardians", "guardian_authorisations", "guardian_authorisation_events", "guardian_consent_policy_versions")
    with conn.cursor() as cur:
        for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_auth"):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cur.fetchone() is None:
                continue
            for table in tables:
                for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                    cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege))
                    assert cur.fetchone()[0] is False, f"{role} holds {privilege} on {table}"
    conn.commit()


def test_the_http_routes_end_to_end(scene, dao, conn, client):
    sc = scene
    org = sc["org"]
    cookie = _staff_login(client, org["org_id"], org["staff_email"])
    second_cookie = _staff_login(client, org["org_id"], "second@a.example")
    as_staff(client, cookie)
    policy = {
        "mode": "enforce", "age_of_majority": 18, "verification_required": True, "accepted_methods": [METHOD],
        "require_separate_verifier": True, "authorisation_valid_days": None, "legal_basis_note": "",
    }  # fmt: skip
    assert client.get("/clinic/guardian-consent-policy").json()["is_default"] is True
    assert client.put("/clinic/guardian-consent-policy", json={**policy, "mode": "maybe"}).status_code == 400
    assert client.put("/clinic/guardian-consent-policy", json=policy).status_code == 200
    refused = client.post(f"/clinic/patients/{sc['child']}/consents", json={"scope": SCOPE})
    assert refused.status_code == 409 and "guardian authorisation" in refused.text
    g = client.post(f"/clinic/patients/{sc['child']}/guardians", json={"full_name": GUARDIAN_NAME, "relationship": "mother"})
    assert g.status_code == 201, g.text
    a = client.post(
        f"/clinic/patients/{sc['child']}/guardian-authorisations",
        json={"guardian_id": g.json()["guardian_id"], "scope": SCOPE, "method": METHOD},
    )
    assert a.status_code == 201 and a.json()["status"] == "pending", a.text
    aid = a.json()["authorisation_id"]
    own = client.post(f"/clinic/guardian-authorisations/{aid}/verification", json={"outcome": "verified", "verification_ref": "R", "note": "n"})
    assert own.status_code == 400 and "different person" in own.text
    as_staff(client, second_cookie)
    ok = client.post(f"/clinic/guardian-authorisations/{aid}/verification", json={"outcome": "verified", "verification_ref": "R", "note": "n"})
    assert ok.status_code == 200 and ok.json()["status"] == "verified", ok.text
    as_staff(client, cookie)
    assert client.post(f"/clinic/patients/{sc['child']}/consents", json={"scope": SCOPE}).status_code == 201
    listing = client.get(f"/clinic/patients/{sc['child']}/guardian-authorisations")
    assert listing.status_code == 200 and listing.json()["authorisations"][0]["status"] == "verified"
    assert client.get("/clinic/guardian-reconsent-due").json() == []
    withdrawn = client.post(f"/clinic/guardian-authorisations/{aid}/withdrawal", json={"reason": "guardian withdrew"})
    assert withdrawn.status_code == 200 and withdrawn.json()["consents_withdrawn"] == 1
    assert client.post(f"/clinic/patients/{uuid.uuid4()}/guardians", json={"full_name": "x", "relationship": "mother"}).status_code == 404
    assert client.post(f"/clinic/patients/{sc['child']}/guardians", json={"full_name": "x", "relationship": "mother", "extra": 1}).status_code == 422


class TestARaceBetweenTwoJudgementsIsAnOrdinaryRefusal:
    """Two requests that both read the authorisation as pending, then both try to judge (or withdraw) it: the partial UNIQUE indexes already let
    only one win, but the loser used to surface as a raw database error (an HTTP 500). It must be the same refusal as judging an authorisation
    that is already judged. The stale read is reproduced by handing the second request the row as it was before the first one committed."""

    def _stale(self, dao, monkeypatch, authorisation_id, org_id):
        stale = dao._authorisation_for_update(org_id, authorisation_id)
        monkeypatch.setattr(type(dao), "_authorisation_for_update", lambda self, o, a: stale)

    def test_a_second_verification_that_lost_the_race_is_a_refusal_not_a_database_error(self, scene, dao, conn, monkeypatch):
        set_policy(dao, scene["staff"])
        aid = authorised(dao, scene, verify=False)[1]["authorisation_id"]
        self._stale(dao, monkeypatch, aid, scene["org"]["org_id"])
        dao.verify_guardian_authorisation(scene["second"], aid, "verified", "REF-1", "first")
        conn.commit()
        with pytest.raises(GuardianConsentError):
            dao.verify_guardian_authorisation(scene["second"], aid, "rejected", None, "second, from the stale read")

    def test_a_second_withdrawal_that_lost_the_race_is_a_refusal_not_a_database_error(self, scene, dao, conn, monkeypatch):
        set_policy(dao, scene["staff"])
        aid = authorised(dao, scene)[1]["authorisation_id"]
        self._stale(dao, monkeypatch, aid, scene["org"]["org_id"])
        dao.withdraw_guardian_authorisation(scene["staff"], aid, "first")
        conn.commit()
        with pytest.raises(GuardianConsentError):
            dao.withdraw_guardian_authorisation(scene["staff"], aid, "second, from the stale read")
