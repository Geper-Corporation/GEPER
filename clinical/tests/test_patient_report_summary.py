# ruff: noqa: F811
"""Migration 0040 / option B1: the sealed plain-language patient summary of a released report.

Pinned: the text is a CLOSED set of fixed sentences (no gene, variant, classification or free text); a layer that is not clinically validated is
never shown with its derived state; only the Approver who signed seals it, once, after approval; sealing writes an audit row and shows nothing
to anyone by itself; the portal serves it only with the deployment switch ON (default OFF), only for the caller's own released, not withdrawn
report, only while the sealed hash still matches the approved report and the stored body is exactly what the template could have built; every
miss is the ONE anonymous refusal. Real database, real sessions, synthetic data.
"""

import json
import uuid

import pytest

from clinical import patient_summary as ps
from clinical.data_access import AuthorizationError, NotFoundError, PATIENT_SUMMARY_ENV
from clinical.tests.second_approver import second_approver
from clinical.tests.test_closure_data16_rpt19_withdrawn_reports import GENE, HGVS, CLASSIFICATION, _retract
from clinical.tests.test_genomic_result_storage import _layer_document
from clinical.tests.test_w136_trends_retraction import (  # noqa: F401
    PASSWORD,
    PATIENT_COOKIE,
    STAFF_COOKIE,
    THE_REFUSAL,
    _pipeline,
    _portal_login,
    _sign_and_submit,
    _staff_login,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)
from shared import genomic_result as gr

ON = "1"


@pytest.fixture(autouse=True)
def _switch_off_by_default(monkeypatch):
    monkeypatch.delenv(PATIENT_SUMMARY_ENV, raising=False)


# ─── the pure template ───────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestTheTemplate:
    def test_every_word_comes_from_the_closed_set(self):
        body = ps.build_summary([("small_variant", "positive", "technically_tested"), ("rna", "not_tested", "technically_tested")])
        assert set(body) == {"template_version", "items", "next_steps", "limits"}
        assert [i["analysis_type"] for i in body["items"]] == ["small_variant", "rna"]
        for item in body["items"]:
            assert set(item) == {"analysis_type", "title", "state", "text"}
            assert item["text"] == ps.STATE_TEXT[item["state"]] and item["title"] == ps.LAYER_TITLES[item["analysis_type"]]
        assert ps.is_well_formed(body)

    def test_a_layer_that_is_not_clinically_validated_is_never_shown_with_its_derived_state(self):
        # copy-number is research-use-only at 'technically_tested': a positive there must read "no conclusion", not "positive".
        body = ps.build_summary([("copy_number_variant", "positive", "technically_tested")])
        assert body["items"][0]["state"] == "unavailable"
        validated = ps.build_summary([("copy_number_variant", "positive", "clinically_validated")])
        assert validated["items"][0]["state"] == "positive"
        # the small-variant layer is the one existing reporting basis
        assert ps.build_summary([("small_variant", "negative", "technically_tested")])["items"][0]["state"] == "negative"

    def test_the_order_is_fixed_not_the_order_given(self):
        a = ps.build_summary([("rna", "negative", "x"), ("small_variant", "negative", "x")])
        b = ps.build_summary([("small_variant", "negative", "x"), ("rna", "negative", "x")])
        assert a == b and ps.body_digest(a) == ps.body_digest(b)

    def test_nothing_is_guessed(self):
        with pytest.raises(ValueError):
            ps.build_summary([])
        with pytest.raises(ValueError):
            ps.build_summary([("nonsense", "positive", "x")])
        with pytest.raises(ValueError):
            ps.build_summary([("rna", "negative", "x"), ("rna", "positive", "x")])
        # an unknown state is withheld, never passed through
        assert ps.build_summary([("small_variant", "weird", "x")])["items"][0]["state"] == "unavailable"

    def test_a_tampered_body_is_not_well_formed(self):
        body = ps.build_summary([("small_variant", "negative", "x")])
        for mutate in (
            lambda b: b["items"][0].update(text="You definitely have a condition."),
            lambda b: b["items"][0].update(extra="gene BRCA1"),
            lambda b: b.update(extra="x"),
            lambda b: b.update(next_steps="Start treatment now."),
            lambda b: b["items"][0].update(state="positive"),
            lambda b: b.update(items=[]),
        ):
            bad = json.loads(json.dumps(body))
            mutate(bad)
            assert not ps.is_well_formed(bad)

    def test_no_sentence_names_a_gene_or_gives_advice(self):
        from geper.report.bij_explainer import FORBIDDEN_PHRASES

        everything = " ".join(list(ps.STATE_TEXT.values()) + list(ps.LAYER_TITLES.values()) + [ps.NEXT_STEPS, ps.LIMITS]).lower()
        assert [p for p in FORBIDDEN_PHRASES if p in everything] == []


