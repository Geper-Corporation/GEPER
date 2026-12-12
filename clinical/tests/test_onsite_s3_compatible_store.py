"""
ON-PREMISES REPORT STORE: `CLINICAL_ARTIFACT_STORE=s3-compatible` (MinIO or another S3-compatible service the hospital runs).

What is pinned here, without any network (client construction does not connect; every call goes through botocore's Stubber, which
validates the request against botocore's own S3 service model):

* configuration is explicit and refuses rather than guesses: an https endpoint with no path, query or credentials; the access key pair
  from FILE SECRETS only; an optional CA bundle that must exist; the same no-default lock mode and staging retention as Amazon S3; the
  on-premises settings are refused with the Amazon provider, and the ambient boto3 endpoint variables are still refused with both;
* the store identity names the endpoint (`s3-compatible:HOST:PORT/BUCKET/PREFIX`) so an on-site object is never recorded as Amazon's;
* before its first write the store reads the bucket's versioning and Object Lock configuration and writes NOTHING unless both are
  enabled; the check runs once per process after it passes and is never cached when it fails;
* every write still carries the lock mode, the retain-until date and the server-verified SHA-256, exactly as on Amazon S3;
* the credentials never appear in the store's repr or in a configuration error.

It does NOT prove that a particular MinIO release honours Object Lock: that is what
`scripts/run_artifact_store_contract.py contract --s3-compatible-endpoint ...` is for, run against the hospital's own service.
"""

import base64
import datetime as dt

import boto3
import pytest
from botocore.stub import Stubber

from clinical import artifact_store as astore
from clinical.artifact_store import (
    ArtifactStoreNotConfigured,
    ArtifactStoreUnavailable,
    S3CompatibleObjectStore,
    configuration_problem,
    settings_from_environment,
    sha256_hex,
)

FAR = dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc)
BODY = b"%PDF-1.7 on-site body"
ENDPOINT = "https://minio.hospital.internal:9000"
ACCESS = "onsite-access-key-id"
SECRET = "onsite-secret-access-key-value"  # noqa: S105 -- a test value


@pytest.fixture
def key_files(tmp_path):
    access = tmp_path / "access"
    secret = tmp_path / "secret"
    access.write_text(ACCESS + "\n", encoding="utf-8")
    secret.write_text(SECRET + "\n", encoding="utf-8")
    return {
        "CLINICAL_ARTIFACT_S3_ACCESS_KEY_ID_FILE": str(access),
        "CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY_FILE": str(secret),
    }


@pytest.fixture
def env(key_files):
    return {
        "CLINICAL_ARTIFACT_STORE": "s3-compatible",
        "CLINICAL_ARTIFACT_S3_BUCKET": "signed-reports",
        "CLINICAL_ARTIFACT_S3_PREFIX": "geper",
        "CLINICAL_ARTIFACT_S3_ENDPOINT_URL": ENDPOINT,
        "CLINICAL_ARTIFACT_LOCK_MODE": "COMPLIANCE",
        "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS": "30",
        **key_files,
    }


