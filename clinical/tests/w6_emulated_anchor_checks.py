# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
EMULATED S3 (moto, in process) for the AUDIT ANCHORS -- NOT real S3, and NOT evidence that a production bucket is immutable. Opt-in, named
`w6_*` like clinical/tests/w6_emulated_s3_checks.py because `moto` is not a declared dependency and the clinical suite turns skips into
failures:  pytest -o python_files='w6_*.py' clinical/tests/w6_emulated_anchor_checks.py  (needs moto and a scratch PostgreSQL).

What it adds over the in-memory tests: the REAL `S3ObjectStore` code path (boto3 requests, versioning, object lock headers, version ids,
list-versions, read-back) carries the anchors end to end, with the real verifier on top. KNOWN EMULATOR DIFFERENCES: moto evaluates no IAM
or bucket policy, so it cannot show that the database administrator's credentials are refused; it honours COMPLIANCE-mode deletes
(refuses them) but that is the emulator's behaviour, not AWS's.
"""

from __future__ import annotations

import datetime as dt

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from clinical import artifact_store as astore  # noqa: E402
from clinical import audit_anchor as core  # noqa: E402
from clinical import audit_anchor_service as svc  # noqa: E402
from clinical.tests.audit_anchor_support import DEPLOYMENT, anchor_world, keys, no_sleep, registry_for, settings_for, world  # noqa: E402,F401

BUCKET = "geper-audit-anchors-emulated"


@pytest.fixture()
def s3store():
    with moto.mock_aws():
        client = boto3.client("s3", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"}, ObjectLockEnabledForBucket=True)
        store = astore.S3ObjectStore(bucket=BUCKET, lock_mode="COMPLIANCE", client=client)
        store.store_id = "s3-emulated:" + BUCKET
        yield store, client


def test_the_real_s3_store_class_carries_anchors_end_to_end_and_the_verifier_finds_tampering(s3store, world, keys):
    store, client = s3store
    settings = settings_for(store)
    with world.as_role("clinical_audit_anchor") as sealer, world.as_role("clinical_audit_verifier") as verifier:
        world.add_rows(5)
        res = svc.run_cycle(sealer, settings, keys["key-1"]["signer"], sleep=no_sleep)
        assert res["published"] == 1 and res["failures"] == []
        world.add_rows(3)
        assert svc.run_cycle(sealer, settings, keys["key-1"]["signer"], sleep=no_sleep)["published"] == 1
        report = core.verify(verifier, store, registry_for(keys), DEPLOYMENT)
        assert report.exit_code == 0 and report.anchors_checked == 2 and "store_emulated" in {f.kind for f in report.findings}
        # a version exists, is locked, and has a version id
        [(key, version, _)] = [v for v in store.list_versions(core.object_key(DEPLOYMENT, 1))]
        head = store.head(key, version)
        assert head.lock_mode == "COMPLIANCE" and head.retain_until > dt.datetime.now(dt.timezone.utc)
        # a delete of the locked version is refused (by the emulator's lock; production proof needs the real bucket)
        with pytest.raises(ClientError):
            client.delete_object(Bucket=BUCKET, Key=key, VersionId=version)
        # an overwrite creates a NEW version rather than replacing: the verifier reports the conflict if it differs
        evil = core.build_envelope({**core.parse_envelope(store.read(key, version)).body, "row_count": 99}, b"x" * 64)
        client.put_object(Bucket=BUCKET, Key=key, Body=evil)
        after = core.verify(verifier, store, registry_for(keys), DEPLOYMENT)
        assert after.exit_code == 2
        assert {"signature_invalid"} & {f.kind for f in after.findings}
        # and the database is checked against the good anchor regardless
        world.bypass("DELETE FROM public.audit_log WHERE log_id = 2")
        assert "rows_deleted" in {f.kind for f in core.verify(verifier, store, registry_for(keys), DEPLOYMENT).findings}