# ─── a released report with result documents ─────────────────────────────────────────────────────────────────────────────────────


def _docs(dao, conn, org, ids, states=(("small_variant", "negative"),)):
    row = _one(conn, "SELECT v.sequencing_run_id FROM interpretations i JOIN vcfs v ON v.org_id = i.org_id AND v.id = i.vcf_id "
               "WHERE i.org_id = %s AND i.id = %s", (org["org_id"], ids["interpretation_id"]))
    sample = str(ids["sample_id"])
    docs = []
    for layer, state in states:
        if state == "not_tested":
            docs.append(gr.not_tested_document(layer, sample_id=sample, run_id="geper-run-1", reason="not ordered",
                                               validation_status={"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED}))
        else:
            docs.append(_layer_document(layer, sample))  # the builder derives the state; these synthetic documents are all negative
    dao.record_genomic_result_documents(dao._create_system_session(org["org_id"]), row[0], docs)
    conn.commit()


def _one(conn, sql, params=()):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(sql, params)
        r = cur.fetchone()
    conn.rollback()
    return r


def _approved(dao, conn, org, vcf, patient="first_patient", states=(("small_variant", "negative"),)):
    # The layer documents arrive BEFORE sign-off, as in the real flow: the summary describes the documents live at approval
    # (QA round 1), so documents recorded afterwards are not part of the signed report or of its summary.
    ids = _pipeline(dao, org, org[patient], vcf, "draft")
    conn.commit()
    _docs(dao, conn, org, ids, states)
    _sign_and_submit(dao, org["staff"], ids["interpretation_id"], ids["report_id"])
    dao.approve_report(second_approver(dao, org), ids["report_id"])
    conn.commit()
    return ids


def _release(dao, conn, org, ids):
    from clinical.data_access import PORTAL_RELEASE_CONSUMER

    dao._release_report(org["staff"], ids["report_id"], consumer=PORTAL_RELEASE_CONSUMER, actor_id=org["staff"].user_id)
    conn.commit()


def _seal(dao, conn, org, ids):
    out = dao.seal_patient_summary(second_approver(dao, org), ids["report_id"])
    conn.commit()
    return out


def _summary_url(ids):
    return f"/portal/me/reports/{ids['report_id']}/summary"


def _get(client, cookie, path):
    return client.get(path, cookies={PATIENT_COOKIE: cookie} if cookie else {})


def _refused(response):
    return (response.status_code, response.content) == THE_REFUSAL


class TestSealing:
    def test_the_signing_approver_seals_once_and_it_is_audited(self, dao, conn, world, vcf):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf)
        out = _seal(dao, conn, org, ids)
        assert out["sealed"] and out["template_version"] == ps.TEMPLATE_VERSION and ps.is_well_formed(out["body"])
        stored = _one(conn, "SELECT body_sha256, report_content_hash FROM patient_report_summaries WHERE report_id = %s", (ids["report_id"],))
        reports_hash = _one(conn, "SELECT content_hash FROM reports WHERE id = %s", (ids["report_id"],))[0]
        assert stored == (out["body_sha256"], reports_hash)
        audit = _one(conn, "SELECT count(*) FROM audit_log WHERE action = 'patient_summary_sealed' AND outcome = 'success' AND resource_id = %s", (str(ids["report_id"]),))
        assert audit == (1,)
        with pytest.raises(ValueError, match="already sealed"):
            dao.seal_patient_summary(second_approver(dao, org), ids["report_id"])

    def test_only_the_approver_who_signed_may_seal_and_only_after_approval(self, dao, conn, world, vcf):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf)
        with pytest.raises((AuthorizationError, ValueError)):
            dao.seal_patient_summary(org["staff"], ids["report_id"])  # not an Approver / not the signer
        draft = _pipeline(dao, org, org["second_patient"], vcf, "draft")
        conn.commit()
        _docs(dao, conn, org, draft)
        with pytest.raises(ValueError, match="state"):
            dao.seal_patient_summary(second_approver(dao, org), draft["report_id"])
        assert _one(conn, "SELECT count(*) FROM patient_report_summaries") == (0,)

    def test_a_report_with_no_result_document_seals_nothing(self, dao, conn, world, vcf):
        org = world["a"]
        ids = _pipeline(dao, org, org["first_patient"], vcf, "approved")
        conn.commit()
        with pytest.raises(ValueError, match="no result document"):
            dao.seal_patient_summary(second_approver(dao, org), ids["report_id"])
        assert _one(conn, "SELECT count(*) FROM patient_report_summaries") == (0,)

    def test_the_preview_writes_nothing_and_is_the_text_that_is_sealed(self, dao, conn, world, vcf):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf)
        approver = second_approver(dao, org)
        preview = dao.get_report_patient_summary(approver, ids["report_id"])
        conn.commit()
        assert preview["sealed"] is False and _one(conn, "SELECT count(*) FROM patient_report_summaries") == (0,)
        sealed = _seal(dao, conn, org, ids)
        assert sealed["body"] == preview["body"] and sealed["body_sha256"] == preview["body_sha256"]
        assert dao.get_report_patient_summary(approver, ids["report_id"])["sealed"] is True

    def test_another_organisation_cannot_seal_or_read_it(self, dao, conn, world, vcf):
        org, other = world["a"], world["b"]
        ids = _approved(dao, conn, org, vcf)
        with pytest.raises(NotFoundError):
            dao.seal_patient_summary(second_approver(dao, other), ids["report_id"])
        with pytest.raises(NotFoundError):
            dao.get_report_patient_summary(second_approver(dao, other), ids["report_id"])

    def test_the_stored_row_cannot_be_updated_or_deleted_by_the_application_roles(self, conn):
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.role_table_grants WHERE table_name = 'patient_report_summaries' "
                "AND grantee IN ('clinical_web','clinical_worker','clinical_retention','clinical_auth') AND privilege_type IN ('UPDATE','DELETE','TRUNCATE')"
            )
            assert cur.fetchone()[0] == 0
        conn.rollback()


