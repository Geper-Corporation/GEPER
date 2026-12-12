# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
EMULATED RUN of scripts/audit_anchor_rehearsal.py against moto (S3 + KMS in process) -- this proves the RUNNER's wiring and logic, and
NOTHING about real AWS: moto evaluates no IAM or bucket policy, its KMS is not AWS KMS, and it is not evidence for any acceptance criterion.
Opt-in (moto is not a declared dependency; the clinical suite turns skips into failures):
    pytest -o python_files='w6_*.py' clinical/tests/w6_emulated_rehearsal_runner_checks.py
needs moto and a scratch PostgreSQL. The IAM-dependent assertions are reported as SKIPPED (ok=None), never as passed.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402

from clinical import artifact_store as astore  # noqa: E402
from clinical.tests.audit_anchor_support import anchor_world, world  # noqa: E402,F401

BUCKET = "geper-rehearsal-emulated"
RUNNER = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "audit_anchor_rehearsal.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("audit_anchor_rehearsal", RUNNER)
    module = importlib.util.module_from_spec(spec)
    sys.modules["audit_anchor_rehearsal"] = module  # dataclasses resolve string annotations through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def emulated_ctx(world):
    runner = _load_runner()
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"}, ObjectLockEnabledForBucket=True)
        s3.put_object_lock_configuration(Bucket=BUCKET, ObjectLockConfiguration={"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 1}}})
        kms = boto3.client("kms", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
        key_ids = [kms.create_key(KeySpec="ECC_NIST_P256", KeyUsage="SIGN_VERIFY")["KeyMetadata"]["KeyId"] for _ in range(2)]
        store = astore.S3ObjectStore(bucket=BUCKET, lock_mode="COMPLIANCE", client=s3)
        store.store_id = "s3-emulated:" + BUCKET
        sealer, verifier = world.as_role("clinical_audit_anchor"), world.as_role("clinical_audit_verifier")
        ctx = runner.Ctx(
            real=False, deployment_id="rehearsal-emulated", bucket=BUCKET, retention_days=1, sealer_conn=sealer, verifier_conn=verifier,
            admin_conn=world.owner, sealer_store=store, verifier_store=store, kms=kms, kms_key_ids=key_ids,
            dba_s3=s3, dba_kms=kms, sealer_s3=s3, iam=None, iam_enforced=False,
        )
        yield runner, ctx
        sealer.close()
        verifier.close()


def test_the_runner_completes_every_step_against_the_emulator_and_labels_itself_not_evidence(emulated_ctx):
    runner, ctx = emulated_ctx
    runner.run_rehearsal(ctx)
    summary = runner.summarize(ctx)
    assert summary["label"] == "EMULATED / NOT EVIDENCE" and summary["real_infrastructure"] is False and summary["all_ok"] is False
    by_step = {e["step"]: e for e in ctx.evidence}
    assert summary["failed"] == [], {s: by_step[s] for s in summary["failed"]}
    # IAM is not evaluated by the emulator, so the DBA step reports SKIPPED (None) rather than a pass
    assert by_step["dba_cannot_modify_the_destination"]["ok"] is None
    for step in ("preflight_bucket", "preflight_kms", "kms_sign_and_independent_verify", "anchor_batches", "verifier_against_real_store",
                 "verifier_detects_tampering", "verifier_clean_after_restore", "unanchored_tail", "rotation_and_revocation", "outage_and_recovery"):
        assert by_step[step]["ok"] is True, by_step[step]


def test_the_plan_command_makes_no_network_call_and_the_run_refuses_without_the_guards(capsys):
    runner = _load_runner()
    assert runner.main(["plan"]) == 0
    assert "no network call" in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        runner.main(["run", "--confirm-account-id", "1", "--bucket", "prod-anchors", "--region", "ap-south-1", "--kms-key-id", "k", "--rehearsal-retention-days", "1",
                     "--profile-sealer", "a", "--profile-dba", "b", "--profile-verifier", "c", "--admin-dsn", "dbname=postgres",
                     "--sealer-dsn", "dbname=postgres", "--verifier-dsn", "dbname=postgres", "--evidence-out", "/dev/null"])
    assert "rehearsal" in str(refused.value)
