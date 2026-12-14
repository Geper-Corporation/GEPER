# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""geper/api/pipeline_run_starter.py over a real database and a FAKE pipeline (a transport function): a pressed Start analysis
becomes a pipeline run, its progress is recorded, a finished run's VCF is copied into the organisation's VCF directory and becomes an
analysis request, and a consent withdrawn while the pipeline runs stops it. SYNTHETIC DATA ONLY."""

from __future__ import annotations

import uuid

import pytest

from clinical.tests.test_analysis_requests import _sample
from clinical.tests.test_pipeline_runs import _fastq, _row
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
from geper.api import pipeline_run_starter as prs

REFERENCE = "/srv/synthetic/reference/GRCh38.fa"


class FakePipeline:
    """Answers like kim_pipeline's API. `runs` maps a pipeline run id to the status it reports."""

    def __init__(self, tmp_path):
        self.calls = []
        self.runs = {}
        self.start_status = 202
        self.tmp = tmp_path

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        assert headers["X-API-Key"] == "kim-key"
        path = url.split("http://kim.test", 1)[1]
        if method == "POST" and path == "/api/v1/pipeline/start":
            if self.start_status is None:
                raise OSError("no answer")
            if self.start_status != 202:
                return self.start_status, {"detail": "refused"}
            run_id = uuid.uuid4().hex
            self.runs[run_id] = {"status": "running", "stage": "alignment", "progress_pct": 50.0, "sample": body["sample_id"]}
            return 202, {"run_id": run_id, "status": "pending"}
        run_id = path.split("/")[4]
        if run_id not in self.runs:
            return 404, {"detail": "not found"}
        if method == "DELETE":
            self.runs[run_id]["status"] = "cancelled"
            return 200, {"run_id": run_id, "status": "deleted"}
        return 200, {"run_id": run_id, **self.runs[run_id]}

    def finish(self, run_id, with_vcf=True):
        run = self.runs[run_id]
        run.update(status="completed", stage="reporting", progress_pct=100.0)
        if with_vcf:
            vcf = self.tmp / f"{run_id}.vcf"
            vcf.write_text(f"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{run['sample']}\n")
            run["vcf_path"] = str(vcf)


@pytest.fixture
def setup(dao, world, tmp_path):
    org = world["a"]
    pipeline = FakePipeline(tmp_path)
    vcf_root = tmp_path / "vcf"
    vcf_root.mkdir()
    starter = prs.PipelineRunStarter(
        dao, "http://kim.test", "kim-key", {"GRCh38": REFERENCE}, vcf_root, transport=pipeline
    )
    starter.data_access.list_active_organisation_ids = lambda: [org["org_id"]]
    return org, pipeline, starter, vcf_root


def _pressed(dao, org):
    order_id, sample_id, consent_id = _sample(dao, org)
    _fastq(dao, org, sample_id)
    run = dao.start_pipeline_run(org["staff"], sample_id)
    return run, sample_id, consent_id


def test_start_progress_and_completion_become_an_analysis_request(dao, conn, setup):
    org, pipeline, starter, vcf_root = setup
    run, sample_id, _ = _pressed(dao, org)
    counts = starter.run_once()
    assert counts["started"] == 1 and counts["running"] == 1
    method, _, body = pipeline.calls[0]
    assert method == "POST" and body["sample_id"] == run["pipeline_sample_ref"] and body["reference_fasta_path"] == REFERENCE
    assert body["fastq_r1_path"].endswith("_R1_001.fastq.gz") and body["fastq_r2_path"].endswith("_R2_001.fastq.gz")
    shown = dao.list_sample_pipeline_runs(org["staff"], sample_id)[0]
    assert shown["status"] == "running" and shown["stage"] == "alignment" and shown["progress_pct"] == 50.0
    kim_id = shown["pipeline_run_ref"]
    pipeline.finish(kim_id)
    assert starter.run_once()["completed"] == 1
    target = vcf_root / str(org["org_id"]) / "pipeline" / str(run["run_id"]) / "filtered_variants.vcf"
    assert target.is_file() and run["pipeline_sample_ref"] in target.read_text()
    status, _, _, _, request_id, finished = _row(conn, run["run_id"])
    assert status == "completed" and finished
    request = dao.read_analysis_request(org["staff"], request_id)
    assert request["vcf_path"] == str(target) and request["sample_ref"] == run["pipeline_sample_ref"]
    assert request["requested_by"] == org["staff"].user_id and request["status"] == "queued"


