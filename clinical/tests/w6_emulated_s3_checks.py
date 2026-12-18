"""
EMULATED S3 (moto, in process) -- NOT real S3. Opt-in checks, deliberately NOT named `test_*`: `moto` is not a declared dependency of the
repository (clinical/requirements.txt pins boto3 only), and the clinical suite turns every skip into a failure, so these run through
`scripts/run_emulated_s3_checks.sh` (or `pytest -o python_files='w6_*.py' clinical/tests/w6_emulated_s3_checks.py`) in an environment that has
`moto` (and a scratch PostgreSQL for the disaster-recovery class).

What they prove, for GOVERNANCE and COMPLIANCE: object immutability, retention (extend-only), legal hold, checksum and read-back verification,
and the failure handling of every code path of `S3ObjectStore` / `verified_put` / `verified_read`, with ERROR INJECTION (a client wrapper that
returns what a misbehaving or failing service would): checksum mismatch, version-id mismatch, no version id, retention shorter than required,
legal hold, truncated body, throttling, access denied. The disaster-recovery class runs `scripts/dr_verify_artifacts.py` against a real scratch
PostgreSQL and a moto bucket pair.

KNOWN EMULATOR DIFFERENCES (each is asserted as such below, never hidden): moto accepts a wrong `ChecksumSHA256` (real S3: BadDigest), accepts a raw
retention SHORTENING, honours `BypassGovernanceRetention` in GOVERNANCE, and evaluates no IAM or bucket policy.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import pathlib
import subprocess
import sys
import uuid

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from clinical import artifact_store as astore  # noqa: E402
from clinical.artifact_store import (  # noqa: E402
    ArtifactObjectCorrupt,
    ArtifactObjectMissing,
    ArtifactRetentionError,
    ArtifactStoreUnavailable,
    S3ObjectStore,
    sha256_hex,
    verified_put,
    verified_read,
)
from clinical.tests.artifact_store_contract import BODY, FAR, FARTHER, ArtifactStoreContract  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
S3_DIR = ROOT / "docs" / "review" / "s3"
MODES = ["GOVERNANCE", "COMPLIANCE"]


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")  # India: not failing today (nothing here imports
    # `clinical.app`, so the residency guard never runs), but the emulator client hardcodes its own region, so
    # matching the platform's posture costs nothing and removes the trap for whoever next imports the app here.
    monkeypatch.delenv("AWS_CA_BUNDLE", raising=False)
    with moto.mock_aws():
        yield


def raw_client():
    return boto3.client("s3", region_name="us-east-1")


def new_bucket(lock=True, versioning=True):
    c = raw_client()
    b = "w6-" + uuid.uuid4().hex[:16]
    if lock:
        c.create_bucket(Bucket=b, ObjectLockEnabledForBucket=True)
    else:
        c.create_bucket(Bucket=b)
        if versioning:
            c.put_bucket_versioning(Bucket=b, VersioningConfiguration={"Status": "Enabled"})
    return b


class FaultClient:
    """Wraps a boto3 client; `hooks[operation](real_call, **kwargs)` replaces an operation. Models what a failing or lying service returns."""

    def __init__(self, inner, hooks=None):
        self._inner = inner
        self.hooks = hooks or {}
        self.calls = []

    def __getattr__(self, name):
        real = getattr(self._inner, name)
        if not callable(real):
            return real

        def call(**kwargs):
            self.calls.append(name)
            hook = self.hooks.get(name)
            return hook(real, **kwargs) if hook else real(**kwargs)

        return call


def client_error(code, op="PutObject", status=400):
    return ClientError(
        {"Error": {"Code": code, "Message": "injected"}, "ResponseMetadata": {"HTTPStatusCode": status}}, op
    )


# ─────────────────────────────────────────────────────────────────────────────
# the repository contract and the V3 behaviours, in both modes
# ─────────────────────────────────────────────────────────────────────────────


class _Contract(ArtifactStoreContract):
    MODE = "GOVERNANCE"

    def make_store(self):
        return S3ObjectStore(new_bucket(), self.MODE, prefix="contract-" + uuid.uuid4().hex, client=raw_client())


class TestEmulatedGovernanceMeetsTheContract(_Contract):
    MODE = "GOVERNANCE"


class TestEmulatedComplianceMeetsTheContract(_Contract):
    MODE = "COMPLIANCE"


@pytest.mark.parametrize("mode", MODES)
class TestObjectImmutabilityAndRetention:
    def store(self, mode):
        b = new_bucket()
        return b, S3ObjectStore(b, mode, client=raw_client())

    def test_the_lock_is_recorded_on_the_version_and_a_version_delete_is_refused(self, mode):
        b, st = self.store(mode)
        o = verified_put(st, "k/a", BODY, FAR)
        head = raw_client().head_object(Bucket=b, Key="k/a", VersionId=o.version_id)
        assert head["ObjectLockMode"] == mode and head["ObjectLockRetainUntilDate"].year == 2040
        with pytest.raises(ClientError) as e:
            raw_client().delete_object(Bucket=b, Key="k/a", VersionId=o.version_id)
        assert e.value.response["Error"]["Code"] == "AccessDenied"
        assert st.read("k/a", o.version_id) == BODY

    def test_the_bypass_flag_removes_in_governance_only_a_documented_property_of_the_two_modes(self, mode):
        b, st = self.store(mode)
        o = verified_put(st, "k/a", BODY, FAR)
        try:
            raw_client().delete_object(Bucket=b, Key="k/a", VersionId=o.version_id, BypassGovernanceRetention=True)
            removed = True
        except ClientError:
            removed = False
        assert removed == (mode == "GOVERNANCE")
        if removed:
            with pytest.raises(ArtifactObjectMissing):
                verified_read(st, "k/a", o.version_id, sha256_hex(BODY), len(BODY))

    def test_a_legal_hold_blocks_removal_even_with_bypass_and_leaves_retention_alone(self, mode):
        b, st = self.store(mode)
        o = verified_put(st, "k/a", BODY, FAR)
        st.set_legal_hold("k/a", o.version_id, True)
        with pytest.raises(ClientError):
            raw_client().delete_object(Bucket=b, Key="k/a", VersionId=o.version_id, BypassGovernanceRetention=True)
        head = st.head("k/a", o.version_id)
        assert head.legal_hold is True and head.retain_until == FAR and head.lock_mode == mode
        st.extend_retention("k/a", o.version_id, FARTHER)  # extension while on hold is allowed
        assert st.head("k/a", o.version_id).retain_until == FARTHER
        st.set_legal_hold("k/a", o.version_id, False)
        assert st.head("k/a", o.version_id).legal_hold is False

    def test_a_shorter_retention_is_refused_by_the_client_guard_and_the_emulator_alone_would_accept_it(self, mode):
        b, st = self.store(mode)
        o = verified_put(st, "k/a", BODY, FARTHER)
        with pytest.raises(ArtifactRetentionError):
            st.extend_retention("k/a", o.version_id, FAR)
        assert st.head("k/a", o.version_id).retain_until == FARTHER
        # EMULATOR DIFFERENCE, stated: a raw shortening is ACCEPTED by moto (real S3 refuses it in COMPLIANCE, and in GOVERNANCE without the
        # bypass permission). This is why the client-side guard and the missing s3:BypassGovernanceRetention grant are both load-bearing.
        raw_client().put_object_retention(
            Bucket=b, Key="k/a", VersionId=o.version_id, Retention={"Mode": mode, "RetainUntilDate": FAR}
        )
        assert st.head("k/a", o.version_id).retain_until == FAR

    def test_an_overwrite_is_a_new_version_and_an_unversioned_delete_leaves_every_version_readable(self, mode):
        b, st = self.store(mode)
        a = verified_put(st, "k/a", BODY, FAR)
        d = verified_put(st, "k/a", BODY + b"2", FAR)
        assert a.version_id != d.version_id
        raw_client().delete_object(Bucket=b, Key="k/a")  # a delete marker only
        assert st.read("k/a", a.version_id) == BODY and st.read("k/a", d.version_id) == BODY + b"2"

    def test_a_bucket_without_lock_or_versioning_or_missing_is_refused_loudly(self, mode):
        for bucket in (new_bucket(lock=False, versioning=False), "w6-missing-" + uuid.uuid4().hex[:8]):
            st = S3ObjectStore(bucket, mode, client=raw_client())
            with pytest.raises(ArtifactStoreUnavailable):
                st.put_immutable("k/a", BODY, sha256_hex(BODY), FAR)

    def test_the_production_configuration_path_reaches_the_emulator_only_through_the_explicit_override(
        self, mode, monkeypatch
    ):
        """VF-11: the V3 version of this test relied on the ambient AWS_ENDPOINT_URL. Now: the explicit, pinned override (loopback) or nothing.
        In-process moto intercepts the real endpoint, so the explicit override is exercised in `run_emulated_s3_checks.sh` against a server."""
        b = new_bucket()
        env = {
            "CLINICAL_ARTIFACT_STORE": "s3",
            "CLINICAL_ARTIFACT_S3_BUCKET": b,
            "CLINICAL_ARTIFACT_S3_REGION": "us-east-1",
            "CLINICAL_ARTIFACT_LOCK_MODE": mode,
            "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS": "30",
        }
        settings = astore.settings_from_environment(env)
        o = verified_put(settings.store, "k/env", BODY, FAR)
        assert settings.store.head("k/env", o.version_id).lock_mode == mode
        with pytest.raises(astore.ArtifactStoreNotConfigured):
            astore.settings_from_environment({**env, "AWS_ENDPOINT_URL": "http://127.0.0.1:9"})


@pytest.mark.parametrize("mode", MODES)
class TestErrorInjectionOnEveryCodePath:
    def inject(self, mode, **hooks):
        b = new_bucket()
        fc = FaultClient(raw_client(), hooks)
        return b, fc, S3ObjectStore(b, mode, client=fc)

    # ── write ──
    def test_a_body_that_does_not_match_its_checksum_is_refused_before_any_request(self, mode):
        b, fc, st = self.inject(mode)
        with pytest.raises(ArtifactObjectCorrupt):
            st.put_immutable("k/a", BODY, sha256_hex(b"other"), FAR)
        assert fc.calls == []

    def test_the_servers_own_checksum_refusal_surfaces_as_unavailable_and_verified_put_stores_nothing_referenced(
        self, mode
    ):
        def bad_digest(real, **kw):
            raise client_error("BadDigest")  # what real S3 answers; moto cannot

        b, fc, st = self.inject(mode, put_object=bad_digest)
        with pytest.raises(ArtifactStoreUnavailable) as e:
            verified_put(st, "k/a", BODY, FAR)
        assert "BadDigest" in str(e.value) and "injected" not in str(e.value)
        assert not raw_client().list_object_versions(Bucket=b).get("Versions")

    def test_the_request_the_code_sends_carries_the_checksum_the_lock_and_the_retain_until(self, mode):
        seen = {}

        def spy(real, **kw):
            seen.update(kw)
            return real(**kw)

        b, fc, st = self.inject(mode, put_object=spy)
        verified_put(st, "k/a", BODY, FAR)
        assert (
            seen["ChecksumAlgorithm"] == "SHA256"
            and base64.b64decode(seen["ChecksumSHA256"]) == hashlib.sha256(BODY).digest()
        )
        assert seen["ObjectLockMode"] == mode and seen["ObjectLockRetainUntilDate"] == FAR

    def test_a_missing_or_null_version_id_is_refused(self, mode):
        for vid in (None, "null"):

            def put_without_version(real, _vid=vid, **kw):
                response = dict(real(**kw))
                if _vid is None:
                    response.pop("VersionId", None)
                else:
                    response["VersionId"] = _vid
                return response

            b, fc, st = self.inject(mode, put_object=put_without_version)
            with pytest.raises(ArtifactStoreUnavailable, match="version"):
                verified_put(st, "k/a", BODY, FAR)

    def test_a_version_id_that_names_ANOTHER_object_is_caught_by_the_read_back(self, mode):
        """The service answers the put with the version id of a DIFFERENT object (different bytes): the read-back by that id fails the hash."""
        b = new_bucket()
        other = S3ObjectStore(b, mode, client=raw_client())
        decoy = verified_put(other, "k/decoy", b"some other bytes", FAR)

        def wrong_version(real, **kw):
            response = dict(real(**kw))
            response["VersionId"] = decoy.version_id
            return response

        fc = FaultClient(
            raw_client(),
            {"put_object": wrong_version, "get_object": lambda real, **kw: real(**{**kw, "Key": "k/decoy"})},
        )
        st = S3ObjectStore(b, mode, client=fc)
        with pytest.raises(ArtifactObjectCorrupt):
            verified_put(st, "k/a", BODY, FAR)

    def test_a_version_id_that_does_not_exist_is_reported_missing(self, mode):
        def invented(real, **kw):
            response = dict(real(**kw))
            response["VersionId"] = "no-such-version-id"
            return response

        b, fc, st = self.inject(mode, put_object=invented)
        with pytest.raises(ArtifactObjectMissing):
            verified_put(st, "k/a", BODY, FAR)

    # ── read ──
    def test_a_truncated_body_and_a_flipped_bit_are_both_refused_on_read_and_on_read_back(self, mode):
        b, plain = new_bucket(), None
        plain = S3ObjectStore(b, mode, client=raw_client())
        o = verified_put(plain, "k/a", BODY, FAR)

        class _Body:
            def __init__(self, data):
                self._d = data

            def read(self):
                return self._d

        def truncated(real, **kw):
            r = dict(real(**kw))
            r["Body"] = _Body(r["Body"].read()[:-1])
            return r

        def flipped(real, **kw):
            data = bytearray(real(**kw)["Body"].read())
            data[0] ^= 1
            return {"Body": _Body(bytes(data))}

        for hook in (truncated, flipped):
            st = S3ObjectStore(b, mode, client=FaultClient(raw_client(), {"get_object": hook}))
            with pytest.raises(ArtifactObjectCorrupt):
                verified_read(st, "k/a", o.version_id, sha256_hex(BODY), len(BODY))
            with pytest.raises(ArtifactObjectCorrupt):
                verified_put(st, "k/b", BODY, FAR)

    @pytest.mark.parametrize(
        "code", ["SlowDown", "InternalError", "RequestTimeout", "AccessDenied", "ServiceUnavailable"]
    )
    def test_every_service_failure_is_a_loud_unavailable_that_leaks_nothing(self, mode, code):
        def boom(real, **kw):
            raise client_error(code, status=503)

        for op, call in (
            ("put_object", lambda st: st.put_immutable("k/a", BODY, sha256_hex(BODY), FAR)),
            ("get_object", lambda st: st.read("k/a", "v")),
            ("head_object", lambda st: st.head("k/a", "v")),
            ("put_object_legal_hold", lambda st: st.set_legal_hold("k/a", "v", True)),
            ("list_object_versions", lambda st: list(st.list_versions("k/"))),
        ):
            b, fc, st = self.inject(mode, **{op: boom})
            with pytest.raises(ArtifactStoreUnavailable) as e:
                call(st)
            assert code in str(e.value) and "injected" not in str(e.value)

    def test_extend_retention_refuses_when_the_store_reports_a_later_lock_and_when_the_put_fails(self, mode):
        b = new_bucket()
        plain = S3ObjectStore(b, mode, client=raw_client())
        o = verified_put(plain, "k/a", BODY, FARTHER)

        def fail(real, **kw):
            raise client_error("AccessDenied", "PutObjectRetention", 403)

        st = S3ObjectStore(b, mode, client=FaultClient(raw_client(), {"put_object_retention": fail}))
        with pytest.raises(ArtifactRetentionError):
            st.extend_retention("k/a", o.version_id, FAR)  # shorter: refused before any request
        with pytest.raises(ArtifactStoreUnavailable):
            st.extend_retention(
                "k/a", o.version_id, FARTHER + dt.timedelta(days=1)
            )  # the bypass-less principal's real-world failure
        assert plain.head("k/a", o.version_id).retain_until == FARTHER

    def test_listing_follows_pagination_and_a_failure_mid_listing_is_loud(self, mode):
        b = new_bucket()
        plain = S3ObjectStore(b, mode, client=raw_client())
        for i in range(5):
            verified_put(plain, f"p/{i}", BODY + bytes([i]), FAR)
        pages = {"n": 0}

        def small_pages(real, **kw):
            pages["n"] += 1
            if pages["n"] == 3:
                raise client_error("InternalError", "ListObjectVersions", 500)
            return real(**{**kw, "MaxKeys": 2})

        st = S3ObjectStore(b, mode, client=FaultClient(raw_client(), {"list_object_versions": small_pages}))
        with pytest.raises(ArtifactStoreUnavailable):
            list(st.list_versions("p/"))
        pages["n"] = 100
        assert len(list(st.list_versions("p/"))) == 5


class TestTheShippedPoliciesValidateInMotoIam:
    def test_identity_policies_are_accepted_by_moto_iam(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "w6_policy_calls", ROOT / "clinical" / "tests" / "test_w6_s3_policy_and_calls.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        iam = boto3.client("iam", region_name="us-east-1")
        for name in ("application_principal_policy.json", "auditor_doctor_policy.json"):
            iam.create_policy(PolicyName=name.split(".")[0], PolicyDocument=json.dumps(mod.load(name)))
        s3 = raw_client()
        b = new_bucket()
        s3.put_bucket_policy(Bucket=b, Policy=json.dumps(mod.load("bucket_policy.json")).replace(mod.BUCKET, b))
        assert json.loads(s3.get_bucket_policy(Bucket=b)["Policy"])["Statement"]

    def test_a_syntactically_broken_policy_is_rejected_by_moto(self):
        iam = boto3.client("iam", region_name="us-east-1")
        with pytest.raises(ClientError):
            iam.create_policy(
                PolicyName="bad",
                PolicyDocument=json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [{"Effect": "Maybe", "Action": "s3:GetObject", "Resource": "*"}],
                    }
                ),
            )


# ─────────────────────────────────────────────────────────────────────────────
# the doctor and the runner against the emulator, the shipped configuration applied
# ─────────────────────────────────────────────────────────────────────────────


def apply_shipped_configuration(bucket):
    """What the infrastructure owner does with docs/review/s3/: applied to a moto bucket so the doctor can be shown a clean pass."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "w6_policy_calls", ROOT / "clinical" / "tests" / "test_w6_s3_policy_and_calls.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    s3 = raw_client()
    kms = boto3.client("kms", region_name="us-east-1")
    key_arn = kms.create_key()["KeyMetadata"]["Arn"]
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            k: True for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
        },
    )
    s3.put_bucket_ownership_controls(
        Bucket=bucket, OwnershipControls={"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [
                {
                    "ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": key_arn},
                    "BucketKeyEnabled": True,
                }
            ]
        },
    )
    # (before the policy: moto's logging setter reads the target bucket's policy and chokes on a string Principal)
    log_bucket = "w6-logs-" + uuid.uuid4().hex[:10]
    s3.create_bucket(Bucket=log_bucket)
    s3.put_bucket_acl(Bucket=log_bucket, ACL="log-delivery-write")
    s3.put_bucket_logging(
        Bucket=bucket, BucketLoggingStatus={"LoggingEnabled": {"TargetBucket": log_bucket, "TargetPrefix": "logs/"}}
    )
    policy = json.dumps(mod.load("bucket_policy.json")).replace(mod.BUCKET, bucket)
    s3.put_bucket_policy(Bucket=bucket, Policy=policy)
    s3.put_object_lock_configuration(
        Bucket=bucket,
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 7}},
        },
    )
    return key_arn