class TestThePortal:
    def _ready(self, dao, conn, world, vcf, monkeypatch, *, switch=True, seal=True, release=True):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf)
        if seal:
            _seal(dao, conn, org, ids)
        if release:
            _release(dao, conn, org, ids)
        if switch:
            monkeypatch.setenv(PATIENT_SUMMARY_ENV, ON)
        return org, ids

    def test_the_switch_is_off_by_default_even_for_a_sealed_released_report(self, client, dao, conn, world, vcf):
        org, ids = self._ready(dao, conn, world, vcf, None, switch=False)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _summary_url(ids)))

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "enabled"])
    def test_only_an_explicit_on_value_turns_it_on(self, client, dao, conn, world, vcf, monkeypatch, value):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch, switch=False)
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, value)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_with_the_switch_on_the_patient_gets_exactly_the_sealed_text(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        response = _get(client, cookie, _summary_url(ids))
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"report_id", "released_at", "template_version", "items", "next_steps", "limits"}
        assert body["report_id"] == str(ids["report_id"]) and body["template_version"] == ps.TEMPLATE_VERSION
        assert body["items"] == [
            {"analysis_type": "small_variant", "title": ps.LAYER_TITLES["small_variant"], "state": "negative", "text": ps.STATE_TEXT["negative"]}
        ]
        assert body["next_steps"] == ps.NEXT_STEPS and body["limits"] == ps.LIMITS
        for forbidden in (GENE, HGVS, CLASSIFICATION, "content_hash", "approver", "sha256"):
            assert forbidden.lower() not in response.text.lower()
        audit = _one(conn, "SELECT count(*) FROM audit_log WHERE action = 'portal_report_summary_read' AND outcome = 'success'")
        assert audit == (1,)

    def test_unsealed_unreleased_and_unauthenticated_all_get_the_one_refusal(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch, seal=False)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _summary_url(ids)))  # released, never sealed
        assert _refused(_get(client, None, _summary_url(ids)))  # no cookie
        assert _refused(_get(client, cookie, "/portal/me/reports/not-a-uuid/summary"))
        assert _refused(_get(client, cookie, f"/portal/me/reports/{uuid.uuid4()}/summary"))
        staff = _staff_login(client, org["org_id"], "admin@a.example")
        assert _refused(client.get(_summary_url(ids), cookies={STAFF_COOKIE: staff}))

    def test_sealed_but_not_released_is_refused(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch, release=False)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_another_patients_report_is_the_same_refusal(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        other = _portal_login(client, org["org_id"], "second@a.example")
        assert _refused(_get(client, other, _summary_url(ids)))

    def test_a_withdrawn_report_loses_its_summary_at_once(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _get(client, cookie, _summary_url(ids)).status_code == 200
        _retract(dao, conn, org, ids["report_id"])
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_a_summary_that_no_longer_matches_the_approved_report_is_not_served(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _get(client, cookie, _summary_url(ids)).status_code == 200
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("UPDATE patient_report_summaries SET report_content_hash = %s WHERE report_id = %s", ("0" * 64, ids["report_id"]))
        conn.commit()
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_a_stored_body_that_is_not_what_the_template_builds_is_not_served(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE patient_report_summaries SET body = jsonb_set(body, '{next_steps}', '\"Start treatment now.\"') WHERE report_id = %s",
                (ids["report_id"],),
            )
        conn.commit()
        assert _refused(_get(client, cookie, _summary_url(ids)))

    def test_a_layer_without_clinical_validation_reaches_the_patient_as_no_conclusion(self, client, dao, conn, world, vcf, monkeypatch):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf, states=(("copy_number_variant", "negative"), ("small_variant", "negative")))
        _seal(dao, conn, org, ids)
        _release(dao, conn, org, ids)
        monkeypatch.setenv(PATIENT_SUMMARY_ENV, ON)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        items = {i["analysis_type"]: i for i in _get(client, cookie, _summary_url(ids)).json()["items"]}
        # a derived NEGATIVE in a layer that is not clinically validated must not read as a negative to the patient
        assert items["copy_number_variant"]["state"] == "unavailable" and items["small_variant"]["state"] == "negative"


class TestStaffRoutes:
    def test_the_approver_previews_and_seals_over_http_and_others_are_refused(self, client, dao, conn, world, vcf):
        org = world["a"]
        ids = _approved(dao, conn, org, vcf)
        second_approver(dao, org)
        cookie = _staff_login(client, org["org_id"], f"second-approver@{org['org_id']}.example")
        url = f"/review/reports/{ids['report_id']}/patient-summary"
        preview = client.get(url, cookies={STAFF_COOKIE: cookie})
        assert preview.status_code == 200 and preview.json()["sealed"] is False
        sealed = client.post(url, cookies={STAFF_COOKIE: cookie})
        assert sealed.status_code == 201 and sealed.json()["body"] == preview.json()["body"]
        assert client.post(url, cookies={STAFF_COOKIE: cookie}).status_code == 400
        assert client.get(url).status_code in (401, 403)


# ─── the patient's downloadable report: the same sealed summary, laid out as a PDF ───────────────────────────────────────────────


def _document_url(ids):
    return f"/portal/me/reports/{ids['report_id']}/document"


class TestTheDownloadablePdf:
    _ready = TestThePortal._ready

    def test_the_pdf_lays_out_only_the_sealed_sentences(self):
        from clinical import patient_summary_pdf as pdf
        from datetime import datetime, timezone

        body = ps.build_summary([("small_variant", "negative", "technically_tested")])
        data = pdf.render(body, datetime(2026, 12, 1, tzinfo=timezone.utc))
        assert data.startswith(b"%PDF")
        assert pdf.file_name(datetime(2026, 12, 1, tzinfo=timezone.utc)) == "genetic-report-summary-2026-12-01.pdf"
        assert pdf.render(body, datetime(2026, 12, 1, tzinfo=timezone.utc)) == data  # the same summary is the same file

    def test_with_the_switch_on_the_patient_downloads_a_pdf_of_the_sealed_summary(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        response = _get(client, cookie, _document_url(ids))
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith('attachment; filename="genetic-report-summary-')
        assert response.headers["cache-control"] == "no-store"
        assert response.content.startswith(b"%PDF")
        for forbidden in (GENE, HGVS, CLASSIFICATION):
            assert forbidden.encode() not in response.content
        audit = _one(conn, "SELECT count(*) FROM audit_log WHERE action = 'portal_report_summary_read' AND outcome = 'success'")
        assert audit == (1,)

    def test_every_miss_is_the_one_refusal(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch, seal=False)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _document_url(ids)))  # released, never sealed
        assert _refused(_get(client, None, _document_url(ids)))
        assert _refused(_get(client, cookie, "/portal/me/reports/not-a-uuid/document"))
        assert _refused(_get(client, cookie, f"/portal/me/reports/{uuid.uuid4()}/document"))
        other = _portal_login(client, org["org_id"], "second@a.example")
        assert _refused(_get(client, other, _document_url(ids)))

    def test_switch_off_is_refused(self, client, dao, conn, world, vcf):
        org, ids = self._ready(dao, conn, world, vcf, None, switch=False)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _refused(_get(client, cookie, _document_url(ids)))

    def test_a_withdrawn_report_loses_its_pdf_at_once(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert _get(client, cookie, _document_url(ids)).status_code == 200
        _retract(dao, conn, org, ids["report_id"])
        assert _refused(_get(client, cookie, _document_url(ids)))


class TestAWithdrawnReportsTest:
    _ready = TestThePortal._ready

    def test_the_test_says_its_report_was_withdrawn_not_in_progress(self, client, dao, conn, world, vcf, monkeypatch):
        org, ids = self._ready(dao, conn, world, vcf, monkeypatch)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        before = [o for o in _get(client, cookie, "/portal/me/tests").json() if o["order_id"] == str(ids["order_id"])][0]
        assert before["report_withdrawn"] is False and before["progress"]["situation"] == "ready"
        _retract(dao, conn, org, ids["report_id"])
        after = [o for o in _get(client, cookie, "/portal/me/tests").json() if o["order_id"] == str(ids["order_id"])][0]
        assert after["report_withdrawn"] is True and after["progress"]["situation"] == "withdrawn"
