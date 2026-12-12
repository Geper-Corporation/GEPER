# ruff: noqa: F811
"""Release to the patient, end to end, with the production fail-closed gate ON.

The pieces are each tested elsewhere (finalise, the release gate, the portal readers, the patient summary). This file proves they compose: a report
that is approved, finalised (signed artefacts stored and verified), has its patient summary sealed, and is released to the portal is what the
patient then sees over HTTP -- the report in their list, its order journey as complete, and (only with the deployment switch on) its summary -- and that
before release the patient sees none of it, and after a withdrawal none of it again.

The store is the in-memory double and the renderer a fake, as in test_stab_d07_final_artifact_gate.py: NOTHING here says anything about Amazon S3 or
the real renderer (the opt-in w6_emulated_release_real_renderer.py exercises those against an emulator). Synthetic data only.
"""

import pytest

from clinical.data_access import PATIENT_SUMMARY_ENV, FinalArtifactNotReadyError
from clinical.tests.second_approver import second_approver
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import _retract
from clinical.tests.test_patient_report_summary import _docs, _get, _refused, _summary_url
from clinical.tests.test_stab_rpt01_final_report import fake, memory_store  # noqa: F401  (fixtures)
from clinical.tests.test_w136_trends_retraction import (  # noqa: F401
    PATIENT_COOKIE,
    _pipeline,
    _portal_login,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)

pytestmark = pytest.mark.final_artifact_gate


def _prepare(dao, conn, org, vcf):
    ids = _pipeline(dao, org, org["first_patient"], vcf, "approved")
    conn.commit()
    _docs(dao, conn, org, ids)
    approver = second_approver(dao, org)
    dao.set_clinician_identity(org["staff"], approver.user_id, "Dr. Synthetic Approver", "REG-SYN-0001", "Synthetic Test Hospital")
    conn.commit()
    return ids, approver


def _reports(client, cookie):
    response = client.get("/portal/me/reports", cookies={PATIENT_COOKIE: cookie})
    assert response.status_code == 200, response.text
    return response.json()


class TestReleaseReachesThePatient:
    def test_the_whole_path_with_the_gate_on(self, client, dao, conn, world, vcf, fake, monkeypatch):
        org = world["a"]
        ids, approver = _prepare(dao, conn, org, vcf)
        rid = ids["report_id"]
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")

        # approved but not finalised: the gate refuses release and the patient sees nothing
        with pytest.raises(FinalArtifactNotReadyError):
            dao.release_report(approver, rid)
        assert _reports(client, cookie) == []

        # finalised and sealed, but not released: still nothing, and the sealed summary is not reachable
        record = dao.finalise_report(approver, rid)
        assert record["created"] is True
        dao.seal_patient_summary(approver, rid)
        conn.commit()
        assert _reports(client, cookie) == []
        assert _refused(_get(client, cookie, _summary_url(ids)))

        # released: the patient has the report, a finished order journey, and the summary
        dao.release_report(approver, rid)
        conn.commit()
        listed = _reports(client, cookie)
        assert [r["report_id"] for r in listed] == [str(rid)] and listed[0]["is_retracted"] is False
        assert _get(client, cookie, f"/portal/me/reports/{rid}").status_code == 200
        summary = _get(client, cookie, _summary_url(ids))
        assert summary.status_code == 200, summary.text
        assert summary.json()["items"] and summary.json()["report_id"] == str(rid)
        tests = client.get("/portal/me/tests", cookies={PATIENT_COOKIE: cookie})
        assert tests.status_code == 200
        mine = [t for t in tests.json() if t["order_id"] == str(ids["order_id"])]
        assert mine and mine[0]["progress"]["current_stage"] == "report" and mine[0]["progress"]["situation"] == "ready", mine

        # with the deployment switch off the same sealed, released report shows no summary
        monkeypatch.delenv(PATIENT_SUMMARY_ENV)
        assert _refused(_get(client, cookie, _summary_url(ids)))
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")

        # withdrawn: the report becomes the notice and the summary goes at once
        _retract(dao, conn, org, rid)
        after = _reports(client, cookie)
        assert after and after[0].get("status") == "withdrawn" and "order_id" not in after[0]
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_another_patient_sees_none_of_it(self, client, dao, conn, world, vcf, fake, monkeypatch):
        org = world["a"]
        ids, approver = _prepare(dao, conn, org, vcf)
        dao.finalise_report(approver, ids["report_id"])
        dao.seal_patient_summary(approver, ids["report_id"])
        dao.release_report(approver, ids["report_id"])
        conn.commit()
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")
        other = _portal_login(client, org["org_id"], "second@a.example")
        assert _reports(client, other) == []
        assert _refused(_get(client, other, _summary_url(ids)))
