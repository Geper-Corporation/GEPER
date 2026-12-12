# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""Staff UI route 3 (PENDING SIGN-OFF REVIEW before real use): GET /review/reports/{report_id}/document returns the stored document
and the claims on the report with the two values a sign-off returns (`document_sha256`, `claims_digest`), and an approval that
sends `claims_digest` is refused with 409 `review_changed` when the claims changed after the signer read them.

Real database, real HTTP app, the real writers for every state."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import uuid

import pytest

from clinical.data_access import AuthorizationError, ClaimsDigestRequiredError, GenomeConsentWithheldError, ReviewChangedError
from clinical.report_binding import binding_canonical, binding_document, claims_canonical, claims_digest
from clinical.tests.second_approver import second_approver
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    STAFF_COOKIE,
    T0,
    _staff_login,
    clinical_dsn,
    client,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
_counter = iter(range(1, 100_000))

DOCUMENT = {
    "assembly": "GRCh38",
    "run_complete": True,
    "geper_version": "1.0.0",
    "generated_at": "2026-09-01T00:00:00+00:00",
    "input_vcf": "/srv/report-document/sample.vcf",
    "variants": [
        {
            "variant": {"chrom": "chr17", "pos": 7674220, "ref": "A", "alt": "T", "variant_type": "SNV", "gene": "TP53"},
            "acmg": {"classification": "Uncertain significance"},
            "gene": "TP53",
        }
    ],
}


def _under_review(dao, org, tmp_path):
    """One order driven to a report under review through the real writers; returns (consent_id, report_id, interpretation_id)."""
    staff = org["staff"]
    consent_id = dao.record_consent(staff, org["first_patient"], "testing")
    order_id = dao.create_order(
        staff,
        patient_id=org["first_patient"],
        test_id=org["test_id"],
        required_scope="testing",
        consent_id=consent_id,
        priority="routine",
        clinical_indication="report-document fixture",
    )
    dao.place_order(staff, order_id)
    sample_id = dao.receive_sample(staff, order_id, "blood")
    dao.record_qc(staff, sample_id, "passed")
    path = tmp_path / f"run{next(_counter)}.vcf"
    path.write_text(f"##fileformat=VCFv4.2\n#CHROM\tPOS\nchr1\t{next(_counter)}\n", encoding="utf-8")
    result = dao.record_pipeline_result(
        dao._create_system_session(org["org_id"]), sample_id, str(path), hashlib.sha256(path.read_bytes()).hexdigest(), DOCUMENT
    )
    dao.record_sole_signatory_claim(staff, interpretation_id=result.interpretation_id, report_id=result.report_id, reason="prepared")
    dao.submit_for_review(staff, result.report_id)
    return consent_id, result.report_id, result.interpretation_id


def _user(dao, conn, org, email, roles):
    user_id = dao.create_user(org["org_id"], email, PASSWORD)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                (user_id, org["org_id"], role, user_id, T0, "test: report document" if role == "Approver" else None),
            )
    conn.commit()
    return dao.login(email, org["org_id"], PASSWORD)


def _state(conn, report_id):
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM reports WHERE id = %s", (report_id,))
        (state,) = cur.fetchone()
    conn.commit()
    return state


