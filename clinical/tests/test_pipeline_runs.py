# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""Migration 0055: Start analysis runs the FASTQ-to-VCF pipeline on a sample's sequencing files, and its VCF becomes an analysis request.

The data layer: who may start a run and what is refused with which code, the one-active-run rule, the worker side the pipeline starter
uses (claim with the order and consent re-checked, progress, outcomes, attempts running out, the consent check while the pipeline runs),
and completion, which records the analysis request in the name of the person who pressed Start. Real database. SYNTHETIC DATA ONLY. The
direct UPDATEs below are ARRANGEMENT of time and attempt counts (the subject is the claim that reads them), never a shortcut past a writer
under test."""

from __future__ import annotations

import uuid

import pytest

from clinical.data_access import (
    PIPELINE_RUN_BACKOFF_SECONDS,
    PIPELINE_RUN_MAX_ATTEMPTS,
    AuthorizationError,
    NotFoundError,
    PipelineRunRefusedError,
)
from clinical.tests.test_analysis_requests import _sample, _system, _user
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

VCF_OUT = "/srv/synthetic/vcf/pipeline/run/filtered_variants.vcf"


def _fastq(dao, org, sample_id, tag="L001"):
    """One FASTQ set for the sample, through the scanner's own writer (system principal)."""
    system = _system(dao, org)
    r1 = f"/srv/synthetic/fastq/{org['org_id']}/incoming/{sample_id}_{tag}_R1_001.fastq.gz"
    r2 = r1.replace("_R1_", "_R2_")
    ck = uuid.uuid4().hex
    return dao.record_fastq_set(system, sample_id, r1, r2, "a" + ck[1:], "b" + ck[1:], T0)


def _ready(dao, org, **kw):
    order_id, sample_id, consent_id = _sample(dao, org, **kw)
    fastq_set_id = _fastq(dao, org, sample_id)
    return order_id, sample_id, consent_id, fastq_set_id


def _refused(code, call):
    with pytest.raises(PipelineRunRefusedError) as caught:
        call()
    assert caught.value.code == code, caught.value.code


def _make_due(conn, run_id):
    with conn.cursor() as cur:
        cur.execute("UPDATE pipeline_runs SET next_attempt_at = now() - interval '1 second' WHERE run_id = %s", (run_id,))
    conn.commit()


def _row(conn, run_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, attempts, last_error_code, pipeline_run_ref, analysis_request_id, finished_at IS NOT NULL "
            "FROM pipeline_runs WHERE run_id = %s",
            (run_id,),
        )
        return cur.fetchone()


def _running(dao, org, sample_id=None):
    """A run the pipeline has accepted. Returns (run, sample_id, consent_id, order_id)."""
    order_id, sample_id, consent_id, _ = _ready(dao, org)
    run = dao.start_pipeline_run(org["staff"], sample_id)
    system = _system(dao, org)
    assert [d["run_id"] for d in dao.claim_due_pipeline_runs(system)] == [run["run_id"]]
    assert dao.record_pipeline_run_outcome(system, run["run_id"], "started", pipeline_run_ref="kim-run-1")
    return run, sample_id, consent_id, order_id