class TestConfiguration:
    def test_a_complete_configuration_builds_the_on_site_store(self, env):
        settings = settings_from_environment(env)
        store = settings.store
        assert isinstance(store, S3CompatibleObjectStore)
        assert store.store_id == "s3-compatible:minio.hospital.internal:9000/signed-reports/geper"
        assert store.lock_mode == "COMPLIANCE" and settings.staging_retention_days == 30
        assert configuration_problem(env) is None

    def test_the_credentials_never_appear_in_the_store_repr(self, env):
        text = repr(settings_from_environment(env).store)
        assert ACCESS not in text and SECRET not in text

    def test_no_endpoint_is_refused(self, env):
        env.pop("CLINICAL_ARTIFACT_S3_ENDPOINT_URL")
        with pytest.raises(ArtifactStoreNotConfigured, match="CLINICAL_ARTIFACT_S3_ENDPOINT_URL"):
            settings_from_environment(env)

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://minio.hospital.internal:9000",  # plain http
            "https://minio.hospital.internal:9000/bucket",  # a path
            "https://user:pw@minio.hospital.internal:9000",  # credentials in the URL
            "https://minio.hospital.internal:9000?x=1",  # a query
            "minio.hospital.internal:9000",  # no scheme
            "ftp://minio.hospital.internal",
        ],
    )
    def test_an_unsafe_or_malformed_endpoint_is_refused(self, env, endpoint):
        env["CLINICAL_ARTIFACT_S3_ENDPOINT_URL"] = endpoint
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment(env)
        assert configuration_problem(env)

    def test_plain_http_on_loopback_is_refused_too_outside_a_test_harness(self, env):
        env["CLINICAL_ARTIFACT_S3_ENDPOINT_URL"] = "http://127.0.0.1:9000"
        with pytest.raises(ArtifactStoreNotConfigured, match="https"):
            settings_from_environment(env)

    @pytest.mark.parametrize("missing", ["CLINICAL_ARTIFACT_S3_ACCESS_KEY_ID_FILE", "CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY_FILE"])
    def test_a_missing_key_file_setting_is_refused_by_name(self, env, missing):
        env.pop(missing)
        with pytest.raises(ArtifactStoreNotConfigured, match=missing):
            settings_from_environment(env)

    def test_a_key_file_that_does_not_exist_is_refused_without_its_content(self, env, tmp_path):
        env["CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY_FILE"] = str(tmp_path / "nope")
        with pytest.raises(ArtifactStoreNotConfigured) as caught:
            settings_from_environment(env)
        assert SECRET not in str(caught.value)

    def test_a_missing_ca_bundle_file_is_refused(self, env, tmp_path):
        env["CLINICAL_ARTIFACT_S3_CA_BUNDLE"] = str(tmp_path / "missing-ca.pem")
        with pytest.raises(ArtifactStoreNotConfigured, match="CLINICAL_ARTIFACT_S3_CA_BUNDLE"):
            settings_from_environment(env)

    def test_an_existing_ca_bundle_is_accepted(self, env, tmp_path):
        ca = tmp_path / "hospital-ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        env["CLINICAL_ARTIFACT_S3_CA_BUNDLE"] = str(ca)
        assert isinstance(settings_from_environment(env).store, S3CompatibleObjectStore)

    def test_the_lock_mode_and_staging_retention_still_have_no_default(self, env):
        env.pop("CLINICAL_ARTIFACT_LOCK_MODE")
        env.pop("CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS")
        with pytest.raises(ArtifactStoreNotConfigured) as caught:
            settings_from_environment(env)
        assert "CLINICAL_ARTIFACT_LOCK_MODE" in str(caught.value)

    @pytest.mark.parametrize("ambient", ["AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"])
    def test_an_ambient_endpoint_is_still_refused(self, env, ambient):
        env[ambient] = "https://elsewhere.example"
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment(env)

    def test_the_test_only_override_is_refused_with_the_on_site_provider(self, env):
        env["CLINICAL_ARTIFACT_S3_TEST_ENDPOINT_URL"] = "http://127.0.0.1:5000"
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment(env)

    @pytest.mark.parametrize(
        "extra",
        [
            {"CLINICAL_ARTIFACT_S3_ENDPOINT_URL": ENDPOINT},
            {"CLINICAL_ARTIFACT_S3_CA_BUNDLE": "/etc/ssl/hospital.pem"},
            {"CLINICAL_ARTIFACT_S3_ACCESS_KEY_ID_FILE": "/run/secrets/a"},
            {"CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY": "x"},
        ],
    )
    def test_on_site_settings_are_refused_with_the_amazon_provider(self, extra):
        env = {
            "CLINICAL_ARTIFACT_STORE": "s3",
            "CLINICAL_ARTIFACT_S3_BUCKET": "b",
            "CLINICAL_ARTIFACT_LOCK_MODE": "GOVERNANCE",
            "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS": "7",
            **extra,
        }
        with pytest.raises(ArtifactStoreNotConfigured, match="s3-compatible"):
            settings_from_environment(env)

    def test_the_amazon_provider_is_unchanged(self):
        env = {
            "CLINICAL_ARTIFACT_STORE": "s3",
            "CLINICAL_ARTIFACT_S3_BUCKET": "b",
            "CLINICAL_ARTIFACT_LOCK_MODE": "GOVERNANCE",
            "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS": "7",
        }
        store = settings_from_environment(env).store
        assert type(store) is astore.S3ObjectStore and store.store_id == "s3:b"

    @pytest.mark.parametrize("kind", ["minio", "filesystem", "gcs"])
    def test_other_provider_names_are_still_refused(self, kind):
        with pytest.raises(ArtifactStoreNotConfigured):
            settings_from_environment({"CLINICAL_ARTIFACT_STORE": kind})

    def test_a_loopback_http_endpoint_is_an_emulator_only_under_the_test_pin(self, env, emulated_s3_endpoint_pin):
        env["CLINICAL_ARTIFACT_S3_ENDPOINT_URL"] = "http://127.0.0.1:9000"
        store = settings_from_environment(env).store
        assert store.store_id.startswith("s3-emulated:")