class TestTheDocumentRead:
    def test_it_returns_the_stored_document_and_claims_with_the_hashes_approval_checks(self, dao, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        doc = dao.read_report_document(approver, report_id)
        assert doc["report_id"] == report_id and doc["state"] == "under_review"
        assert json.loads(doc["document_canonical"]) == binding_document(DOCUMENT)
        assert doc["document_canonical"] == binding_canonical(DOCUMENT)
        # the SAME hash approval verifies (RPT-01)
        assert doc["document_sha256"] == dao.get_report_document_sha256(approver, report_id)
        (claim,) = doc["claims"]
        assert claim["actor_id"] == str(org["staff"].user_id) and claim["reason"] == "prepared" and claim["tombstoned"] is False
        assert doc["claims_canonical"] == claims_canonical(doc["claims"])
        assert doc["claims_digest"] == hashlib.sha256(doc["claims_canonical"].encode("utf-8")).hexdigest() == claims_digest(doc["claims"])
        assert doc["prepared_by_me"] is False
        assert dao.read_report_document(org["staff"], report_id)["prepared_by_me"] is True  # created it and claimed on it

    def test_roles(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        for i, role in enumerate(("Interpreter", "Approver")):
            assert dao.read_report_document(_user(dao, conn, org, f"yes{i}@a.example", [role]), report_id) is not None
        for i, role in enumerate(("Auditor", "Administrator", "Orderer", "Lab technician", "Legal and Privacy")):
            with pytest.raises(AuthorizationError):
                dao.read_report_document(_user(dao, conn, org, f"no{i}@a.example", [role]), report_id)

    def test_unknown_and_foreign_reports_are_none(self, dao, world, tmp_path):
        a, b = world["a"], world["b"]
        _, report_id, _ = _under_review(dao, a, tmp_path)
        assert dao.read_report_document(b["staff"], report_id) is None
        assert dao.read_report_document(a["staff"], uuid.uuid4()) is None

    def test_a_withdrawn_consent_withholds_the_document(self, dao, world, tmp_path):
        org = world["a"]
        consent_id, report_id, _ = _under_review(dao, org, tmp_path)
        dao.withdraw_consent(org["staff"], consent_id)
        with pytest.raises(GenomeConsentWithheldError):
            dao.read_report_document(org["staff"], report_id)


class TestTheClaimsDigestOnApproval:
    def test_the_digest_read_is_accepted(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        doc = dao.read_report_document(approver, report_id)
        dao.approve_report(approver, report_id, document_sha256=doc["document_sha256"], claims_digest=doc["claims_digest"])
        assert _state(conn, report_id) == "approved"

    def test_a_claim_recorded_after_the_read_refuses_the_approval_and_writes_nothing(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, interp = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        doc = dao.read_report_document(approver, report_id)
        colleague = _user(dao, conn, org, "colleague@a.example", ["Interpreter"])
        dao.record_sole_signatory_claim(colleague, interpretation_id=interp, report_id=report_id, reason="a second look")
        with pytest.raises(ReviewChangedError):
            dao.approve_report(approver, report_id, document_sha256=doc["document_sha256"], claims_digest=doc["claims_digest"])
        assert _state(conn, report_id) == "under_review"
        fresh = dao.read_report_document(approver, report_id)
        assert fresh["claims_digest"] != doc["claims_digest"] and len(fresh["claims"]) == 2
        dao.approve_report(approver, report_id, document_sha256=fresh["document_sha256"], claims_digest=fresh["claims_digest"])
        assert _state(conn, report_id) == "approved"

    @pytest.mark.parametrize("digest", ["0" * 64, "not a digest", ""])
    def test_a_wrong_digest_is_refused(self, dao, conn, world, tmp_path, digest):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        sha = dao.read_report_document(approver, report_id)["document_sha256"]
        with pytest.raises(ReviewChangedError):
            dao.approve_report(approver, report_id, document_sha256=sha, claims_digest=digest)
        assert _state(conn, report_id) == "under_review"

    def test_no_digest_approves_exactly_as_before(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        dao.approve_report(approver, report_id, document_sha256=dao.get_report_document_sha256(approver, report_id))
        assert _state(conn, report_id) == "approved"


    def test_a_caller_that_requires_the_digest_is_refused_without_one(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        approver = second_approver(dao, org)
        sha = dao.get_report_document_sha256(approver, report_id)
        with pytest.raises(ClaimsDigestRequiredError):
            dao.approve_report(approver, report_id, document_sha256=sha, require_claims_digest=True)
        assert _state(conn, report_id) == "under_review"


class TestOverHttp:
    def test_read_then_approve_and_the_review_changed_refusal(self, client, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, interp = _under_review(dao, org, tmp_path)
        second_approver(dao, org)
        cookie = _staff_login(client, org["org_id"], f"second-approver@{org['org_id']}.example")
        response = client.get(f"/review/reports/{report_id}/document", cookies={STAFF_COOKIE: cookie})
        assert response.status_code == 200, response.text
        doc = response.json()
        assert doc["prepared_by_me"] is False and len(doc["claims"]) == 1
        colleague = _user(dao, conn, org, "colleague2@a.example", ["Interpreter"])
        dao.record_sole_signatory_claim(colleague, interpretation_id=interp, report_id=report_id, reason="later")
        stale = client.post(
            f"/review/reports/{report_id}/approval",
            json={"document_sha256": doc["document_sha256"], "claims_digest": doc["claims_digest"]},
            cookies={STAFF_COOKIE: cookie},
        )
        assert stale.status_code == 409 and stale.json()["code"] == "review_changed"
        assert _state(conn, report_id) == "under_review"
        doc = client.get(f"/review/reports/{report_id}/document", cookies={STAFF_COOKIE: cookie}).json()
        ok = client.post(
            f"/review/reports/{report_id}/approval",
            json={"document_sha256": doc["document_sha256"], "claims_digest": doc["claims_digest"]},
            cookies={STAFF_COOKIE: cookie},
        )
        assert ok.status_code == 204, ok.text

    def test_an_approval_without_the_digest_is_refused_after_the_role_gate(self, client, dao, conn, world, tmp_path):
        org = world["a"]
        _, report_id, _ = _under_review(dao, org, tmp_path)
        second_approver(dao, org)
        cookie = _staff_login(client, org["org_id"], f"second-approver@{org['org_id']}.example")
        doc = client.get(f"/review/reports/{report_id}/document", cookies={STAFF_COOKIE: cookie}).json()
        missing = client.post(
            f"/review/reports/{report_id}/approval", json={"document_sha256": doc["document_sha256"]}, cookies={STAFF_COOKIE: cookie}
        )
        assert missing.status_code == 400 and "claims_digest" in missing.json()["detail"]
        assert _state(conn, report_id) == "under_review"
        # someone without the Approver role is refused by the gate first (403), digest or not
        interpreter = _staff_login(client, org["org_id"], org["staff_email"])
        gated = client.post(
            f"/review/reports/{report_id}/approval", json={"document_sha256": doc["document_sha256"]}, cookies={STAFF_COOKIE: interpreter}
        )
        assert gated.status_code == 403
        assert _state(conn, report_id) == "under_review"

    def test_refusals(self, client, dao, world, tmp_path):
        a, b = world["a"], world["b"]
        consent_id, report_id, _ = _under_review(dao, a, tmp_path)
        cookie_b = _staff_login(client, b["org_id"], b["staff_email"])
        foreign = client.get(f"/review/reports/{report_id}/document", cookies={STAFF_COOKIE: cookie_b})
        invented = client.get(f"/review/reports/{uuid.uuid4()}/document", cookies={STAFF_COOKIE: cookie_b})
        assert foreign.status_code == invented.status_code == 404 and foreign.content == invented.content
        assert client.get(f"/review/reports/{report_id}/document").status_code == 401
        dao.withdraw_consent(a["staff"], consent_id)
        cookie_a = _staff_login(client, a["org_id"], a["staff_email"])
        withheld = client.get(f"/review/reports/{report_id}/document", cookies={STAFF_COOKIE: cookie_a})
        assert withheld.status_code == 403 and "Consent" in withheld.json()["detail"]


def test_the_sign_off_tool_copy_gives_the_same_answers():
    spec = importlib.util.spec_from_file_location("tool_report_binding_r3", ROOT / "geper" / "review" / "report_binding.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    claims = [
        {"claim_id": "1", "claim_type": "accept", "reason": "é ok", "timestamp": "2026-09-01T00:00:00+00:00", "evidence_json": None},
        {"claim_id": "2", "claim_type": "disagree", "reason": "x", "evidence_json": {"b": [1.5, None], "a": 2}},
    ]
    for value in (claims, [], claims[:1]):
        assert tool.claims_canonical(value) == claims_canonical(value)
        assert tool.claims_digest(value) == claims_digest(value)
    for document in (DOCUMENT, {}, {"variants": []}):
        assert tool.binding_canonical(document) == binding_canonical(document)
