# ruff: noqa: F811
"""
The replaced-report rule (founder decision), for the patient portal.

When an APPROVED corrected version (an amendment) supersedes a released report, the portal no longer presents the old report as
current. The way a withdrawn report is handled is mirrored:

  * the original stays in the record and stays LISTED, as a replaced notice item (status "replaced", the fixed notice, its id, its
    first release date, when the correction was approved and the corrected version's id), never deleted or altered;
  * the single read of the original answers 410 with the same item, so a bookmarked link points at the corrected version;
  * the corrected version's id is given ONLY when that version is released to the patient; until then the item carries no id and
    the notice says the corrected version is not yet available;
  * the patient summary of a replaced report is refused (the one anonymous refusal); the summary served is the corrected version's;
  * withdrawal outranks replacement; a draft, or a retracted, amendment replaces nothing.

Real database, real writers (create_amendment, approve, release, seal), synthetic data.
"""

import uuid

from clinical.data_access import PATIENT_SUMMARY_ENV, portal_report_is_replaced
from clinical.portal_endpoints import PORTAL_REPORT_REPLACED_NOTICE, PORTAL_REPORT_REPLACED_PENDING_NOTICE
from clinical.tests.second_approver import second_approver
from clinical.tests.test_patient_report_summary import _approved, _release, _seal, _summary_url
from clinical.tests.test_w136_trends_retraction import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    PATIENT_COOKIE,
    THE_REFUSAL,
    _amend,
    _pipeline,
    _portal_login,
    _sign_and_submit,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)

REPLACED_KEYS = {"status", "report_id", "released_at", "replaced_at", "replaced_by_report_id", "notice"}
AMENDMENT_REASON = "replaced-rule-amendment-reason-must-never-reach-a-patient"


def _get(client, cookie, path):
    return client.get(path, cookies={PATIENT_COOKIE: cookie} if cookie else {})


def _listed(client, cookie):
    response = _get(client, cookie, "/portal/me/reports")
    assert response.status_code == 200, response.text
    return {r["report_id"]: r for r in response.json()}


def _one(conn, sql, params=()):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
    conn.rollback()
    return row


def _approved_amendment(dao, conn, org, run, reason=AMENDMENT_REASON):
    """An amendment carried to APPROVED and not released."""
    amendment = dao.create_amendment(org["staff"], run["report_id"], reason)[0]
    _sign_and_submit(dao, org["staff"], run["interpretation_id"], amendment)
    dao.approve_report(second_approver(dao, org), amendment)
    conn.commit()
    return amendment