def _stubbed_store(lock_mode="COMPLIANCE"):
    client = boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name="us-east-1",
        aws_access_key_id="stub",
        aws_secret_access_key="stub",  # noqa: S106 -- never used for a call
    )
    store = S3CompatibleObjectStore("signed-reports", lock_mode, endpoint_url=ENDPOINT, prefix="geper", client=client)
    return store, Stubber(client)


def _expect_put(stub, key, mode, version="v-1"):
    digest = sha256_hex(BODY)
    stub.add_response(
        "put_object",
        {"VersionId": version},
        {
            "Bucket": "signed-reports",
            "Key": key,
            "Body": BODY,
            "ContentType": "application/octet-stream",
            "ChecksumAlgorithm": "SHA256",
            "ChecksumSHA256": base64.b64encode(bytes.fromhex(digest)).decode(),
            "ObjectLockMode": mode,
            "ObjectLockRetainUntilDate": FAR,
        },
    )


LOCKED = {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}


class TestTheBucketIsCheckedBeforeAnyWrite:
    def test_versioning_and_object_lock_enabled_lets_the_locked_write_through_and_is_checked_once(self):
        store, stub = _stubbed_store("GOVERNANCE")
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": "signed-reports"})
        stub.add_response("get_object_lock_configuration", LOCKED, {"Bucket": "signed-reports"})
        _expect_put(stub, "geper/final/a", "GOVERNANCE", "v-1")
        _expect_put(stub, "geper/final/b", "GOVERNANCE", "v-2")  # no second bucket check
        with stub:
            first = store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)
            second = store.put_immutable("final/b", BODY, sha256_hex(BODY), FAR)
        stub.assert_no_pending_responses()
        assert first.version_id == "v-1" and second.version_id == "v-2"
        assert first.store_id == "s3-compatible:minio.hospital.internal:9000/signed-reports/geper"

    @pytest.mark.parametrize("versioning", [{}, {"Status": "Suspended"}])
    def test_a_bucket_without_versioning_gets_no_write(self, versioning):
        store, stub = _stubbed_store()
        stub.add_response("get_bucket_versioning", versioning, {"Bucket": "signed-reports"})
        with stub, pytest.raises(ArtifactStoreUnavailable, match="versioning"):
            store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)
        stub.assert_no_pending_responses()  # nothing else was queued and nothing else was called

    def test_a_bucket_without_object_lock_gets_no_write(self):
        store, stub = _stubbed_store()
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": "signed-reports"})
        stub.add_client_error(
            "get_object_lock_configuration", service_error_code="ObjectLockConfigurationNotFoundError", http_status_code=404
        )
        with stub, pytest.raises(ArtifactStoreUnavailable, match="Object Lock"):
            store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)

    def test_a_lock_configuration_that_is_not_enabled_gets_no_write(self):
        store, stub = _stubbed_store()
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": "signed-reports"})
        stub.add_response("get_object_lock_configuration", {"ObjectLockConfiguration": {}}, {"Bucket": "signed-reports"})
        with stub, pytest.raises(ArtifactStoreUnavailable, match="Object Lock"):
            store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)

    def test_a_failed_check_is_not_cached(self):
        store, stub = _stubbed_store()
        stub.add_response("get_bucket_versioning", {"Status": "Suspended"}, {"Bucket": "signed-reports"})
        stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, {"Bucket": "signed-reports"})
        stub.add_response("get_object_lock_configuration", LOCKED, {"Bucket": "signed-reports"})
        _expect_put(stub, "geper/final/a", "COMPLIANCE")
        with stub:
            with pytest.raises(ArtifactStoreUnavailable):
                store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)
            assert store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR).version_id == "v-1"

    def test_an_access_error_on_the_check_is_unavailable_not_a_pass(self):
        store, stub = _stubbed_store()
        stub.add_client_error("get_bucket_versioning", service_error_code="AccessDenied", http_status_code=403)
        with stub, pytest.raises(ArtifactStoreUnavailable):
            store.put_immutable("final/a", BODY, sha256_hex(BODY), FAR)


