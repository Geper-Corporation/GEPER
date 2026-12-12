# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""Staff UI route 4 (migration 0046): a lab asks for a QC-passed sample's VCF to be analysed by the Bij AI service.

The data layer (who may ask, what is refused and with which code, the one-active-request rule), the worker side the sender
uses (claim with the order and consent re-checked, outcomes, attempts running out), and the three /lab routes over real HTTP.
Real database. SYNTHETIC DATA ONLY: nothing here, or in the sender, is for real patient data until the DPDP decision on where
the Bij AI service runs is recorded. The direct UPDATEs below are ARRANGEMENT of time and attempt counts (the subject is the
claim that reads them), never a shortcut past a writer under test."""

from __future__ import annotations

import uuid

import pytest

from clinical.data_access import (
    ANALYSIS_REQUEST_BACKOFF_SECONDS,
    ANALYSIS_REQUEST_MAX_ATTEMPTS,
    AnalysisRequestRefusedError,
    AuthorizationError,
    NotFoundError,
)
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

VCF = "/srv/synthetic/run-001/sample.vcf.gz"


def _sample(dao, org, qc="passed", patient_id=None):
    """One synthetic order with a received sample, through the real writers. Returns (order_id, sample_id, consent_id)."""
    staff = org["staff"]
    consent_id = dao.record_consent(staff, patient_id or org["first_patient"], "testing")
    order_id = dao.create_order(
        staff,
        patient_id=patient_id or org["first_patient"],
        test_id=org["test_id"],
        required_scope="testing",
        consent_id=consent_id,
        priority="routine",
        clinical_indication="analysis-request fixture (synthetic)",
    )
    dao.place_order(staff, order_id)
    sample_id = dao.receive_sample(staff, order_id, "blood")
    if qc:
        dao.record_qc(staff, sample_id, qc)
    return order_id, sample_id, consent_id


def _user(dao, conn, org, email, roles):
    user_id = dao.create_user(org["org_id"], email, PASSWORD)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                (user_id, org["org_id"], role, user_id, T0, "test: analysis requests" if role == "Approver" else None),
            )
    conn.commit()
    return dao.login(email, org["org_id"], PASSWORD)


def _ask(dao, session, sample_id, vcf_path=VCF, assembly="GRCh38", sample_ref="SYNTH-001"):
    return dao.create_analysis_request(session, sample_id, vcf_path, assembly, sample_ref)


def _refused(code, call):
    with pytest.raises(AnalysisRequestRefusedError) as caught:
        call()
    assert caught.value.code == code, caught.value.code


def _make_due(conn, request_id):
    with conn.cursor() as cur:
        cur.execute("UPDATE analysis_requests SET next_attempt_at = now() - interval '1 second' WHERE request_id = %s", (request_id,))
    conn.commit()


def _row(conn, request_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, attempts, last_error_code, submission_id, interpretation_id FROM analysis_requests WHERE request_id = %s",
            (request_id,),
        )
        return cur.fetchone()


def _system(dao, org):
    return dao._create_system_session(org["org_id"])


# ─── the data layer ──────────────────────────────────────────────────────────


class TestCreate:
    def test_a_qc_passed_sample_is_queued_and_audited(self, dao, conn, world):
        org = world["a"]
        order_id, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        assert made["status"] == "queued" and made["attempts"] == 0
        assert made["sample_id"] == sample_id and made["order_id"] == order_id
        assert made["requested_by"] == org["staff"].user_id
        assert made["vcf_path"] == VCF and made["assembly"] == "GRCh38" and made["sample_ref"] == "SYNTH-001"
        assert made["submission_id"] is None and made["interpretation_id"] is None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM audit_log WHERE org_id = %s AND action = 'analysis_requested' AND resource_id = %s",
                (org["org_id"], str(sample_id)),
            )
            assert cur.fetchone()[0] == 1

    def test_a_sample_whose_qc_has_not_passed_is_refused(self, dao, world):
        org = world["a"]
        _, pending, _ = _sample(dao, org, qc=None)
        _refused("sample_not_qc_passed", lambda: _ask(dao, org["staff"], pending))
        _, failed, _ = _sample(dao, org, qc="failed")
        _refused("sample_not_qc_passed", lambda: _ask(dao, org["staff"], failed))

    def test_a_cancelled_order_is_refused(self, dao, world):
        org = world["a"]
        order_id, sample_id, _ = _sample(dao, org)
        dao.cancel_order(org["staff"], order_id)
        _refused("order_not_active", lambda: _ask(dao, org["staff"], sample_id))

    def test_a_withdrawn_consent_is_refused(self, dao, world):
        org = world["a"]
        _, sample_id, consent_id = _sample(dao, org)
        dao.withdraw_consent(org["staff"], consent_id)
        _refused("consent_not_active", lambda: _ask(dao, org["staff"], sample_id))

    @pytest.mark.parametrize(
        "path",
        ["relative/sample.vcf", "/srv/../etc/passwd", "/srv/synthetic/..", "/srv/line\nbreak.vcf", "/" + "a" * 1024, "", None, 7],
    )
    def test_a_vcf_path_of_the_wrong_shape_is_refused(self, dao, world, path):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        _refused("vcf_path_refused", lambda: _ask(dao, org["staff"], sample_id, vcf_path=path))

    def test_the_assembly_and_sample_name_are_checked(self, dao, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        _refused("assembly_refused", lambda: _ask(dao, org["staff"], sample_id, assembly="hg19"))
        _refused("sample_ref_refused", lambda: _ask(dao, org["staff"], sample_id, sample_ref="  "))
        _refused("sample_ref_refused", lambda: _ask(dao, org["staff"], sample_id, sample_ref="x" * 257))

    def test_one_active_request_per_sample_and_a_new_one_after_it_ends(self, dao, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        first = _ask(dao, org["staff"], sample_id)
        _refused("analysis_already_active", lambda: _ask(dao, org["staff"], sample_id))
        assert dao.record_analysis_request_outcome(_system(dao, org), first["request_id"], "failed", error_code="vcf_path_invalid")
        second = _ask(dao, org["staff"], sample_id)
        assert second["request_id"] != first["request_id"]

    def test_an_unknown_or_another_organisations_sample_is_not_found(self, dao, world):
        _, other_sample, _ = _sample(dao, world["b"])
        with pytest.raises(NotFoundError):
            _ask(dao, world["a"]["staff"], other_sample)
        with pytest.raises(NotFoundError):
            _ask(dao, world["a"]["staff"], uuid.uuid4())


class TestWhoMay:
    def test_lab_technician_and_interpreter_may_ask_others_may_not(self, dao, conn, world):
        org = world["a"]
        for i, role in enumerate(("Lab technician", "Interpreter")):
            _, sample_id, _ = _sample(dao, org)
            _ask(dao, _user(dao, conn, org, f"ask{i}@a.example", [role]), sample_id)
        _, sample_id, _ = _sample(dao, org)
        for i, role in enumerate(("Orderer", "Approver", "Auditor", "Administrator")):
            with pytest.raises(AuthorizationError):
                _ask(dao, _user(dao, conn, org, f"no{i}@a.example", [role]), sample_id)

    def test_readers(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        for i, role in enumerate(("Lab technician", "Interpreter", "Approver", "Auditor")):
            reader = _user(dao, conn, org, f"read{i}@a.example", [role])
            assert dao.read_analysis_request(reader, made["request_id"])["request_id"] == made["request_id"]
            assert [r["request_id"] for r in dao.list_sample_analysis_requests(reader, sample_id)] == [made["request_id"]]
        for i, role in enumerate(("Orderer", "Administrator")):
            reader = _user(dao, conn, org, f"noread{i}@a.example", [role])
            with pytest.raises(AuthorizationError):
                dao.read_analysis_request(reader, made["request_id"])
            with pytest.raises(AuthorizationError):
                dao.list_sample_analysis_requests(reader, sample_id)

    def test_another_organisation_reads_nothing(self, dao, world):
        _, sample_id, _ = _sample(dao, world["a"])
        made = _ask(dao, world["a"]["staff"], sample_id)
        assert dao.read_analysis_request(world["b"]["staff"], made["request_id"]) is None
        assert dao.list_sample_analysis_requests(world["b"]["staff"], sample_id) is None

    def test_the_worker_methods_refuse_a_person(self, dao, world):
        staff = world["a"]["staff"]
        with pytest.raises(AuthorizationError):
            dao.claim_due_analysis_requests(staff)
        with pytest.raises(AuthorizationError):
            dao.list_dispatched_analysis_requests(staff)
        with pytest.raises(AuthorizationError):
            dao.record_analysis_request_outcome(staff, uuid.uuid4(), "failed", error_code="qc_failed")


# ─── the worker side ─────────────────────────────────────────────────────────


class TestClaim:
    def test_a_due_request_is_claimed_once_with_what_the_service_needs(self, dao, conn, world):
        org = world["a"]
        order_id, sample_id, consent_id = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        due = dao.claim_due_analysis_requests(system)
        assert len(due) == 1
        claimed = due[0]
        assert claimed["request_id"] == made["request_id"] and claimed["attempt"] == 1
        assert claimed["order_id"] == order_id and claimed["sample_id"] == sample_id and claimed["consent_id"] == consent_id
        assert claimed["vcf_path"] == VCF and claimed["assembly"] == "GRCh38" and claimed["sample_ref"] == "SYNTH-001"
        # pushed back by the first wait: an immediate second claim finds nothing
        assert dao.claim_due_analysis_requests(system) == []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT extract(epoch FROM next_attempt_at - updated_at) FROM analysis_requests WHERE request_id = %s",
                (made["request_id"],),
            )
            assert round(float(cur.fetchone()[0])) == ANALYSIS_REQUEST_BACKOFF_SECONDS[0]
        assert _row(conn, made["request_id"])[:2] == ("queued", 1)

    def test_another_organisations_requests_are_not_claimed(self, dao, world):
        _, sample_id, _ = _sample(dao, world["a"])
        _ask(dao, world["a"]["staff"], sample_id)
        assert dao.claim_due_analysis_requests(_system(dao, world["b"])) == []

    def test_an_order_cancelled_after_the_request_cancels_it_and_nothing_is_sent(self, dao, conn, world):
        org = world["a"]
        order_id, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        dao.cancel_order(org["staff"], order_id)
        assert dao.claim_due_analysis_requests(_system(dao, org)) == []
        assert _row(conn, made["request_id"])[:3] == ("cancelled", 0, "order_cancelled")

    def test_a_consent_withdrawn_after_the_request_cancels_it_and_nothing_is_sent(self, dao, conn, world):
        org = world["a"]
        _, sample_id, consent_id = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        dao.withdraw_consent(org["staff"], consent_id)
        assert dao.claim_due_analysis_requests(_system(dao, org)) == []
        assert _row(conn, made["request_id"])[:3] == ("cancelled", 0, "consent_withdrawn")

    def test_attempts_run_out(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        for n in range(1, ANALYSIS_REQUEST_MAX_ATTEMPTS + 1):
            _make_due(conn, made["request_id"])
            assert [d["attempt"] for d in dao.claim_due_analysis_requests(system)] == [n]
        _make_due(conn, made["request_id"])
        assert dao.claim_due_analysis_requests(system) == []
        assert _row(conn, made["request_id"])[:3] == ("failed", ANALYSIS_REQUEST_MAX_ATTEMPTS, "attempts_exhausted")


class TestOutcomes:
    def test_dispatched_then_completed(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        assert dao.record_analysis_request_outcome(system, made["request_id"], "dispatched", submission_id="sub-1")
        assert [d["submission_id"] for d in dao.list_dispatched_analysis_requests(system)] == ["sub-1"]
        assert dao.claim_due_analysis_requests(system) == []  # dispatched is not queued
        interpretation_id = uuid.uuid4()
        assert dao.record_analysis_request_outcome(system, made["request_id"], "completed", interpretation_id=interpretation_id)
        assert _row(conn, made["request_id"]) == ("completed", 1, None, "sub-1", interpretation_id)
        assert dao.list_dispatched_analysis_requests(system) == []
        # a late second answer changes nothing
        assert not dao.record_analysis_request_outcome(system, made["request_id"], "failed", error_code="bij_ai_error_other")
        assert _row(conn, made["request_id"])[0] == "completed"

    def test_a_retry_stays_queued_with_its_reason(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        assert dao.record_analysis_request_outcome(system, made["request_id"], "retry", error_code="bij_ai_timeout")
        assert _row(conn, made["request_id"])[:3] == ("queued", 1, "bij_ai_timeout")

    def test_a_service_failure_stays_dispatched_and_a_later_completion_clears_it(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        assert not dao.record_analysis_request_outcome(system, made["request_id"], "service_failed", error_code="bij_ai_run_failed")
        assert dao.record_analysis_request_outcome(system, made["request_id"], "dispatched", submission_id="sub-1")
        assert dao.record_analysis_request_outcome(system, made["request_id"], "service_failed", error_code="bij_ai_run_failed")
        assert _row(conn, made["request_id"])[:3] == ("dispatched", 1, "bij_ai_run_failed")
        [listed] = dao.list_dispatched_analysis_requests(system)
        assert listed["last_error_code"] == "bij_ai_run_failed" and listed["stale"] is False
        interpretation_id = uuid.uuid4()
        assert dao.record_analysis_request_outcome(system, made["request_id"], "completed", interpretation_id=interpretation_id)
        assert _row(conn, made["request_id"]) == ("completed", 1, None, "sub-1", interpretation_id)

    def test_a_dispatched_request_is_stale_only_after_the_wait(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        dao.record_analysis_request_outcome(system, made["request_id"], "dispatched", submission_id="sub-1")
        assert [d["stale"] for d in dao.list_dispatched_analysis_requests(system, stale_after_seconds=3600)] == [False]
        assert [d["stale"] for d in dao.list_dispatched_analysis_requests(system)] == [False]  # no wait given: never stale
        with conn.cursor() as cur:
            cur.execute("UPDATE analysis_requests SET updated_at = updated_at - interval '2 hours' WHERE request_id = %s", (made["request_id"],))
        conn.commit()
        assert [d["stale"] for d in dao.list_dispatched_analysis_requests(system, stale_after_seconds=3600)] == [True]
        assert [d["stale"] for d in dao.list_dispatched_analysis_requests(system)] == [False]

    def test_completed_cannot_skip_dispatched(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        assert not dao.record_analysis_request_outcome(_system(dao, org), made["request_id"], "completed", interpretation_id=uuid.uuid4())
        assert _row(conn, made["request_id"])[0] == "queued"

    @pytest.mark.parametrize(
        "outcome, kwargs",
        [
            ("approved", {}),
            ("dispatched", {}),
            ("dispatched", {"submission_id": "x" * 129}),
            ("completed", {}),
            ("failed", {}),
            ("retry", {}),
            ("service_failed", {}),
            ("failed", {"error_code": "Has Spaces"}),
        ],
    )
    def test_malformed_outcomes_are_refused(self, dao, world, outcome, kwargs):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        with pytest.raises(ValueError):
            dao.record_analysis_request_outcome(_system(dao, org), made["request_id"], outcome, **kwargs)

    def test_neither_role_can_change_what_was_asked_or_delete_a_request(self, conn):
        """Both roles hold the same privileges (the repository's rule); the request's own fields are fixed for both, and only the
        status columns may change -- and only the system principal changes them (the DataAccess gate, tested above)."""
        fixed = ("org_id", "request_id", "sample_id", "order_id", "vcf_path", "assembly", "sample_ref", "requested_by", "requested_at")
        with conn.cursor() as cur:
            for role in ("clinical_web", "clinical_worker"):
                cur.execute("SELECT has_table_privilege(%s, 'analysis_requests', 'DELETE')", (role,))
                assert cur.fetchone()[0] is False, role
                cur.execute("SELECT has_table_privilege(%s, 'analysis_requests', 'UPDATE')", (role,))
                assert cur.fetchone()[0] is False, role
                for column in fixed:
                    cur.execute("SELECT has_column_privilege(%s, 'analysis_requests', %s, 'UPDATE')", (role, column))
                    assert cur.fetchone()[0] is False, (role, column)


# ─── over HTTP ───────────────────────────────────────────────────────────────


def _cookie(client, org):
    return {STAFF_COOKIE: _staff_login(client, org["org_id"], org["staff_email"])}


BODY = {"vcf_path": VCF, "assembly": "GRCh38", "sample_ref": "SYNTH-001"}


class TestHttp:
    def test_create_read_and_list(self, client, dao, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        cookie = _cookie(client, org)
        made = client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=cookie)
        assert made.status_code == 202, made.text
        body = made.json()
        assert body["status"] == "queued" and body["sample_id"] == str(sample_id)
        one = client.get(f"/lab/analysis-requests/{body['request_id']}", cookies=cookie)
        assert one.status_code == 200 and one.json() == body
        listed = client.get(f"/lab/samples/{sample_id}/analysis-requests", cookies=cookie)
        assert listed.status_code == 200 and listed.json() == [body]

    def test_a_refusal_is_a_409_with_its_code(self, client, dao, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org, qc=None)
        refused = client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=_cookie(client, org))
        assert refused.status_code == 409 and refused.json()["code"] == "sample_not_qc_passed"

    def test_an_idempotency_key_replays_the_first_answer(self, client, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        cookie = _cookie(client, org)
        headers = {"Idempotency-Key": "analysis-request-key-1"}
        first = client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=cookie, headers=headers)
        second = client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=cookie, headers=headers)
        assert first.status_code == second.status_code == 202
        assert second.json() == first.json() and second.headers["Idempotent-Replay"] == "true"
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM analysis_requests WHERE sample_id = %s", (sample_id,))
            assert cur.fetchone()[0] == 1

    def test_not_found_forbidden_and_extra_fields(self, client, dao, conn, world):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        cookie = _cookie(client, org)
        assert client.post(f"/lab/samples/{uuid.uuid4()}/analysis-requests", json=BODY, cookies=cookie).status_code == 404
        assert client.post("/lab/samples/not-a-uuid/analysis-requests", json=BODY, cookies=cookie).status_code == 404
        assert client.get(f"/lab/analysis-requests/{uuid.uuid4()}", cookies=cookie).status_code == 404
        extra = dict(BODY, org_id=str(org["org_id"]))
        assert client.post(f"/lab/samples/{sample_id}/analysis-requests", json=extra, cookies=cookie).status_code == 422
        _user(dao, conn, org, "orderer@a.example", ["Orderer"])
        orderer = {STAFF_COOKIE: _staff_login(client, org["org_id"], "orderer@a.example")}
        assert client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=orderer).status_code == 403
        assert client.get(f"/lab/samples/{sample_id}/analysis-requests", cookies=orderer).status_code == 403

    def test_another_organisations_staff_get_404(self, client, dao, world):
        _, sample_id, _ = _sample(dao, world["a"])
        made = client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=_cookie(client, world["a"])).json()
        other = _cookie(client, world["b"])
        assert client.get(f"/lab/analysis-requests/{made['request_id']}", cookies=other).status_code == 404
        assert client.get(f"/lab/samples/{sample_id}/analysis-requests", cookies=other).status_code == 404
        assert client.post(f"/lab/samples/{sample_id}/analysis-requests", json=BODY, cookies=other).status_code == 404