class TestTheDoctor:
    def run(self, bucket, **kw):
        sys.path.insert(0, str(ROOT / "scripts"))
        import importlib

        runner = importlib.import_module("run_artifact_store_contract")
        s3 = raw_client()
        return runner.run_doctor(
            s3,
            bucket,
            sts=boto3.client("sts", region_name="us-east-1"),
            kms=boto3.client("kms", region_name="us-east-1"),
            **kw,
        ), runner

    def test_a_bare_bucket_fails_exactly_where_the_checklist_says(self):
        checks, runner = self.run(new_bucket(), lock_mode="GOVERNANCE", staging_days=7)
        by = {c.ident: c.status for c in checks}
        assert by["bucket.versioning"] == "PASS" and by["bucket.object_lock"] == "PASS"
        for ident in ("bucket.public_access_block", "bucket.encryption", "bucket_policy"):
            assert by[ident] == "FAIL", ident
        assert runner.summarise(checks) == 1

    def test_a_bucket_without_object_lock_or_versioning_fails(self):
        checks, _ = self.run(new_bucket(lock=False, versioning=False))
        by = {c.ident: c.status for c in checks}
        assert by["bucket.object_lock"] == "FAIL" and by["bucket.versioning"] == "FAIL"

    def test_the_shipped_configuration_passes_and_nothing_was_written(self):
        b = new_bucket()
        apply_shipped_configuration(b)
        before = raw_client().list_object_versions(Bucket=b)
        checks, runner = self.run(b, lock_mode="GOVERNANCE", staging_days=7)
        failed = [(c.ident, c.detail) for c in checks if c.status == "FAIL"]
        assert not failed, failed
        assert raw_client().list_object_versions(Bucket=b).get("Versions") == before.get("Versions")
        assert runner.summarise(checks) in (0, 4)

    def test_a_mismatched_default_retention_and_a_lifecycle_expiry_are_failures(self):
        b = new_bucket()
        apply_shipped_configuration(b)
        raw_client().put_object_lock_configuration(
            Bucket=b,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 1}},
            },
        )
        raw_client().put_bucket_lifecycle_configuration(
            Bucket=b,
            LifecycleConfiguration={
                "Rules": [{"ID": "expire", "Status": "Enabled", "Filter": {"Prefix": ""}, "Expiration": {"Days": 30}}]
            },
        )
        checks, _ = self.run(b, lock_mode="GOVERNANCE", staging_days=7)
        by = {c.ident: c.status for c in checks}
        assert by["bucket.object_lock.default_retention"] == "FAIL" and by["bucket.lifecycle"] == "FAIL"

    def test_a_bucket_policy_without_the_denies_fails(self):
        b = new_bucket()
        apply_shipped_configuration(b)
        weak = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "x",
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:DeleteBucket",
                    "Resource": f"arn:aws:s3:::{b}",
                }
            ],
        }
        raw_client().put_bucket_policy(Bucket=b, Policy=json.dumps(weak))
        checks, _ = self.run(b)
        by = {c.ident: c.status for c in checks}
        assert by["bucket_policy.tls_only"] == "FAIL" and by["bucket_policy.deny.s3:DeleteObjectVersion"] == "FAIL"

    def test_a_missing_bucket_and_an_access_denied_read_are_named_not_crashed(self):
        checks, _ = self.run("w6-nonexistent-" + uuid.uuid4().hex[:6])
        assert any(c.ident == "bucket.exists" and c.status == "FAIL" for c in checks)

        def denied(real, **kw):
            raise client_error("AccessDenied", "GetBucketPolicy", 403)

        sys.path.insert(0, str(ROOT / "scripts"))
        import importlib

        runner = importlib.import_module("run_artifact_store_contract")
        checks = runner.run_doctor(FaultClient(raw_client(), {"get_bucket_policy": denied}), new_bucket())
        item = next(c for c in checks if c.ident == "bucket_policy")
        assert item.status == "UNKNOWN" and item.needs == "s3:GetBucketPolicy"