class TestStart:
    def test_a_qc_passed_sample_with_fastq_files_is_queued_and_audited(self, dao, conn, world):
        org = world["a"]
        order_id, sample_id, _, fastq_set_id = _ready(dao, org)
        run = dao.start_pipeline_run(org["staff"], sample_id)
        assert run["status"] == "queued" and run["attempts"] == 0 and run["assembly"] == "GRCh38"
        assert run["sample_id"] == sample_id and run["order_id"] == order_id and run["fastq_set_id"] == fastq_set_id
        assert run["requested_by"] == org["staff"].user_id
        assert run["pipeline_sample_ref"] == "GEPER-" + run["run_id"].hex[:20]
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM audit_log WHERE org_id = %s AND action = 'pipeline_run_started' AND resource_id = %s",
                (org["org_id"], str(sample_id)),
            )
            assert cur.fetchone()[0] == 1

    def test_the_newest_fastq_set_is_used_unless_one_is_named(self, dao, world):
        org = world["a"]
        _, sample_id, _, first = _ready(dao, org)
        second = _fastq(dao, org, sample_id, tag="L002")
        assert dao.start_pipeline_run(org["staff"], sample_id, fastq_set_id=first)["fastq_set_id"] == first
        assert second != first

    def test_refusals(self, dao, world):
        org = world["a"]
        _, pending, _ = _sample(dao, org, qc=None)
        _fastq(dao, org, pending)
        _refused("sample_not_qc_passed", lambda: dao.start_pipeline_run(org["staff"], pending))
        order_id, cancelled, _, _ = _ready(dao, org)
        dao.cancel_order(org["staff"], order_id)
        _refused("order_not_active", lambda: dao.start_pipeline_run(org["staff"], cancelled))
        _, withdrawn, consent_id, _ = _ready(dao, org)
        dao.withdraw_consent(org["staff"], consent_id)
        _refused("consent_not_active", lambda: dao.start_pipeline_run(org["staff"], withdrawn))
        _, no_files, _ = _sample(dao, org)
        _refused("fastq_set_not_found", lambda: dao.start_pipeline_run(org["staff"], no_files))
        _, sample_id, _, _ = _ready(dao, org)
        _refused("fastq_set_not_found", lambda: dao.start_pipeline_run(org["staff"], sample_id, fastq_set_id=uuid.uuid4()))
        _refused("assembly_refused", lambda: dao.start_pipeline_run(org["staff"], sample_id, assembly="hg19"))

    def test_one_active_run_per_sample_and_none_beside_an_active_analysis_request(self, dao, world):
        org = world["a"]
        _, sample_id, _, _ = _ready(dao, org)
        dao.start_pipeline_run(org["staff"], sample_id)
        _refused("pipeline_already_active", lambda: dao.start_pipeline_run(org["staff"], sample_id))
        _, other, _, _ = _ready(dao, org)
        dao.create_analysis_request(org["staff"], other, "/srv/synthetic/x.vcf", "GRCh38", "SYNTH")
        _refused("analysis_already_active", lambda: dao.start_pipeline_run(org["staff"], other))

    def test_an_unknown_or_another_organisations_sample_is_not_found(self, dao, world):
        _, sample_id, _, _ = _ready(dao, world["a"])
        with pytest.raises(NotFoundError):
            dao.start_pipeline_run(world["b"]["staff"], sample_id)
        with pytest.raises(NotFoundError):
            dao.start_pipeline_run(world["a"]["staff"], uuid.uuid4())


