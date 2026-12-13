# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""QA round 2: the analysis sender must not keep a sample blocked on a run that can never succeed, and must follow EVERY sent
request, however many older ones sit unchanged at the front of the list. A real clinical database and a FAKE Bij AI service;
nothing leaves the process. SYNTHETIC DATA ONLY."""

from __future__ import annotations

import uuid

import pytest

import geper.api.analysis_request_sender as sender_module
from clinical.tests.test_analysis_request_sender import FakeService, _age, _exceptions, _sender
from clinical.tests.test_analysis_requests import _ask, _row, _sample, _system
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    clinical_dsn,
    conn,
    dao,
    world,
)


@pytest.fixture()
def service():
    return FakeService()


class TestAFinalServiceFailureFreesTheSample:
    @pytest.mark.parametrize("code", ["vcf_sample_mismatch", "vcf_missing", "vcf_build_mismatch", "vcf_path_outside_organisation_directory"])
    def test_the_request_fails_and_a_corrected_one_can_be_sent(self, dao, conn, world, service, code):
        org = world["a"]
        order_id, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        sender = _sender(dao, world, service)
        sender.run_once()
        service.get_reply = (200, {"id": "sub-1", "status": "failed", "failure_code": code})
        assert sender.run_once()["failed"] == 1
        assert _row(conn, made["request_id"])[:3] == ("failed", 1, code)
        assert _exceptions(conn, order_id) == []  # the service's own worker already recorded the clinical exception
        assert _ask(dao, org["staff"], sample_id, vcf_path="/data/synthetic/corrected.vcf.gz")["status"] == "queued"

    @pytest.mark.parametrize("code", [None, "bij_ai_timeout", "clinical_record_write_failed", "bij_ai_error_other", "not_a_code"])
    def test_a_failure_the_service_may_retry_still_waits(self, dao, conn, world, service, code):
        org = world["a"]
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        sender = _sender(dao, world, service)
        sender.run_once()
        reply = {"id": "sub-1", "status": "failed"}
        if code is not None:
            reply["failure_code"] = code
        service.get_reply = (200, reply)
        assert sender.run_once()["waiting"] == 1
        assert _row(conn, made["request_id"])[:3] == ("dispatched", 1, "bij_ai_run_failed")


class TestEverySentRequestIsFollowed:
    def test_the_poll_list_pages(self, dao, conn, world):
        org = world["a"]
        system = _system(dao, org)
        made = []
        for _ in range(3):
            _, sample_id, _ = _sample(dao, org)
            made.append(_ask(dao, org["staff"], sample_id)["request_id"])
        dao.claim_due_analysis_requests(system)
        for i, request_id in enumerate(made):
            assert dao.record_analysis_request_outcome(system, request_id, "dispatched", submission_id=f"sub-{i}")
        first = dao.list_dispatched_analysis_requests(system, limit=2)
        second = dao.list_dispatched_analysis_requests(system, limit=2, after=first[-1]["cursor"])
        seen = [r["request_id"] for r in first + second]
        assert sorted(seen, key=str) == sorted(made, key=str) and len(set(seen)) == 3

    def test_old_unchanged_requests_do_not_hide_a_newer_completion(self, dao, conn, world, service, monkeypatch):
        monkeypatch.setattr(sender_module, "_FOLLOW_PAGE", 2)
        org = world["a"]
        system = _system(dao, org)
        stuck = []
        for i in range(4):
            _, sample_id, _ = _sample(dao, org)
            request_id = _ask(dao, org["staff"], sample_id)["request_id"]
            dao.claim_due_analysis_requests(system)
            dao.record_analysis_request_outcome(system, request_id, "dispatched", submission_id=f"stuck-{i}")
            dao.record_analysis_request_outcome(system, request_id, "service_failed", error_code="bij_ai_run_failed")
            _age(conn, request_id, 3600)  # older than the new one, and never touched again
            stuck.append(request_id)
        _, sample_id, _ = _sample(dao, org)
        newer = _ask(dao, org["staff"], sample_id)["request_id"]
        dao.claim_due_analysis_requests(system)
        dao.record_analysis_request_outcome(system, newer, "dispatched", submission_id="fresh")
        interpretation_id = uuid.uuid4()

        def answer(method, url, headers, body):
            service.calls.append((method, url, dict(headers), body))
            if url.endswith("/fresh"):
                return 200, {"id": "fresh", "status": "complete", "interpretation_id": str(interpretation_id)}
            return 200, {"id": "x", "status": "failed"}

        sender = sender_module.AnalysisRequestSender(dao, "https://bij-ai.synthetic.invalid", {org["org_id"]: "k"}, transport=answer)
        assert sender.run_once()["completed"] == 1
        assert _row(conn, newer)[0] == "completed"
        assert all(_row(conn, r)[0] == "dispatched" for r in stuck)