class TestTheRunnerRefusals:
    def run_cli(self, *args, env=None):
        import os

        e = {k: v for k, v in os.environ.items() if k not in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3")}
        e.update({"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", **(env or {})})
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "run_artifact_store_contract.py"), *args],
            capture_output=True,
            text=True,
            env=e,
            timeout=120,
        )

    def test_an_ambient_endpoint_is_refused(self):
        done = self.run_cli("doctor", "--bucket", "x", env={"AWS_ENDPOINT_URL": "http://evil.example:9"})
        assert done.returncode == 2 and "REFUSED" in done.stderr and "AWS_ENDPOINT_URL" in done.stderr

    def test_contract_needs_the_confirmation_and_refuses_compliance_without_the_irreversible_flag(self):
        assert (
            self.run_cli(
                "contract", "--bucket", "x", "--lock-mode", "GOVERNANCE", "--confirm-disposable-bucket", "y"
            ).returncode
            == 2
        )
        done = self.run_cli(
            "contract", "--bucket", "x", "--lock-mode", "COMPLIANCE", "--confirm-disposable-bucket", "x"
        )
        assert done.returncode == 2 and "irreversible" in done.stderr
        assert (
            self.run_cli(
                "contract",
                "--bucket",
                "x",
                "--lock-mode",
                "GOVERNANCE",
                "--confirm-disposable-bucket",
                "x",
                "--retention-days",
                "400",
            ).returncode
            == 2
        )

    def test_a_non_loopback_emulated_endpoint_is_refused(self):
        done = self.run_cli("doctor", "--bucket", "x", "--emulated-endpoint", "http://s3.amazonaws.com")
        assert done.returncode == 2 and "loopback" in done.stderr

    def test_the_old_environment_only_invocation_is_gone(self):
        done = self.run_cli(env={"CLINICAL_TEST_S3_BUCKET": "x"})
        assert done.returncode == 2 and "usage" in done.stderr