class TestAReleasedCorrectionReplacesTheOriginal:
    def test_the_original_stays_listed_as_replaced_and_points_at_the_corrected_version(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        before = _one(conn, "SELECT state, content_hash FROM reports WHERE org_id = %s AND id = %s", (org["org_id"], original["report_id"]))
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert "status" not in _listed(client, cookie)[str(original["report_id"])]

        amendment = _amend(dao, org, original, reason=AMENDMENT_REASON)
        conn.commit()

        listed = _listed(client, cookie)
        assert set(listed) == {str(original["report_id"]), str(amendment)}, "the original must stay in the list"
        item = listed[str(original["report_id"])]
        assert set(item) == REPLACED_KEYS, item
        assert item["status"] == "replaced"
        assert item["replaced_by_report_id"] == str(amendment)
        assert item["notice"] == PORTAL_REPORT_REPLACED_NOTICE
        assert item["replaced_at"] is not None
        assert "status" not in listed[str(amendment)], "the corrected version is the current, ordinary report"

        detail = _get(client, cookie, f"/portal/me/reports/{original['report_id']}")
        assert detail.status_code == 410, detail.text
        assert detail.json() == item
        assert _get(client, cookie, f"/portal/me/reports/{amendment}").status_code == 200

        # nothing of the correction's reason or the report's content reaches the patient
        for response in (_get(client, cookie, "/portal/me/reports"), detail):
            assert AMENDMENT_REASON not in response.text and "content_hash" not in response.text

        # the original is never deleted or altered
        after = _one(conn, "SELECT state, content_hash FROM reports WHERE org_id = %s AND id = %s", (org["org_id"], original["report_id"]))
        assert after == before

    def test_each_presentation_of_a_replaced_report_is_audited(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        _amend(dao, org, original)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        _listed(client, cookie)
        _get(client, cookie, f"/portal/me/reports/{original['report_id']}")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT resource_id, outcome, details FROM audit_log WHERE org_id = %s AND action = 'portal_replaced_report_read' ORDER BY log_id",
                (org["org_id"],),
            )
            rows = cur.fetchall()
        conn.rollback()
        assert [(r[0], r[1], r[2]["surface"]) for r in rows] == [
            (str(original["report_id"]), "denied", "list"),
            (str(original["report_id"]), "denied", "detail"),
        ]
        assert all(set(r[2]) == {"surface", "patient_id"} for r in rows)

    def test_a_second_correction_replaces_the_first_and_the_original_points_at_the_latest(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        first = _amend(dao, org, original)
        second = _amend(dao, org, original)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        listed = _listed(client, cookie)
        assert listed[str(original["report_id"])]["replaced_by_report_id"] == str(second)
        assert listed[str(first)]["status"] == "replaced"
        assert listed[str(first)]["replaced_by_report_id"] == str(second)
        assert "status" not in listed[str(second)]


class TestACorrectionNotYetReleased:
    def test_an_approved_unreleased_correction_marks_the_original_replaced_without_naming_it(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        amendment = _approved_amendment(dao, conn, org, original)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        listed = _listed(client, cookie)
        assert set(listed) == {str(original["report_id"])}, "an unreleased correction is never listed"
        item = listed[str(original["report_id"])]
        assert item["status"] == "replaced" and item["replaced_by_report_id"] is None
        assert item["notice"] == PORTAL_REPORT_REPLACED_PENDING_NOTICE
        response = _get(client, cookie, f"/portal/me/reports/{original['report_id']}")
        assert response.status_code == 410 and str(amendment) not in response.text
        assert (lambda r: (r.status_code, r.content))(_get(client, cookie, f"/portal/me/reports/{amendment}")) == THE_REFUSAL

    def test_a_draft_correction_replaces_nothing(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        _amend(dao, org, original, release=False)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert "status" not in _listed(client, cookie)[str(original["report_id"])]
        assert _get(client, cookie, f"/portal/me/reports/{original['report_id']}").status_code == 200


class TestPrecedenceAndIsolation:
    def test_withdrawal_outranks_replacement(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        _amend(dao, org, original)
        conn.commit()
        dao.retract_report(org["staff"], original["report_id"], "replaced-rule test: withdrawn as well", None)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _listed(client, cookie)[str(original["report_id"])]["status"] == "withdrawn"

    def test_another_patients_correction_does_not_touch_this_patients_report(self, client, dao, conn, world, vcf):
        org = world["a"]
        mine = _pipeline(dao, org, org["first_patient"], vcf, "released")
        theirs = _pipeline(dao, org, org["second_patient"], vcf, "released")
        _amend(dao, org, theirs)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert "status" not in _listed(client, cookie)[str(mine["report_id"])]

    def test_the_dao_item_is_recognised(self, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        amendment = _amend(dao, org, original)
        conn.commit()
        session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        item = dao.get_my_released_report(session, original["report_id"])
        assert portal_report_is_replaced(item) and item["replaced_by_report_id"] == amendment
        assert set(item) == {"status", "report_id", "released_at", "replaced_at", "replaced_by_report_id"}
        assert not portal_report_is_replaced(dao.get_my_released_report(session, amendment))


class TestTheSummaryComesFromTheCurrentVersion:
    def test_the_replaced_reports_summary_is_refused_and_the_corrected_versions_is_served(
        self, client, dao, conn, world, vcf, monkeypatch
    ):
        org = world["a"]
        original = _approved(dao, conn, org, vcf)
        _seal(dao, conn, org, original)
        _release(dao, conn, org, original)
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _get(client, cookie, _summary_url(original)).status_code == 200

        amendment = _amend(dao, org, original)
        conn.commit()
        refused = _get(client, cookie, _summary_url(original))
        assert (refused.status_code, refused.content) == THE_REFUSAL, "the replaced version's summary is still served"

        corrected = {"report_id": amendment}
        assert (lambda r: (r.status_code, r.content))(_get(client, cookie, _summary_url(corrected))) == THE_REFUSAL  # not sealed yet
        _seal(dao, conn, org, corrected)
        served = _get(client, cookie, _summary_url(corrected))
        assert served.status_code == 200 and served.json()["report_id"] == str(amendment)

    def test_an_unknown_id_is_still_the_one_refusal(self, client, dao, conn, world, vcf, monkeypatch):
        org = world["a"]
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        response = _get(client, cookie, f"/portal/me/reports/{uuid.uuid4()}")
        assert (response.status_code, response.content) == THE_REFUSAL