class TestWhoMay:
    def test_lab_technician_and_interpreter_may_start_others_may_not(self, dao, conn, world):
        org = world["a"]
        for i, role in enumerate(("Lab technician", "Interpreter")):
            _, sample_id, _, _ = _ready(dao, org)
            dao.start_pipeline_run(_user(dao, conn, org, f"pstart{i}@a.example", [role]), sample_id)
        _, sample_id, _, _ = _ready(dao, org)
        for i, role in enumerate(("Orderer", "Approver", "Auditor", "Administrator")):
            with pytest.raises(AuthorizationError):
                dao.start_pipeline_run(_user(dao, conn, org, f"pno{i}@a.example", [role]), sample_id)

    def test_readers_see_files_by_name_only_and_runs(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _, fastq_set_id = _ready(dao, org)
        run = dao.start_pipeline_run(org["staff"], sample_id)
        for i, role in enumerate(("Lab technician", "Interpreter", "Approver", "Auditor")):
            reader = _user(dao, conn, org, f"pread{i}@a.example", [role])
            sets = dao.list_sample_fastq_sets(reader, sample_id)
            assert [s["fastq_set_id"] for s in sets] == [fastq_set_id]
            assert sets[0]["r1_name"] == f"{sample_id}_L001_R1_001.fastq.gz" and "/" not in sets[0]["r2_name"]
            assert [r["run_id"] for r in dao.list_sample_pipeline_runs(reader, sample_id)] == [run["run_id"]]
        reader = _user(dao, conn, org, "pnoread@a.example", ["Orderer"])
        with pytest.raises(AuthorizationError):
            dao.list_sample_pipeline_runs(reader, sample_id)
        with pytest.raises(AuthorizationError):
            dao.list_sample_fastq_sets(reader, sample_id)
        assert dao.list_sample_pipeline_runs(world["b"]["staff"], sample_id) is None
        assert dao.list_sample_fastq_sets(world["b"]["staff"], sample_id) is None

    def test_the_worker_methods_refuse_a_person(self, dao, world):
        staff = world["a"]["staff"]
        for call in (
            lambda: dao.claim_due_pipeline_runs(staff),
            lambda: dao.list_running_pipeline_runs(staff),
            lambda: dao.record_pipeline_run_progress(staff, uuid.uuid4(), "alignment", 10),
            lambda: dao.record_pipeline_run_outcome(staff, uuid.uuid4(), "failed", error_code="x"),
            lambda: dao.complete_pipeline_run(staff, uuid.uuid4(), VCF_OUT),
        ):
            with pytest.raises(AuthorizationError):
                call()


class TestWorker:
    def test_a_due_run_is_claimed_once_with_its_files(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _, _ = _ready(dao, org)
        run = dao.start_pipeline_run(org["staff"], sample_id)
        system = _system(dao, org)
        due = dao.claim_due_pipeline_runs(system)
        assert len(due) == 1 and due[0]["run_id"] == run["run_id"] and due[0]["attempt"] == 1
        assert due[0]["r1_path"].endswith("_R1_001.fastq.gz") and due[0]["r2_path"].endswith("_R2_001.fastq.gz")
        assert due[0]["pipeline_sample_ref"] == run["pipeline_sample_ref"]
        assert dao.claim_due_pipeline_runs(system) == []
        assert dao.claim_due_pipeline_runs(_system(dao, world["b"])) == []
        with conn.cursor() as cur:
            cur.execute("SELECT extract(epoch FROM next_attempt_at - updated_at) FROM pipeline_runs WHERE run_id = %s", (run["run_id"],))
            assert round(float(cur.fetchone()[0])) == PIPELINE_RUN_BACKOFF_SECONDS[0]

    def test_a_withdrawal_before_the_start_cancels_the_run(self, dao, conn, world):
        org = world["a"]
        _, sample_id, consent_id, _ = _ready(dao, org)
        run = dao.start_pipeline_run(org["staff"], sample_id)
        dao.withdraw_consent(org["staff"], consent_id)
        assert dao.claim_due_pipeline_runs(_system(dao, org)) == []
        assert _row(conn, run["run_id"])[:3] == ("cancelled", 0, "consent_withdrawn")
        assert _row(conn, run["run_id"])[5] is True

    def test_attempts_run_out(self, dao, conn, world):
        org = world["a"]
        _, sample_id, _, _ = _ready(dao, org)
        run = dao.start_pipeline_run(org["staff"], sample_id)
        system = _system(dao, org)
        for n in range(1, PIPELINE_RUN_MAX_ATTEMPTS + 1):
            _make_due(conn, run["run_id"])
            assert [d["attempt"] for d in dao.claim_due_pipeline_runs(system)] == [n]
            assert dao.record_pipeline_run_outcome(system, run["run_id"], "retry", error_code="pipeline_unreachable")
        _make_due(conn, run["run_id"])
        assert dao.claim_due_pipeline_runs(system) == []
        assert _row(conn, run["run_id"])[:3] == ("failed", PIPELINE_RUN_MAX_ATTEMPTS, "attempts_exhausted")

    def test_progress_is_written_only_when_it_changes(self, dao, conn, world):
        org = world["a"]
        run, sample_id, _, _ = _running(dao, org)
        system = _system(dao, org)
        assert dao.record_pipeline_run_progress(system, run["run_id"], "alignment", 42.5)
        assert not dao.record_pipeline_run_progress(system, run["run_id"], "alignment", 42.5)
        assert dao.record_pipeline_run_progress(system, run["run_id"], "Not A Stage!", 500)  # cleaned, not refused
        shown = dao.list_sample_pipeline_runs(org["staff"], sample_id)[0]
        assert shown["status"] == "running" and shown["stage"] is None and shown["progress_pct"] == 100.0

    def test_a_withdrawal_while_running_is_seen_by_the_poll_list(self, dao, world):
        org = world["a"]
        run, _, consent_id, _ = _running(dao, org)
        system = _system(dao, org)
        assert [(r["run_id"], r["active"]) for r in dao.list_running_pipeline_runs(system)] == [(run["run_id"], True)]
        dao.withdraw_consent(org["staff"], consent_id)
        polled = dao.list_running_pipeline_runs(system)
        assert polled[0]["active"] is False and polled[0]["inactive_reason"] == "consent_withdrawn"
        assert dao.record_pipeline_run_outcome(system, run["run_id"], "cancelled", error_code="consent_withdrawn")
        assert dao.list_running_pipeline_runs(system) == []

    def test_completion_records_the_analysis_request_for_the_person_who_pressed_start(self, dao, conn, world):
        org = world["a"]
        run, sample_id, _, _ = _running(dao, org)
        done = dao.complete_pipeline_run(_system(dao, org), run["run_id"], VCF_OUT)
        assert done["status"] == "completed" and done["analysis_request_id"] is not None
        request = dao.read_analysis_request(org["staff"], done["analysis_request_id"])
        assert request["status"] == "queued" and request["vcf_path"] == VCF_OUT
        assert request["sample_ref"] == run["pipeline_sample_ref"] and request["requested_by"] == org["staff"].user_id
        assert _row(conn, run["run_id"])[0] == "completed" and _row(conn, run["run_id"])[4] == done["analysis_request_id"]
        # a second completion changes nothing
        assert dao.complete_pipeline_run(_system(dao, org), run["run_id"], VCF_OUT) is None

    def test_a_withdrawal_at_completion_cancels_and_records_no_request(self, dao, conn, world):
        org = world["a"]
        run, sample_id, consent_id, _ = _running(dao, org)
        dao.withdraw_consent(org["staff"], consent_id)
        done = dao.complete_pipeline_run(_system(dao, org), run["run_id"], VCF_OUT)
        assert done == {"status": "cancelled", "error_code": "consent_withdrawn", "analysis_request_id": None}
        assert dao.list_sample_analysis_requests(org["staff"], sample_id) == []
        assert _row(conn, run["run_id"])[:3] == ("cancelled", 0 + 1, "consent_withdrawn")

    @pytest.mark.parametrize(
        "outcome,kwargs",
        [
            ("nonsense", {"error_code": "x"}),
            ("started", {}),
            ("failed", {}),
            ("failed", {"error_code": "Bad Code"}),
        ],
    )
    def test_malformed_outcomes_are_refused(self, dao, world, outcome, kwargs):
        with pytest.raises(ValueError):
            dao.record_pipeline_run_outcome(_system(dao, world["a"]), uuid.uuid4(), outcome, **kwargs)

    def test_neither_role_can_change_what_was_asked_or_delete_a_run(self, conn):
        with conn.cursor() as cur:
            for role in ("clinical_web", "clinical_worker"):
                for column in ("sample_id", "order_id", "fastq_set_id", "assembly", "pipeline_sample_ref", "requested_by"):
                    cur.execute("SELECT has_column_privilege(%s, 'pipeline_runs', %s, 'UPDATE')", (role, column))
                    assert cur.fetchone()[0] is False, (role, column)
                cur.execute("SELECT has_table_privilege(%s, 'pipeline_runs', 'DELETE')", (role,))
                assert cur.fetchone()[0] is False


def _cookie(client, org):
    return {STAFF_COOKIE: _staff_login(client, org["org_id"], org["staff_email"])}


class TestHttp:
    def test_start_list_runs_and_files(self, client, dao, world):
        org = world["a"]
        _, sample_id, _, fastq_set_id = _ready(dao, org)
        cookie = _cookie(client, org)
        files = client.get(f"/lab/samples/{sample_id}/fastq-sets", cookies=cookie)
        assert files.status_code == 200 and [f["fastq_set_id"] for f in files.json()] == [str(fastq_set_id)]
        made = client.post(f"/lab/samples/{sample_id}/pipeline-runs", json={}, cookies=cookie)
        assert made.status_code == 202, made.text
        body = made.json()
        assert body["status"] == "queued" and body["fastq_set_id"] == str(fastq_set_id) and body["assembly"] == "GRCh38"
        listed = client.get(f"/lab/samples/{sample_id}/pipeline-runs", cookies=cookie)
        assert listed.status_code == 200 and listed.json() == [body]

    def test_refusals_not_found_and_extra_fields(self, client, dao, world):
        org = world["a"]
        cookie = _cookie(client, org)
        _, no_files, _ = _sample(dao, org)
        refused = client.post(f"/lab/samples/{no_files}/pipeline-runs", json={}, cookies=cookie)
        assert refused.status_code == 409 and refused.json()["code"] == "fastq_set_not_found"
        _, sample_id, _, _ = _ready(dao, org)
        bad = client.post(f"/lab/samples/{sample_id}/pipeline-runs", json={"fastq_set_id": "nope"}, cookies=cookie)
        assert bad.status_code == 409 and bad.json()["code"] == "fastq_set_not_found"
        assert client.post(f"/lab/samples/{uuid.uuid4()}/pipeline-runs", json={}, cookies=cookie).status_code == 404
        assert client.get("/lab/samples/not-a-uuid/pipeline-runs", cookies=cookie).status_code == 404
        extra = {"org_id": str(org["org_id"])}
        assert client.post(f"/lab/samples/{sample_id}/pipeline-runs", json=extra, cookies=cookie).status_code == 422

    def test_an_idempotency_key_replays_the_first_answer(self, client, dao, conn, world):
        org = world["a"]
        _, sample_id, _, _ = _ready(dao, org)
        cookie, headers = _cookie(client, org), {"Idempotency-Key": "pipeline-run-key-1"}
        first = client.post(f"/lab/samples/{sample_id}/pipeline-runs", json={}, cookies=cookie, headers=headers)
        second = client.post(f"/lab/samples/{sample_id}/pipeline-runs", json={}, cookies=cookie, headers=headers)
        assert first.status_code == second.status_code == 202 and second.json() == first.json()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pipeline_runs WHERE sample_id = %s", (sample_id,))
            assert cur.fetchone()[0] == 1
