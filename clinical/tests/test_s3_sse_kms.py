"""QA audit BE-001 (storage part): the S3 artefact store can write every object with SSE-KMS under an explicit key. The bucket's own default encryption is audited by the separate auditor tooling, not by this runtime role. botocore's Stubber validates every request against the service model; nothing contacts AWS and no credential is used."""

import datetime as dt

import boto3
import pytest
from botocore.stub import Stubber

from clinical import artifact_store as store_module
from clinical.artifact_store import S3ObjectStore, settings_from_environment, sha256_hex

BODY = b"final artefact bytes"
FAR = dt.datetime(2099, 1, 1, tzinfo=dt.timezone.utc)
KEY = "arn:aws:kms:ap-south-1:111122223333:key/11111111-2222-3333-4444-555555555555"


def _s3():
    client = boto3.client("s3", region_name="ap-south-1", aws_access_key_id="stub", aws_secret_access_key="stub")  # noqa: S106
    return client, Stubber(client)


def _put_params(**extra):
    digest = sha256_hex(BODY)
    import base64

    return {
        "Bucket": "bkt",
        "Key": "k",
        "Body": BODY,
        "ContentType": "application/octet-stream",
        "ChecksumAlgorithm": "SHA256",
        "ChecksumSHA256": base64.b64encode(bytes.fromhex(digest)).decode(),
        "ObjectLockMode": "COMPLIANCE",
        "ObjectLockRetainUntilDate": FAR,
        **extra,
    }


def test_with_a_key_configured_the_write_asks_for_sse_kms_under_it():
    client, stub = _s3()
    store = S3ObjectStore("bkt", "COMPLIANCE", client=client, sse_kms_key_id=KEY)
    stub.add_response("put_object", {"VersionId": "v1"}, _put_params(ServerSideEncryption="aws:kms", SSEKMSKeyId=KEY))
    with stub:
        stored = store.put_immutable("k", BODY, sha256_hex(BODY), FAR)
    assert stored.version_id == "v1"


def test_without_a_key_the_write_is_exactly_what_it_was():
    client, stub = _s3()
    store = S3ObjectStore("bkt", "COMPLIANCE", client=client)
    stub.add_response("put_object", {"VersionId": "v1"}, _put_params())
    with stub:
        store.put_immutable("k", BODY, sha256_hex(BODY), FAR)


def test_the_key_comes_from_the_environment_and_blank_means_unset(monkeypatch):
    env = {
        store_module.STORE_ENV: "s3", store_module.BUCKET_ENV: "bkt", store_module.LOCK_MODE_ENV: "COMPLIANCE", store_module.STAGING_DAYS_ENV: "30",
    }  # fmt: skip
    assert settings_from_environment({**env, store_module.SSE_KMS_KEY_ENV: KEY}).store.sse_kms_key_id == KEY
    assert settings_from_environment({**env, store_module.SSE_KMS_KEY_ENV: "  "}).store.sse_kms_key_id is None
    assert settings_from_environment(env).store.sse_kms_key_id is None


@pytest.mark.parametrize("code", ["AccessDenied"])
def test_a_denied_put_is_still_mapped_not_leaked(code):
    client, stub = _s3()
    store = S3ObjectStore("bkt", "COMPLIANCE", client=client, sse_kms_key_id=KEY)
    stub.add_client_error("put_object", service_error_code=code)
    with stub, pytest.raises(store_module.ArtifactStoreUnavailable) as excinfo:
        store.put_immutable("k", BODY, sha256_hex(BODY), FAR)
    assert KEY not in str(excinfo.value)