class TestTheStoreItself:
    def test_it_has_no_delete_or_overwrite_surface(self):
        names = {n for n in dir(S3CompatibleObjectStore) if not n.startswith("_")}
        assert not {n for n in names if "delete" in n or "remove" in n or "overwrite" in n or "bypass" in n}

    def test_without_an_injected_client_it_requires_https_and_explicit_credentials(self):
        with pytest.raises(ValueError, match="https"):
            S3CompatibleObjectStore("b", "COMPLIANCE", endpoint_url="http://minio:9000", access_key_id="a", secret_access_key="s")
        with pytest.raises(ValueError, match="access key"):
            S3CompatibleObjectStore("b", "COMPLIANCE", endpoint_url=ENDPOINT)

    def test_reads_and_retention_go_to_the_explicit_endpoint_with_the_version_pinned(self):
        store, stub = _stubbed_store()

        class _Body:
            def read(self):
                return BODY

        stub.add_response(
            "get_object", {"Body": _Body()}, {"Bucket": "signed-reports", "Key": "geper/final/a", "VersionId": "v-1"}
        )
        with stub:
            assert store.read("final/a", "v-1") == BODY
        assert store._s3().meta.endpoint_url == ENDPOINT


class TestAMalformedVersionIdIsMissingNotAnOutage:
    """MinIO answers a version id it cannot parse with 400 InvalidArgument, not NoSuchVersion (scripts/run_minio_contract.sh,
    first real-MinIO run). That names no existing version, so it is 'missing'; any other InvalidArgument stays 'unavailable'."""

    def test_an_unparseable_version_id_reads_as_missing(self):
        store, stub = _stubbed_store()
        stub.add_client_error(
            "get_object", service_error_code="InvalidArgument", service_message="Invalid version id specified",
            http_status_code=400, expected_params={"Bucket": "signed-reports", "Key": "geper/final/a", "VersionId": "v-nope"},
        )
        with stub, pytest.raises(astore.ArtifactObjectMissing):
            store.read("final/a", "v-nope")

    def test_an_invalid_argument_about_something_else_is_still_unavailable(self):
        store, stub = _stubbed_store()
        stub.add_client_error(
            "get_object", service_error_code="InvalidArgument", service_message="Invalid range",
            http_status_code=400, expected_params={"Bucket": "signed-reports", "Key": "geper/final/a", "VersionId": "v-1"},
        )
        with stub, pytest.raises(astore.ArtifactStoreUnavailable):
            store.read("final/a", "v-1")


class TestTheOnSiteProviderAddsOnlyReadOnlyBucketChecks:
    """The on-site class reuses every object call of the Amazon provider; the only S3 operations it adds are two bucket reads."""

    def test_the_operations_the_subclass_names_are_the_two_bucket_reads(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(S3CompatibleObjectStore))
        named = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "_call" and node.args and isinstance(node.args[0], ast.Constant):
                    named.add(node.args[0].value)
                elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call):
                    inner = func.value.func
                    if isinstance(inner, ast.Attribute) and inner.attr == "_s3":
                        named.add(func.attr)
        assert named == {"get_bucket_versioning", "get_object_lock_configuration"}, named
        assert not [n for n in named if "delete" in n or "put" in n or "bypass" in n.lower()]