def test_a_consent_withdrawn_while_running_stops_the_pipeline(dao, conn, setup):
    org, pipeline, starter, _ = setup
    run, sample_id, consent_id = _pressed(dao, org)
    starter.run_once()
    kim_id = dao.list_sample_pipeline_runs(org["staff"], sample_id)[0]["pipeline_run_ref"]
    dao.withdraw_consent(org["staff"], consent_id)
    assert starter.run_once()["cancelled"] == 1
    assert pipeline.calls[-1][0] == "DELETE" and pipeline.runs[kim_id]["status"] == "cancelled"
    assert _row(conn, run["run_id"])[:3] == ("cancelled", 1, "consent_withdrawn")
    assert dao.list_sample_analysis_requests(org["staff"], sample_id) == []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT reason_code FROM exceptions WHERE org_id = %s AND order_id = %s", (org["org_id"], run["order_id"])
        )
        assert [r[0] for r in cur.fetchall()] == ["consent_withdrawn"]


def test_a_refused_start_fails_with_a_clinical_exception(dao, conn, setup):
    org, pipeline, starter, _ = setup
    pipeline.start_status = 400
    run, _, _ = _pressed(dao, org)
    assert starter.run_once()["failed"] == 1
    assert _row(conn, run["run_id"])[:3] == ("failed", 1, "pipeline_refused_400")
    with conn.cursor() as cur:
        cur.execute("SELECT reason_code FROM exceptions WHERE org_id = %s AND order_id = %s", (org["org_id"], run["order_id"]))
        assert [r[0] for r in cur.fetchall()] == ["pipeline_run_failed"]


def test_no_answer_is_retried(dao, conn, setup):
    org, pipeline, starter, _ = setup
    pipeline.start_status = None
    run, _, _ = _pressed(dao, org)
    assert starter.run_once()["retry"] == 1
    assert _row(conn, run["run_id"])[:3] == ("queued", 1, "pipeline_unreachable")


def test_a_failed_pipeline_run_and_a_completion_without_a_vcf_fail(dao, conn, setup):
    org, pipeline, starter, _ = setup
    first, s1, _ = _pressed(dao, org)
    second, s2, _ = _pressed(dao, org)
    starter.run_once()
    k1 = dao.list_sample_pipeline_runs(org["staff"], s1)[0]["pipeline_run_ref"]
    k2 = dao.list_sample_pipeline_runs(org["staff"], s2)[0]["pipeline_run_ref"]
    pipeline.runs[k1]["status"] = "failed"
    pipeline.finish(k2, with_vcf=False)
    assert starter.run_once()["failed"] == 2
    assert _row(conn, first["run_id"])[:3] == ("failed", 1, "pipeline_run_failed")
    assert _row(conn, second["run_id"])[:3] == ("failed", 1, "pipeline_no_vcf")


def test_a_missing_reference_fails_without_calling_the_pipeline(dao, conn, setup):
    org, pipeline, starter, _ = setup
    starter.references = {}
    run, _, _ = _pressed(dao, org)
    assert starter.run_once()["failed"] == 1
    assert pipeline.calls == [] and _row(conn, run["run_id"])[2] == "pipeline_reference_missing"


class TestConfig:
    BASE = {
        "GEPER_PIPELINE_STARTER_DATA_CLASS": "synthetic",
        "KIM_PIPELINE_API_URL": "https://kim.example",
        "KIM_PIPELINE_API_KEY": "k",
        "GEPER_PIPELINE_REFERENCE_GRCH38": "/ref/GRCh38.fa",
    }

    def test_a_complete_configuration(self, tmp_path):
        config = prs.load_config({**self.BASE, "GEPER_VCF_ROOT": str(tmp_path)})
        assert config["references"] == {"GRCh38": "/ref/GRCh38.fa"} and config["fastq_root"] is None

    @pytest.mark.parametrize(
        "change",
        [
            {"GEPER_PIPELINE_STARTER_DATA_CLASS": ""},
            {"KIM_PIPELINE_API_URL": "http://kim.example"},
            {"KIM_PIPELINE_API_KEY": ""},
            {"GEPER_PIPELINE_REFERENCE_GRCH38": "relative.fa"},
            {"GEPER_PIPELINE_REFERENCE_GRCH38": ""},
            {"GEPER_VCF_ROOT": "/does/not/exist"},
            {"GEPER_PIPELINE_STARTER_DATA_CLASS": "patient"},  # a public host for patient data
        ],
    )
    def test_refusals(self, tmp_path, change):
        env = {**self.BASE, "GEPER_VCF_ROOT": str(tmp_path), **change}
        with pytest.raises(prs.StarterConfigError):
            prs.load_config(env)

    def test_patient_data_to_a_private_address(self, tmp_path):
        env = {**self.BASE, "GEPER_VCF_ROOT": str(tmp_path), "GEPER_PIPELINE_STARTER_DATA_CLASS": "patient"}
        env["KIM_PIPELINE_API_URL"] = "https://10.0.0.5:8443"
        assert prs.load_config(env)["base_url"] == "https://10.0.0.5:8443"
