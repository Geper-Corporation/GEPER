# ruff: noqa: F811
"""EMULATED S3 (moto, in process) + the REAL final-report renderer -- NOT real S3. Opt-in, deliberately not named `test_*` (moto is not a declared
dependency; see w6_emulated_s3_checks.py): run with
    pytest -o python_files='w6_*.py' clinical/tests/w6_emulated_release_real_renderer.py
in an environment that has `moto`, with a scratch PostgreSQL (CLINICAL_TEST_DSN, CLINICAL_TEST_DB_DISPOSABLE=1).

The composed release path of test_release_to_patient_end_to_end.py, but with an Object-Lock bucket (moto) behind the store and the real renderer
(`geper/report/final_render_cli.py`) producing the signed artefacts, so that what the in-memory double and the fake renderer cannot show is shown:
the three artefacts are really rendered, written with a lock and a version id, read back and verified, and the patient then sees the report.

WHAT THIS DOES NOT PROVE: real Amazon S3 behaviour (moto accepts a wrong checksum, honours governance bypass, evaluates no IAM or bucket policy; see
w6_emulated_s3_checks.py for the asserted differences), KMS, or anything about the real analysis engine (the result documents are synthetic).
"""

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402

from clinical import artifact_store as astore  # noqa: E402
from clinical.data_access import PATIENT_SUMMARY_ENV, DataAccess  # noqa: E402
from clinical.tests.test_patient_report_summary import _get, _summary_url  # noqa: E402
from clinical.tests.test_release_to_patient_end_to_end import _prepare, _reports  # noqa: E402
from clinical.tests.test_w136_trends_retraction import (  # noqa: E402,F401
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


@pytest.fixture()
def moto_store(monkeypatch):
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE", "AWS_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")  # India: not failing today (nothing here imports
    # `clinical.app`, so the residency guard never runs), but the emulator client hardcodes its own region, so
    # matching the platform's posture costs nothing and removes the trap for whoever next imports the app here.
    with moto.mock_aws():
        bucket = "release-e2e-bucket"
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        store = astore.S3ObjectStore(bucket=bucket, lock_mode="GOVERNANCE", prefix="", region="us-east-1")
        monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store, 1))
        yield store, bucket


# One run with no variants, and one with a single variant of the shape the engine writes (the minimal document the report tests in
# geper/tests/test_report_generated_vs_pdf_rendered.py use): synthetic, not engine output.
RUN_DOCUMENTS = {
    "no_variants": {"variants": [], "run_complete": True, "assembly": "GRCh38"},
    "one_engine_shaped_variant": {
        "geper_version": "test",
        "input_vcf": "test.vcf",
        "assembly": "GRCh38",
        "vcf_samples": ["SAMPLE01"],
        "run_complete": True,
        "variant_count": 1,
        "variants": [
            {
                "variant": {"chrom": "17", "pos": 43106534, "ref": "C", "alt": "A"},
                "candidate_interpretation": {
                    "executive_summary": "Synthetic summary for the release end-to-end check.",
                    "acmg_classification": {"classification": "Pathogenic", "triggered_criteria": []},
                    "confidence": {"pending": False, "label": "High"},
                    "supporting_evidence": [],
                    "limitations": [],
                },
            }
        ],
    },
}


@pytest.mark.parametrize("run_document", RUN_DOCUMENTS.values(), ids=RUN_DOCUMENTS.keys())
def test_real_renderer_and_a_locked_bucket_then_the_patient_sees_the_report(
    client, dao, conn, world, vcf, moto_store, monkeypatch, run_document
):
    from clinical import final_report

    assert final_report.renderer_available(), "the repository's report renderer is not where the service looks for it"
    store, bucket = moto_store
    # The shared fixture's one variant is a stub, not an engine-shaped variant (the real renderer reads fields the engine writes). The real engine cannot
    # run here, so this run has NO variants: the renderer's no-variant path, with the result documents still present.
    from clinical.tests import test_w136_trends_retraction as w136

    monkeypatch.setattr(w136, "RUN_DOCUMENT", run_document)
    org = world["a"]
    ids, approver = _prepare(dao, conn, org, vcf)
    rid = ids["report_id"]
    monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")

    record = dao.finalise_report(approver, rid)
    assert record["created"] is True
    dao.seal_patient_summary(approver, rid)
    dao.release_report(approver, rid)
    conn.commit()

    s3 = boto3.client("s3", region_name="us-east-1")
    versions = s3.list_object_versions(Bucket=bucket).get("Versions", [])
    assert len(versions) == 3, [v["Key"] for v in versions]  # results JSON, full PDF, short PDF
    for v in versions:
        head = s3.head_object(Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])
        assert head["ObjectLockMode"] == "GOVERNANCE" and head["ObjectLockRetainUntilDate"]
    heads = [s3.get_object(Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])["Body"].read(5) for v in versions]
    assert sorted(h == b"%PDF-" for h in heads) == [False, True, True], heads  # two real PDFs and the results JSON

    cookie = _portal_login(client, org["org_id"], org["first_email"])
    assert [r["report_id"] for r in _reports(client, cookie)] == [str(rid)]
    assert _get(client, cookie, _summary_url(ids)).status_code == 200
