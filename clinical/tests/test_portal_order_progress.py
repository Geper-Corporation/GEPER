"""
The patient's order timeline in plain words (`progress`, `sample_received_at`, `qc_recorded_at` on `GET /portal/me/tests`).

`progress` is derived from the six stages alone by `describe_order_progress` and carries one of a fixed set of sentences: no record's free text
(a QC reason, a note) can reach a patient through it. Each stop point is driven through the real writers and read back over HTTP.
"""

from __future__ import annotations

import pytest

from clinical.data_access import PORTAL_PROGRESS_MESSAGES, PORTAL_STAGES, describe_order_progress
from clinical.tests import test_w134_patient_status as _w134

client = _w134.client
clinical_dsn = _w134.clinical_dsn
conn = _w134.conn
dao = _w134.dao
reset_the_login_throttle = _w134.reset_the_login_throttle
vcf = _w134.vcf
world = _w134.world

PATIENT_COOKIE = _w134.PATIENT_COOKIE


def _stages(**states):
    base = {s: "not_started" for s in PORTAL_STAGES}
    base.update(states)
    return [{"stage": s, "state": base[s]} for s in PORTAL_STAGES]


class TestDescribeOrderProgress:
    @pytest.mark.parametrize(
        "stages, situation, attention",
        [
            (_stages(order="in_progress"), "preparing", "none"),
            (_stages(order="completed"), "awaiting_sample", "none"),
            (_stages(order="completed", sample="completed", qc="in_progress"), "qc_running", "none"),
            (_stages(order="completed", sample="completed", qc="failed"), "qc_failed", "failed"),
            (_stages(order="completed", sample="completed", qc="completed"), "awaiting_analysis", "none"),
            (_stages(order="completed", sample="completed", qc="completed", analysis="completed", review="in_progress"), "in_review", "none"),
            (_stages(order="completed", sample="completed", qc="completed", analysis="completed", review="completed"), "awaiting_release", "none"),
            (
                _stages(order="completed", sample="completed", qc="completed", analysis="completed", review="completed", report="completed"),
                "ready",
                "none",
            ),
            (_stages(order="cancelled", sample="completed"), "cancelled", "cancelled"),
        ],
    )
    def test_each_situation_names_its_fixed_sentence(self, stages, situation, attention):
        got = describe_order_progress(stages)
        assert (got["situation"], got["attention"]) == (situation, attention)
        assert got["message"] == PORTAL_PROGRESS_MESSAGES[situation]

    def test_cancellation_dominates_every_other_stage(self):
        assert describe_order_progress(_stages(order="cancelled", sample="completed", qc="failed"))["situation"] == "cancelled"

    def test_a_failed_sample_is_never_described_as_progressing(self):
        got = describe_order_progress(_stages(order="completed", sample="completed", qc="failed", analysis="completed"))
        assert got["situation"] == "qc_failed" and got["attention"] == "failed"

    def test_the_sentences_are_fixed_text_with_no_placeholder(self):
        for sentence in PORTAL_PROGRESS_MESSAGES.values():
            assert "{" not in sentence and "%" not in sentence


class TestOverHttp:
    def _progress(self, client, world, dao, conn, vcf, upto):
        org = world["a"]
        order_id = _w134._advance(dao, org, org["first_patient"], upto, vcf=vcf) if upto not in ("draft", "placed", "cancelled", "sample", "qc_failed", "qc_passed") else _w134._advance(dao, org, org["first_patient"], upto)
        conn.commit()
        cookie = _w134._portal_login(client, org["org_id"], org["first_email"])
        response = client.get("/portal/me/tests", cookies={PATIENT_COOKIE: cookie})
        assert response.status_code == 200, response.text
        return next(o for o in response.json() if o["order_id"] == str(order_id))

    @pytest.mark.parametrize(
        "upto, situation",
        [
            ("draft", "preparing"),
            ("placed", "awaiting_sample"),
            ("cancelled", "cancelled"),
            ("sample", "qc_running"),
            ("qc_failed", "qc_failed"),
            ("qc_passed", "awaiting_analysis"),
            ("under_review", "in_review"),
            ("approved", "awaiting_release"),
            ("released", "ready"),
        ],
    )
    def test_each_stop_point_reads_back_as_its_situation(self, client, dao, conn, world, vcf, upto, situation):
        order = self._progress(client, world, dao, conn, vcf, upto)
        assert order["progress"]["situation"] == situation, order
        assert order["progress"]["message"] == PORTAL_PROGRESS_MESSAGES[situation]

    def test_milestone_times_appear_only_when_they_exist(self, client, dao, conn, world, vcf):
        placed = self._progress(client, world, dao, conn, vcf, "placed")
        assert placed["sample_received_at"] is None and placed["qc_recorded_at"] is None
        received = self._progress(client, world, dao, conn, vcf, "sample")
        assert received["sample_received_at"] and received["qc_recorded_at"] is None
        checked = self._progress(client, world, dao, conn, vcf, "qc_passed")
        assert checked["sample_received_at"] and checked["qc_recorded_at"]


class TestAWithdrawnReport:
    """A report the patient was given and that was later withdrawn: the order is not 'waiting to be released'."""

    def _signed_off(self):
        return [{"stage": s, "state": "completed"} for s in PORTAL_STAGES[:-1]] + [{"stage": "report", "state": "not_started"}]

    def test_withdrawn_is_its_own_situation(self):
        got = describe_order_progress(self._signed_off(), withdrawn=True)
        assert got["situation"] == "withdrawn" and got["message"] == PORTAL_PROGRESS_MESSAGES["withdrawn"]
        assert got["attention"] == "failed"

    def test_without_a_withdrawal_it_still_waits_for_release(self):
        assert describe_order_progress(self._signed_off())["situation"] == "awaiting_release"

    def test_a_current_report_wins_over_an_old_withdrawal(self):
        done = [{"stage": s, "state": "completed"} for s in PORTAL_STAGES]
        assert describe_order_progress(done, withdrawn=True)["situation"] == "ready"
