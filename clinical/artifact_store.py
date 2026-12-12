"""
clinical/artifact_store.py
──────────────────────────
D-07 (founder decision): the FINAL signed artefacts (the signed results JSON and the full and short PDFs) live in IMMUTABLE,
VERSIONED OBJECT STORAGE with OBJECT LOCK; their SHA-256 hashes, sizes and object references live in PostgreSQL. This module is the
provider-independent seam between the two.

WHAT THE INTERFACE GUARANTEES, AND WHAT IT DELIBERATELY LACKS
  * There is NO delete method and NO overwrite method. "No application-level delete permission for signed artefacts" is therefore
    structural: nothing in this service can be asked to remove or replace a stored object, and a provider implementation must not
    grant its credentials delete or bypass rights either (see docs/review/RPT01_D07_OBJECT_STORAGE_DESIGN.md).
  * Every write is VERIFIED by `verified_put`: the object is written with a lock, then READ BACK BY ITS VERSION ID and re-hashed in
    this process; a mismatch raises and the caller commits nothing.
  * Every read is VERIFIED by `verified_read` against the hash and size recorded in PostgreSQL; a mismatch raises and nothing is
    served.
  * Retention can only be EXTENDED, never shortened, through this interface.
  * A legal hold can be set and cleared through this interface; WHO may do so is decided by the data layer, not here.

PROVIDERS
  * `InMemoryObjectStore` -- tests only. Models versioning, retention (extend-only) and legal hold; it has a clearly named
    `tamper_for_test` helper that models an operator with storage-admin access, to prove corruption is DETECTED.
  * `S3ObjectStore` -- the initial cloud implementation (Amazon S3 Object Lock). Its request shapes are validated against botocore's
    own service model in the tests (no network). **It has not been exercised against a real bucket by this repository's tests.**
  * `S3CompatibleObjectStore` -- the ON-PREMISES provider (`CLINICAL_ARTIFACT_STORE=s3-compatible`): an S3-compatible service the
    hospital runs itself, such as MinIO, reached at ONE explicitly configured https endpoint with its own credentials (file secrets).
    It keeps every guarantee above: the same request shapes (lock mode and retain-until on every write, a server-verified SHA-256,
    versioned reads, extend-only retention, legal hold) and, before its first write, it CHECKS THE BUCKET ITSELF and refuses to write
    unless versioning and Object Lock are both enabled (`verify_bucket`). A service without Object Lock cannot be used: there is no
    weaker fallback. **Like the S3 provider it is claimed for a given service only after `scripts/run_artifact_store_contract.py
    contract --s3-compatible-endpoint ...` has passed against that service**; this repository's CI runs it against an emulator only.
  * No other provider is claimed. `S3ObjectStore` (Amazon) still takes no endpoint override; the only way to name an endpoint in
    production is the explicit `s3-compatible` provider, which records its endpoint in the store identity (`s3-compatible:HOST/BUCKET`)
    so an on-site object can never be mistaken for an Amazon S3 one.
    VF-11 (closed): that statement is now STRUCTURALLY true. boto3 reads `AWS_ENDPOINT_URL` / `AWS_ENDPOINT_URL_S3` (and the shared
    config file's endpoint settings) on its own, which used to redirect this store to any host with no code involved. Now (1) the
    client this class builds ignores every configured endpoint (`ignore_configured_endpoint_urls`), and (2) `settings_from_environment`
    REFUSES to build a store while either variable is set, and `/readyz` reports the service not ready (`configuration_problem`).
    Apart from the explicit `s3-compatible` provider, the only way to point the store at an emulator is the explicit, named, test-only
    `CLINICAL_ARTIFACT_S3_TEST_ENDPOINT_URL`, which is
    refused unless the module-level pin `TEST_ENDPOINT_OVERRIDE_ENABLED` is True (default False, no environment variable can set it,
    only the test suites and the emulator runner do), and which accepts only a loopback address.

OBJECT-LOCK MODE AND STAGING RETENTION ARE NOT DEFAULTED. Governance versus compliance mode is an undecided Legal/Privacy question and
the staging retention period is an undecided founder question; both must be set explicitly (`CLINICAL_ARTIFACT_LOCK_MODE`,
`CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS`) or the store is reported as not configured and finalising refuses (fail closed).
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as _datetime
import hashlib
import os
import threading
from typing import Dict, Iterable, List, Mapping, Optional, Protocol, Tuple, runtime_checkable

LOCK_MODES = ("GOVERNANCE", "COMPLIANCE")


class ArtifactStoreError(RuntimeError):
    """Base class: the object store could not do what was asked. Nothing was committed."""


class ArtifactStoreNotConfigured(ArtifactStoreError):
    """No store (or no explicit lock mode or staging retention) is configured: the final-artefact pipeline is unavailable."""


class ArtifactStoreUnavailable(ArtifactStoreError):
    """The store could not be reached or refused the request for a reason other than a missing object."""


class ArtifactObjectMissing(ArtifactStoreError):
    """The referenced object (or version) does not exist."""


class ArtifactObjectCorrupt(ArtifactStoreError):
    """The object exists but its bytes do not hash to the recorded SHA-256 (or its size differs)."""


class ArtifactRetentionError(ArtifactStoreError):
    """A retention change was refused (it would shorten a lock, or the store forbids it)."""


@dataclasses.dataclass(frozen=True)
class StoredObject:
    """What `put_immutable` returns and what PostgreSQL records: enough to fetch exactly these bytes again."""

    key: str
    version_id: str
    size: int
    sha256: str
    store_id: str
    lock_mode: str
    retain_until: _datetime.datetime


@dataclasses.dataclass(frozen=True)
class ObjectHead:
    size: int
    lock_mode: Optional[str]
    retain_until: Optional[_datetime.datetime]
    legal_hold: bool


@runtime_checkable
class FinalArtifactStore(Protocol):
    """The whole surface the service may use. There is no delete and no overwrite, by design."""

    store_id: str
    lock_mode: str

    def put_immutable(self, key: str, data: bytes, sha256: str, retain_until: _datetime.datetime) -> StoredObject: ...

    def read(self, key: str, version_id: str) -> bytes: ...

    def head(self, key: str, version_id: str) -> ObjectHead: ...

    def extend_retention(self, key: str, version_id: str, retain_until: _datetime.datetime) -> None: ...

    def set_legal_hold(self, key: str, version_id: str, on: bool) -> None: ...

    def list_versions(self, prefix: str) -> Iterable[Tuple[str, str, int]]: ...


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verified_put(store: FinalArtifactStore, key: str, data: bytes, retain_until: _datetime.datetime) -> StoredObject:
    """Write `data` with a lock, then READ IT BACK by version id and re-hash it here. Raises (the caller must commit nothing) when
    the read-back differs in size or hash. A failed verification leaves the object in the store (it cannot be removed through this
    interface); it is content-addressed and unreferenced, and the reconciler reports it as an orphan."""
    expected = sha256_hex(data)
    stored = store.put_immutable(key, data, expected, retain_until)
    if stored.version_id in (None, ""):
        raise ArtifactStoreUnavailable(f"the store returned no version id for {key}: versioning must be enabled")
    echoed = store.read(stored.key, stored.version_id)
    if len(echoed) != len(data) or sha256_hex(echoed) != expected:
        raise ArtifactObjectCorrupt(
            f"read-back of {stored.key} (version {stored.version_id}) does not match what was written"
        )
    return stored


def verified_read(
    store: FinalArtifactStore, key: str, version_id: str, expected_sha256: str, expected_size: int
) -> bytes:
    """Read exactly one version and prove it is the recorded one before any caller sees a byte."""
    data = store.read(key, version_id)
    if len(data) != expected_size or sha256_hex(data) != expected_sha256:
        raise ArtifactObjectCorrupt(f"object {key} (version {version_id}) does not match its recorded hash or size")
    return data


# ─────────────────────────────────────────────────────────────────────────────
# in-memory provider (tests)
# ─────────────────────────────────────────────────────────────────────────────


class InMemoryObjectStore:
    """A versioned, lock-honouring store for tests. Not a security boundary; it makes the contract executable."""

    def __init__(self, lock_mode: str = "COMPLIANCE", store_id: str = "memory:test") -> None:
        if lock_mode not in LOCK_MODES:
            raise ValueError(f"lock_mode must be one of {LOCK_MODES}")
        self.store_id = store_id
        self.lock_mode = lock_mode
        self._lock = threading.Lock()
        self._objects: Dict[Tuple[str, str], bytes] = {}
        self._retain: Dict[Tuple[str, str], _datetime.datetime] = {}
        self._hold: Dict[Tuple[str, str], bool] = {}
        self._counter = 0
        self.calls: List[str] = []  # an audit of what was asked, for tests
        self.fail_next: Optional[Exception] = None  # fault injection for the next put/read/extend/hold call

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error

    def put_immutable(self, key: str, data: bytes, sha256: str, retain_until: _datetime.datetime) -> StoredObject:
        self.calls.append(f"put {key}")
        self._maybe_fail()
        if sha256_hex(data) != sha256:  # what S3 does with a supplied checksum: refuse a body that does not match it
            raise ArtifactObjectCorrupt("the supplied checksum does not match the body")
        with self._lock:
            self._counter += 1
            version_id = f"v{self._counter}"
            self._objects[(key, version_id)] = bytes(data)
            self._retain[(key, version_id)] = retain_until
            self._hold[(key, version_id)] = False
        return StoredObject(key, version_id, len(data), sha256, self.store_id, self.lock_mode, retain_until)

    def read(self, key: str, version_id: str) -> bytes:
        self.calls.append(f"read {key}@{version_id}")
        self._maybe_fail()
        try:
            return self._objects[(key, version_id)]
        except KeyError as exc:
            raise ArtifactObjectMissing(f"no such object version: {key}@{version_id}") from exc

    def head(self, key: str, version_id: str) -> ObjectHead:
        if (key, version_id) not in self._objects:
            raise ArtifactObjectMissing(f"no such object version: {key}@{version_id}")
        return ObjectHead(
            len(self._objects[(key, version_id)]),
            self.lock_mode,
            self._retain[(key, version_id)],
            self._hold[(key, version_id)],
        )

    def extend_retention(self, key: str, version_id: str, retain_until: _datetime.datetime) -> None:
        self.calls.append(f"extend {key}@{version_id}")
        self._maybe_fail()
        if (key, version_id) not in self._objects:
            raise ArtifactObjectMissing(f"no such object version: {key}@{version_id}")
        current = self._retain[(key, version_id)]
        if retain_until < current:
            raise ArtifactRetentionError("retention can only be extended, never shortened")
        self._retain[(key, version_id)] = retain_until

    def set_legal_hold(self, key: str, version_id: str, on: bool) -> None:
        self.calls.append(f"hold {'on' if on else 'off'} {key}@{version_id}")
        self._maybe_fail()
        if (key, version_id) not in self._objects:
            raise ArtifactObjectMissing(f"no such object version: {key}@{version_id}")
        self._hold[(key, version_id)] = bool(on)

    def list_versions(self, prefix: str) -> Iterable[Tuple[str, str, int]]:
        return sorted((k, v, len(b)) for (k, v), b in self._objects.items() if k.startswith(prefix))

    # ---- NOT part of the interface: models an operator with storage-admin access, so tests can prove detection ----
    def tamper_for_test(self, key: str, version_id: str, new_bytes: Optional[bytes]) -> None:
        """Replace (or, with None, remove) a stored version out of band. A real lock would forbid this; the data layer must still
        DETECT it, and that is what the tests assert."""
        if new_bytes is None:
            self._objects.pop((key, version_id), None)
        else:
            self._objects[(key, version_id)] = new_bytes


# ─────────────────────────────────────────────────────────────────────────────
# Amazon S3 provider (initial cloud implementation)
# ─────────────────────────────────────────────────────────────────────────────


def _aws_error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code", ""))


def _aws_error_mentions_version(exc: Exception) -> bool:
    response = getattr(exc, "response", None) or {}
    error = response.get("Error") or {}
    return "version" in str(error.get("Message", "")).lower() or str(error.get("ArgumentName", "")).lower() == "versionid"


class S3ObjectStore:
    """Amazon S3 with Object Lock. The bucket must have versioning and Object Lock enabled; this class refuses to run if S3 does
    not return a version id. Takes NO endpoint override (see the module docstring): other providers are not claimed."""

    def __init__(
        self,
        bucket: str,
        lock_mode: str,
        prefix: str = "",
        client: object = None,
        region: Optional[str] = None,
        sse_kms_key_id: Optional[str] = None,
    ) -> None:
        if lock_mode not in LOCK_MODES:
            raise ValueError(f"lock_mode must be one of {LOCK_MODES}")
        if not bucket:
            raise ValueError("a bucket name is required")
        self.bucket = bucket
        self.lock_mode = lock_mode
        self.prefix = prefix.strip("/")
        self.store_id = f"s3:{bucket}" + (f"/{self.prefix}" if self.prefix else "")
        self._client = client
        self._region = region
        # QA audit BE-001: when set, every object is written with SSE-KMS under THIS key (an explicit customer-managed key, not the bucket default).
        self.sse_kms_key_id = (sse_kms_key_id or "").strip() or None

    def _encryption_arguments(self) -> dict:
        if not self.sse_kms_key_id:
            return {}
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.sse_kms_key_id}

    def _s3(self):
        if self._client is None:
            import boto3  # a declared runtime dependency (clinical/requirements.txt); imported lazily like bcrypt
            from botocore.config import Config

            # VF-11: never follow an endpoint taken from the environment or the shared config file; this class talks to Amazon S3 only.
            config = Config(ignore_configured_endpoint_urls=True)
            self._client = (
                boto3.client("s3", region_name=self._region, config=config) if self._region else boto3.client("s3", config=config)
            )
        return self._client

    def _full(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def _short(self, full_key: str) -> str:
        return full_key[len(self.prefix) + 1 :] if self.prefix else full_key

    def _call(self, name: str, **kwargs):
        try:
            return getattr(self._s3(), name)(**kwargs)
        except ArtifactStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 -- botocore's errors are mapped, never leaked with credentials in them
            code = _aws_error_code(exc)
            if code in ("NoSuchKey", "NoSuchVersion", "404", "NotFound"):
                raise ArtifactObjectMissing(f"no such object: {kwargs.get('Key')}") from None
            if code == "InvalidArgument" and kwargs.get("VersionId") and _aws_error_mentions_version(exc):
                # A version id the store cannot parse names no version that exists. MinIO (and Amazon S3) answer 400
                # InvalidArgument here, not NoSuchVersion; measured against MinIO by scripts/run_minio_contract.sh.
                raise ArtifactObjectMissing(f"no such object version: {kwargs.get('Key')}") from None
            raise ArtifactStoreUnavailable(f"S3 {name} failed ({code or type(exc).__name__})") from None

    def put_immutable(self, key: str, data: bytes, sha256: str, retain_until: _datetime.datetime) -> StoredObject:
        if sha256_hex(data) != sha256:
            raise ArtifactObjectCorrupt("the supplied checksum does not match the body")
        response = self._call(
            "put_object",
            Bucket=self.bucket,
            Key=self._full(key),
            Body=data,
            ContentType="application/octet-stream",
            # S3 verifies the body against this checksum and refuses the write on a mismatch: server-side verification on write
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode("ascii"),
            ObjectLockMode=self.lock_mode,
            ObjectLockRetainUntilDate=retain_until,
            **self._encryption_arguments(),
        )
        version_id = response.get("VersionId")
        if not version_id or version_id == "null":
            raise ArtifactStoreUnavailable(
                "S3 returned no version id: the bucket must have versioning (and Object Lock) enabled"
            )
        return StoredObject(key, str(version_id), len(data), sha256, self.store_id, self.lock_mode, retain_until)

    def read(self, key: str, version_id: str) -> bytes:
        response = self._call("get_object", Bucket=self.bucket, Key=self._full(key), VersionId=version_id)
        return response["Body"].read()

    def head(self, key: str, version_id: str) -> ObjectHead:
        response = self._call("head_object", Bucket=self.bucket, Key=self._full(key), VersionId=version_id)
        return ObjectHead(
            int(response.get("ContentLength", 0)),
            response.get("ObjectLockMode"),
            response.get("ObjectLockRetainUntilDate"),
            response.get("ObjectLockLegalHoldStatus") == "ON",
        )

    def extend_retention(self, key: str, version_id: str, retain_until: _datetime.datetime) -> None:
        head = self.head(key, version_id)
        if head.retain_until is not None and retain_until < head.retain_until:
            raise ArtifactRetentionError("retention can only be extended, never shortened")
        self._call(
            "put_object_retention",
            Bucket=self.bucket,
            Key=self._full(key),
            VersionId=version_id,
            Retention={"Mode": head.lock_mode or self.lock_mode, "RetainUntilDate": retain_until},
        )

    def set_legal_hold(self, key: str, version_id: str, on: bool) -> None:
        self._call(
            "put_object_legal_hold",
            Bucket=self.bucket,
            Key=self._full(key),
            VersionId=version_id,
            LegalHold={"Status": "ON" if on else "OFF"},
        )

    def list_versions(self, prefix: str) -> Iterable[Tuple[str, str, int]]:
        found: List[Tuple[str, str, int]] = []
        token: Dict[str, str] = {}
        while True:
            page = self._call("list_object_versions", Bucket=self.bucket, Prefix=self._full(prefix), **token)
            for item in page.get("Versions", []) or []:
                found.append((self._short(item["Key"]), str(item["VersionId"]), int(item.get("Size", 0))))
            if not page.get("IsTruncated"):
                return sorted(found)
            token = {"KeyMarker": page["NextKeyMarker"], "VersionIdMarker": page["NextVersionIdMarker"]}


# ─────────────────────────────────────────────────────────────────────────────
# S3-compatible provider (on-premises: MinIO or another service the hospital runs)
# ─────────────────────────────────────────────────────────────────────────────


class S3CompatibleObjectStore(S3ObjectStore):
    """An S3-compatible service with versioning and Object Lock, at ONE explicit endpoint (on-premises; MinIO is the intended one).

    Every write, read, retention and legal-hold call is the parent's, unchanged, so the immutability guarantees are the same request
    shapes as on Amazon S3. Three things differ, each on purpose:
      * the endpoint is explicit and https only (a hospital CA bundle may be named); it is never taken from the environment;
      * the credentials are explicit (an access key pair read from file secrets), never the ambient AWS credential chain, so an
        on-site deployment cannot quietly pick up some other account's keys;
      * before the FIRST write, `verify_bucket` reads the bucket's versioning and Object Lock configuration and refuses to write
        unless both are enabled. Amazon S3 rejects a locked write to a bucket without Object Lock by itself; an S3-compatible service
        is not trusted to do the same, so this is checked rather than assumed."""

    def __init__(
        self,
        bucket: str,
        lock_mode: str,
        endpoint_url: str,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        prefix: str = "",
        client: object = None,
        region: Optional[str] = None,
        ca_bundle: Optional[str] = None,
        sse_kms_key_id: Optional[str] = None,
    ) -> None:
        super().__init__(bucket, lock_mode, prefix=prefix, client=client, region=region, sse_kms_key_id=sse_kms_key_id)
        import urllib.parse

        parsed = urllib.parse.urlparse(endpoint_url or "")
        if not parsed.hostname or parsed.scheme not in ("http", "https"):
            raise ValueError("an S3-compatible store needs an http(s) endpoint URL")
        if client is None and parsed.scheme != "https":
            raise ValueError("an S3-compatible store must be reached over https")
        if client is None and not (access_key_id and secret_access_key):
            raise ValueError("an S3-compatible store needs an explicit access key id and secret access key")
        self.endpoint_url = endpoint_url
        self.endpoint_host = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._ca_bundle = (ca_bundle or "").strip() or None
        self.store_id = f"s3-compatible:{self.endpoint_host}/{bucket}" + (f"/{self.prefix}" if self.prefix else "")
        self._bucket_verified = False
        self._verify_lock = threading.Lock()

    def __repr__(self) -> str:  # never shows the credentials
        return f"S3CompatibleObjectStore({self.store_id!r}, lock_mode={self.lock_mode!r})"

    def _s3(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            config = Config(
                ignore_configured_endpoint_urls=True,  # the explicit endpoint below is the only one
                s3={"addressing_style": "path"},  # MinIO and most on-site services serve path-style; no wildcard DNS needed
                retries={"max_attempts": 3, "mode": "standard"},
            )
            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                region_name=self._region or "us-east-1",
                aws_access_key_id=self._access_key_id,
                aws_secret_access_key=self._secret_access_key,
                verify=self._ca_bundle if self._ca_bundle else True,  # TLS is always verified; a hospital CA may be named
                config=config,
            )
        return self._client

    def verify_bucket(self) -> None:
        """Refuse (ArtifactStoreUnavailable) unless the bucket has versioning AND Object Lock enabled. Read-only; runs once per
        process after it passes (a failure is never cached, so fixing the bucket needs no restart)."""
        if self._bucket_verified:
            return
        with self._verify_lock:
            if self._bucket_verified:
                return
            versioning = self._call("get_bucket_versioning", Bucket=self.bucket)
            if (versioning or {}).get("Status") != "Enabled":
                raise ArtifactStoreUnavailable(
                    f"bucket {self.bucket} on {self.endpoint_host} does not have versioning enabled: signed reports cannot be stored"
                )
            try:
                lock = self._s3().get_object_lock_configuration(Bucket=self.bucket)
            except Exception as exc:  # noqa: BLE001 -- mapped below, never leaked
                code = _aws_error_code(exc)
                if code not in ("ObjectLockConfigurationNotFoundError", "ObjectLockConfigurationNotFound", "404", "NotFound"):
                    raise ArtifactStoreUnavailable(
                        f"S3 get_object_lock_configuration failed ({code or type(exc).__name__})"
                    ) from None
                lock = {}
            enabled = ((lock or {}).get("ObjectLockConfiguration") or {}).get("ObjectLockEnabled")
            if enabled != "Enabled":
                raise ArtifactStoreUnavailable(
                    f"bucket {self.bucket} on {self.endpoint_host} does not have Object Lock enabled: create it with object locking "
                    "(for MinIO: `mc mb --with-lock`); signed reports cannot be stored without it"
                )
            self._bucket_verified = True

    def put_immutable(self, key: str, data: bytes, sha256: str, retain_until: _datetime.datetime) -> StoredObject:
        self.verify_bucket()
        return super().put_immutable(key, data, sha256, retain_until)


# ─────────────────────────────────────────────────────────────────────────────
# configuration (explicit; nothing is defaulted that the founder has not decided)
# ─────────────────────────────────────────────────────────────────────────────

STORE_ENV = "CLINICAL_ARTIFACT_STORE"  # "s3"
BUCKET_ENV = "CLINICAL_ARTIFACT_S3_BUCKET"
PREFIX_ENV = "CLINICAL_ARTIFACT_S3_PREFIX"
REGION_ENV = "CLINICAL_ARTIFACT_S3_REGION"
SSE_KMS_KEY_ENV = "CLINICAL_ARTIFACT_S3_SSE_KMS_KEY_ID"  # optional; unset: objects use the bucket's default encryption, whatever the operator set
LOCK_MODE_ENV = "CLINICAL_ARTIFACT_LOCK_MODE"  # no default: governance versus compliance is undecided
STAGING_DAYS_ENV = "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS"  # no default: the period is the founder's to set
# ON-PREMISES (`CLINICAL_ARTIFACT_STORE=s3-compatible`): the explicit endpoint, an optional hospital CA bundle, and an access key pair
# read from FILE SECRETS (the `_FILE` form; clinical/secret_files.py). Each is refused when the provider is plain `s3`.
ENDPOINT_ENV = "CLINICAL_ARTIFACT_S3_ENDPOINT_URL"
CA_BUNDLE_ENV = "CLINICAL_ARTIFACT_S3_CA_BUNDLE"
ACCESS_KEY_ENV = "CLINICAL_ARTIFACT_S3_ACCESS_KEY_ID"
SECRET_KEY_ENV = "CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY"
PROVIDERS = ("s3", "s3-compatible")

# VF-11: endpoint selection is EXPLICIT. Ambient boto3 endpoint variables are refused; the one named, test-only override is refused
# unless the test pin below is on.
AMBIENT_ENDPOINT_ENVS = ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3")
TEST_ENDPOINT_ENV = "CLINICAL_ARTIFACT_S3_TEST_ENDPOINT_URL"
# PRODUCTION DEFAULT: False. No environment variable reads or sets this. It is turned on only by the test suites' conftest pins
# (clinical/tests/conftest.py, geper/api/tests/conftest.py) and by `scripts/run_artifact_store_contract.py --emulated-endpoint`.
TEST_ENDPOINT_OVERRIDE_ENABLED = False
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def emulator_client(endpoint_url: str, region: str = "us-east-1"):
    """A boto3 S3 client for a LOOPBACK emulator (moto). The only way in this code base to point S3 traffic at another endpoint.
    Refuses any non-loopback host, so a mistaken use cannot redirect traffic to a remote service. Test and runner use only."""
    import urllib.parse

    import boto3

    parsed = urllib.parse.urlparse(endpoint_url)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "") not in _LOOPBACK_HOSTS:
        raise ArtifactStoreNotConfigured(
            "a test endpoint override must be an http(s) URL on a loopback address (127.0.0.1, localhost, ::1)"
        )
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=region,
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID") or "testing",
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY") or "testing",
    )


def ambient_endpoint_problem(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """A sentence naming the ambient endpoint variable that is set, or None. A production configuration must not carry one."""
    env = os.environ if env is None else env
    present = [name for name in AMBIENT_ENDPOINT_ENVS if (env.get(name) or "").strip()]
    if present:
        return (
            "the process environment sets " + ", ".join(present) + ": boto3 would send artefact traffic to that endpoint. "
            "Unset it. The final-artefact store talks to Amazon S3, or to the one endpoint named explicitly by "
            + ENDPOINT_ENV
            + " with the on-premises provider; the single test-only override is "
            + TEST_ENDPOINT_ENV
            + " and it is refused outside the test suites."
        )
    return None


def require_no_endpoint_override(env: Optional[Mapping[str, str]] = None) -> None:
    """START-UP refusal (clinical/app.py calls it at import): a process that has the final-artefact store configured must not carry
    an ambient S3 endpoint override, nor the test-only override outside a test harness. Nothing configured: nothing to refuse."""
    env = os.environ if env is None else env
    if not (env.get(STORE_ENV) or "").strip():
        return
    problem = ambient_endpoint_problem(env)
    if not problem and (env.get(TEST_ENDPOINT_ENV) or "").strip() and not TEST_ENDPOINT_OVERRIDE_ENABLED:
        problem = f"{TEST_ENDPOINT_ENV} is set but this process is not a test harness: unset it (production uses Amazon S3 only)"
    if problem:
        raise ArtifactStoreNotConfigured(problem)


def configuration_problem(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """For `/readyz`: None when nothing is configured or the configuration is acceptable; otherwise why it is not. It does not
    touch the network. An ambient or test-only endpoint override in a production configuration is a not-ready condition."""
    env = os.environ if env is None else env
    if not (env.get(STORE_ENV) or "").strip():
        # not configured at all: the final-artefact pipeline is unavailable and says so itself; but a stray endpoint override is
        # still reported, because it would silently apply the moment the store is configured
        if (env.get(TEST_ENDPOINT_ENV) or "").strip() and not TEST_ENDPOINT_OVERRIDE_ENABLED:
            return f"{TEST_ENDPOINT_ENV} is set but this process is not a test harness: unset it"
        return ambient_endpoint_problem(env)
    try:
        settings_from_environment(env)
    except ArtifactStoreNotConfigured as exc:
        return str(exc)
    return None


@dataclasses.dataclass(frozen=True)
class ArtifactSettings:
    store: FinalArtifactStore
    staging_retention_days: int


def settings_from_environment(env: Optional[Mapping[str, str]] = None) -> Optional[ArtifactSettings]:
    """The configured store and staging retention, or None when NOTHING is configured. A partial or invalid configuration raises
    ArtifactStoreNotConfigured naming what is missing, so a half-configured deployment fails loudly instead of silently."""
    env = os.environ if env is None else env
    kind = (env.get(STORE_ENV) or "").strip().lower()
    if not kind:
        return None
    if kind not in PROVIDERS:
        raise ArtifactStoreNotConfigured(
            f"{STORE_ENV}={kind!r} is not a supported provider; supported: {', '.join(repr(p) for p in PROVIDERS)}"
        )
    if kind == "s3":
        stray = [name for name in (ENDPOINT_ENV, CA_BUNDLE_ENV) if (env.get(name) or "").strip()]
        stray += [n for n in (ACCESS_KEY_ENV, SECRET_KEY_ENV) for v in (n, n + "_FILE") if (env.get(v) or "").strip()]
        if stray:
            raise ArtifactStoreNotConfigured(
                "these settings belong to the on-premises provider and are refused with Amazon S3 "
                f"(set {STORE_ENV}=s3-compatible to use them): " + ", ".join(sorted(set(stray)))
            )
    missing = [name for name in (BUCKET_ENV, LOCK_MODE_ENV, STAGING_DAYS_ENV) if not (env.get(name) or "").strip()]
    if missing:
        raise ArtifactStoreNotConfigured(
            "the S3 artefact store needs explicit settings with no default: " + ", ".join(missing)
        )
    mode = env[LOCK_MODE_ENV].strip().upper()
    if mode not in LOCK_MODES:
        raise ArtifactStoreNotConfigured(f"{LOCK_MODE_ENV} must be one of {LOCK_MODES}")
    try:
        days = int(env[STAGING_DAYS_ENV].strip())
    except ValueError:
        days = 0
    if days <= 0:
        raise ArtifactStoreNotConfigured(f"{STAGING_DAYS_ENV} must be a positive whole number of days")
    ambient = ambient_endpoint_problem(env)
    if ambient:
        raise ArtifactStoreNotConfigured(ambient)
    test_endpoint = (env.get(TEST_ENDPOINT_ENV) or "").strip()
    region = (env.get(REGION_ENV) or "").strip() or None
    if test_endpoint and not TEST_ENDPOINT_OVERRIDE_ENABLED:
        raise ArtifactStoreNotConfigured(
            f"{TEST_ENDPOINT_ENV} is a test-only setting and this process is not a test harness: unset it (production uses Amazon S3 only)"
        )
    if kind == "s3-compatible":
        return ArtifactSettings(store=_s3_compatible_store(env, mode, region, test_endpoint), staging_retention_days=days)
    store = S3ObjectStore(
        bucket=env[BUCKET_ENV].strip(),
        lock_mode=mode,
        prefix=(env.get(PREFIX_ENV) or "").strip(),
        region=region,
        sse_kms_key_id=env.get(SSE_KMS_KEY_ENV),
        client=emulator_client(test_endpoint, region or "us-east-1") if test_endpoint else None,
    )
    if test_endpoint:
        # an emulated object can never be mistaken for a real one in the database: the recorded store identity says so
        store.store_id = "s3-emulated:" + store.store_id[len("s3:") :]
    return ArtifactSettings(store=store, staging_retention_days=days)


def _s3_compatible_store(
    env: Mapping[str, str], mode: str, region: Optional[str], test_endpoint: str
) -> "S3CompatibleObjectStore":
    """The on-premises store from explicit settings. The endpoint must be https (an http endpoint is accepted only as a loopback
    emulator while the test pin is on); the key pair is read from its file secrets and never appears in an error."""
    import urllib.parse

    from clinical import secret_files

    endpoint = (env.get(ENDPOINT_ENV) or "").strip()
    if test_endpoint:
        raise ArtifactStoreNotConfigured(f"{TEST_ENDPOINT_ENV} is for the Amazon S3 provider's tests; the on-premises provider uses {ENDPOINT_ENV}")
    if not endpoint:
        raise ArtifactStoreNotConfigured(f"the on-premises (s3-compatible) store needs {ENDPOINT_ENV}, for example https://minio.hospital.internal:9000")
    parsed = urllib.parse.urlparse(endpoint)
    if not parsed.hostname or parsed.scheme not in ("http", "https") or parsed.path not in ("", "/") or parsed.query or parsed.username:
        raise ArtifactStoreNotConfigured(f"{ENDPOINT_ENV} must be a plain https://HOST[:PORT] URL with no path, query or credentials")
    loopback_test = TEST_ENDPOINT_OVERRIDE_ENABLED and parsed.hostname in _LOOPBACK_HOSTS
    if parsed.scheme != "https" and not loopback_test:
        raise ArtifactStoreNotConfigured(f"{ENDPOINT_ENV} must use https: signed reports never travel over plain http")
    ca_bundle = (env.get(CA_BUNDLE_ENV) or "").strip() or None
    if ca_bundle and not os.path.isfile(ca_bundle):
        raise ArtifactStoreNotConfigured(f"{CA_BUNDLE_ENV} names a file that does not exist")
    try:
        access_key = secret_files.read(ACCESS_KEY_ENV, env)
        secret_key = secret_files.read(SECRET_KEY_ENV, env)
    except secret_files.SecretFileError as exc:
        raise ArtifactStoreNotConfigured(str(exc)) from None
    missing = [name + "_FILE" for name, value in ((ACCESS_KEY_ENV, access_key), (SECRET_KEY_ENV, secret_key)) if not value]
    if missing:
        raise ArtifactStoreNotConfigured("the on-premises (s3-compatible) store needs its access key pair as file secrets: " + ", ".join(missing))
    try:
        store = S3CompatibleObjectStore(
            bucket=env[BUCKET_ENV].strip(),
            lock_mode=mode,
            endpoint_url=endpoint,
            access_key_id=access_key,
            secret_access_key=secret_key,
            prefix=(env.get(PREFIX_ENV) or "").strip(),
            region=region,
            ca_bundle=ca_bundle,
            sse_kms_key_id=env.get(SSE_KMS_KEY_ENV),
            # a loopback emulator in tests only: http is then allowed, and the store identity says so
            client=emulator_client(endpoint, region or "us-east-1") if (loopback_test and parsed.scheme == "http") else None,
        )
    except ValueError as exc:
        raise ArtifactStoreNotConfigured(str(exc)) from None
    if loopback_test:
        # an emulated object can never be mistaken for a real one in the database: the recorded store identity says so
        store.store_id = "s3-emulated:" + store.store_id[len("s3-compatible:") :]
    return store


_CACHE_KEYS = (
    STORE_ENV, BUCKET_ENV, PREFIX_ENV, REGION_ENV, SSE_KMS_KEY_ENV, LOCK_MODE_ENV, STAGING_DAYS_ENV, TEST_ENDPOINT_ENV,
    ENDPOINT_ENV, CA_BUNDLE_ENV, ACCESS_KEY_ENV + "_FILE", SECRET_KEY_ENV + "_FILE", *AMBIENT_ENDPOINT_ENVS,
)
_settings_cache: Dict[Tuple[object, ...], Optional[ArtifactSettings]] = {}
_settings_cache_lock = threading.Lock()


def cached_settings_from_environment() -> Optional[ArtifactSettings]:
    """`settings_from_environment` for the process environment, built once per distinct configuration so a request does not
    construct a new storage client each time. A configuration error is never cached: it is raised again on the next call."""
    key = tuple(os.environ.get(name) for name in _CACHE_KEYS) + (TEST_ENDPOINT_OVERRIDE_ENABLED,)
    with _settings_cache_lock:
        if key in _settings_cache:
            return _settings_cache[key]
    settings = settings_from_environment()
    with _settings_cache_lock:
        _settings_cache[key] = settings
    return settings
