#!/usr/bin/env python3
"""
The infrastructure owner's tool for the final-artefact bucket (D-07 / RPT-01): a READ-ONLY `doctor`, and the provider `contract`.

    # 1. read-only: is the bucket configured as docs/review/s3/README.md says? (changes nothing, creates nothing)
    python scripts/run_artifact_store_contract.py doctor   --bucket BUCKET --region REGION \\
        --expect-lock-mode GOVERNANCE|COMPLIANCE --staging-days N [--simulate-role-arn ARN] [--evidence-file FILE]

    # 2. writes THROW-AWAY test objects: the store contract + enforcement probes against a DISPOSABLE test bucket
    python scripts/run_artifact_store_contract.py contract --bucket TEST_BUCKET --region REGION \\
        --lock-mode GOVERNANCE --confirm-disposable-bucket TEST_BUCKET [--retention-days 2] [--evidence-file FILE]

REQUIRED ENVIRONMENT. The ordinary AWS credential chain (AWS_PROFILE, or AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY/AWS_SESSION_TOKEN, or
an instance/role credential). `doctor` needs the read actions of docs/review/s3/auditor_doctor_policy.json; `contract` needs exactly
docs/review/s3/application_principal_policy.json (the keys it writes are under `<prefix>/final/contract-<uuid>/`, which is why the
production policy covers it). AWS_ENDPOINT_URL / AWS_ENDPOINT_URL_S3 MUST NOT be set: this tool refuses to run with either (an ambient
endpoint would send the run somewhere other than the bucket it names). Nothing here reads or prints a secret.

WHAT `contract` CREATES, AND WHAT IT CLEANS. It writes ~25 small objects under `<prefix>/final/contract-<uuid>/` (prefix is empty
unless --prefix is given), each locked in the chosen mode until now + `--retention-days` (default 2; never the year 2040 the
in-repository contract uses by default). It CLEANS NOTHING and DELETES NOTHING: the store interface has no delete method and this tool
never calls a delete or bypass operation unless you pass `--include-denied-delete-probes` (see below). The objects expire by
themselves; add a lifecycle rule for the contract prefix on the TEST bucket only if you want them removed after expiry. The one thing
it does undo is a LEGAL HOLD: every hold the contract places is released before it exits, and any hold still ON under its prefix at
the end is released and reported. It refuses COMPLIANCE mode unless `--allow-compliance-irreversible` is also given, because a
COMPLIANCE-locked object cannot be shortened or removed by anyone (including the account owner) until the date passes.

`--include-denied-delete-probes` (default OFF) additionally ATTEMPTS, on a throw-away object that this run itself just wrote, a
version delete, a version delete with BypassGovernanceRetention and an unversioned delete. Each is EXPECTED to be refused (the
application policy denies them). If one SUCCEEDS the bucket or the policy is mis-configured; the tool reports FAIL and that the
throw-away object was removed. It never targets any key outside its own contract prefix.

`contract --s3-compatible-endpoint https://HOST:PORT [--ca-bundle FILE]` runs the same contract and probes against an ON-PREMISES
S3-compatible store (MinIO) through `S3CompatibleObjectStore`, the provider `CLINICAL_ARTIFACT_STORE=s3-compatible` uses. It needs https,
reads the store's access key pair from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (a throw-away test user, not the service's key), labels
the run and the evidence ON-PREMISES, and is what makes a given service SUPPORTED: run it once per store, against a disposable bucket
created with object locking (MinIO: `mc mb --with-lock`). The IAM/STS/KMS checks of `doctor` do not apply to such a store and are not run.

`--emulated-endpoint http://127.0.0.1:PORT` points the run at a LOOPBACK emulator (moto) and labels every line and the evidence file
EMULATED. It refuses a non-loopback host. An emulated pass is not real-S3 evidence; the known differences are listed per probe.

THIS HAS NOT BEEN RUN against AWS by the session that wrote it (no bucket, no credentials). It HAS been run against an emulator
(see docs/review/S3_OBJECT_LOCK_VERIFICATION_PLAN.md for the exact results).

Exit codes: 0 all checks passed (warnings allowed); 1 a check FAILED; 2 refused to run (usage, ambient endpoint, unsafe flags);
4 no failure but some checks UNKNOWN (the credential could not read them: the missing IAM action is named in the line).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import platform
import sys
import tempfile
import uuid
from typing import Any, Callable, Dict, List, Optional

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXPECTED_PATH = ROOT / "docs" / "review" / "s3" / "bucket_configuration_expected.json"
POLICY_PATH = ROOT / "docs" / "review" / "s3" / "application_principal_policy.json"

PASS, FAIL, WARN, UNKNOWN, INFO = "PASS", "FAIL", "WARN", "UNKNOWN", "INFO"

# the S3 actions the application principal must hold / must be denied (read from the shipped policy, so tool and policy cannot drift)
DENIED_FOR_APPLICATION = ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutBucketPolicy",
                          "s3:PutBucketObjectLockConfiguration", "s3:PutLifecycleConfiguration")


class Check:
    def __init__(self, ident: str, status: str, detail: str, needs: str = "") -> None:
        self.ident, self.status, self.detail, self.needs = ident, status, detail, needs

    def as_dict(self) -> Dict[str, str]:
        return {"id": self.ident, "status": self.status, "detail": self.detail, "needs": self.needs}


def _code(exc: Exception) -> str:
    return str(((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")) or type(exc).__name__


def refuse_ambient_endpoint(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    from clinical import artifact_store as astore

    return astore.ambient_endpoint_problem(env)


def build_clients(region: Optional[str], emulated_endpoint: Optional[str]):
    """(s3, sts, iam, kms) clients. Real: the default credential chain, every configured endpoint IGNORED. Emulated: loopback only."""
    import boto3
    from botocore.config import Config

    from clinical import artifact_store as astore

    if emulated_endpoint:
        s3 = astore.emulator_client(emulated_endpoint, region or "us-east-1")
        import urllib.parse

        common = {"endpoint_url": emulated_endpoint, "region_name": region or "us-east-1"}
        creds = {"aws_access_key_id": os.environ.get("AWS_ACCESS_KEY_ID") or "testing",
                 "aws_secret_access_key": os.environ.get("AWS_SECRET_ACCESS_KEY") or "testing"}
        assert urllib.parse.urlparse(emulated_endpoint).hostname in ("127.0.0.1", "localhost", "::1")
        return (s3, boto3.client("sts", **common, **creds), boto3.client("iam", **common, **creds),
                boto3.client("kms", **common, **creds))
    cfg = Config(ignore_configured_endpoint_urls=True)
    kw: Dict[str, Any] = {"config": cfg}
    if region:
        kw["region_name"] = region
    return boto3.client("s3", **kw), boto3.client("sts", **kw), boto3.client("iam", **kw), boto3.client("kms", **kw)


# ─────────────────────────────────────────────────────────────────────────────
# doctor (read-only)
# ─────────────────────────────────────────────────────────────────────────────


def _statements(policy: Dict[str, Any]) -> List[Dict[str, Any]]:
    st = policy.get("Statement", [])
    return [st] if isinstance(st, dict) else list(st)


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else ([] if value is None else [value])


def _denies(statement: Dict[str, Any], action: str) -> bool:
    if statement.get("Effect") != "Deny":
        return False
    acts = [a.lower() for a in _as_list(statement.get("Action"))]
    return action.lower() in acts or "s3:*" in acts or any(a.endswith("*") and action.lower().startswith(a[:-1]) for a in acts)


def evaluate_bucket_policy(policy: Dict[str, Any], account_id: Optional[str]) -> List[Check]:
    out: List[Check] = []
    stmts = _statements(policy)
    tls = any(
        _denies(s, "s3:GetObject") and str(((s.get("Condition") or {}).get("Bool") or {}).get("aws:SecureTransport", "")).lower() == "false"
        for s in stmts
    )
    out.append(Check("bucket_policy.tls_only", PASS if tls else FAIL, "a Deny of s3:* when aws:SecureTransport is false " + ("exists" if tls else "is MISSING")))
    for action in ("s3:DeleteObjectVersion", "s3:BypassGovernanceRetention"):
        ok = any(_denies(s, action) and s.get("Principal") in ("*", {"AWS": "*"}) for s in stmts)
        out.append(Check(f"bucket_policy.deny.{action}", PASS if ok else FAIL,
                         f"a Deny of {action} for every principal (break-glass excepted by condition) " + ("exists" if ok else "is MISSING")))
    foreign = []
    for s in stmts:
        if s.get("Effect") != "Allow":
            continue
        principal = s.get("Principal")
        values = [principal] if isinstance(principal, str) else _as_list((principal or {}).get("AWS")) if isinstance(principal, dict) else []
        for v in values:
            if v == "*" or (account_id and isinstance(v, str) and v.startswith("arn:aws:iam::") and v.split(":")[4] != account_id):
                foreign.append(str(v))
    out.append(Check("bucket_policy.no_foreign_or_public_allow", PASS if not foreign else FAIL,
                     "no Allow for '*' or another account" if not foreign else "Allow for: " + ", ".join(sorted(set(foreign)))))
    return out


def run_doctor(
    s3: Any,
    bucket: str,
    *,
    expected: Optional[Dict[str, Any]] = None,
    lock_mode: Optional[str] = None,
    staging_days: Optional[int] = None,
    sts: Any = None,
    iam: Any = None,
    kms: Any = None,
    simulate_role_arn: Optional[str] = None,
) -> List[Check]:
    """Every call here is a READ (get_/head_/list_/describe_/simulate_). Nothing is created, changed or deleted."""
    expected = expected or json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    out: List[Check] = []
    account_id = None
    if sts is not None:
        try:
            ident = sts.get_caller_identity()
            account_id = ident.get("Account")
            out.append(Check("identity.caller", INFO, f"account {account_id}, principal {ident.get('Arn')}"))
        except Exception as exc:  # noqa: BLE001
            out.append(Check("identity.caller", UNKNOWN, f"sts get_caller_identity failed ({_code(exc)})"))

    def guarded(ident: str, needs: str, fn: Callable[[], List[Check]]) -> None:
        try:
            out.extend(fn())
        except Exception as exc:  # noqa: BLE001 -- map every refusal to a named result, never a traceback with credentials
            code = _code(exc)
            if code in ("AccessDenied", "AccessDeniedException", "403", "UnauthorizedOperation"):
                out.append(Check(ident, UNKNOWN, "access denied: the credential cannot read this", needs))
            else:
                out.append(Check(ident, FAIL, f"the call failed ({code})", needs))

    def bucket_exists() -> List[Check]:
        s3.head_bucket(Bucket=bucket)
        loc = s3.get_bucket_location(Bucket=bucket).get("LocationConstraint") or "us-east-1"
        return [Check("bucket.exists", PASS, f"bucket exists; region {loc}")]

    guarded("bucket.exists", "s3:ListBucket, s3:GetBucketLocation", bucket_exists)

    def versioning() -> List[Check]:
        status = s3.get_bucket_versioning(Bucket=bucket).get("Status")
        return [Check("bucket.versioning", PASS if status == "Enabled" else FAIL, f"versioning status: {status or 'never enabled'}")]

    guarded("bucket.versioning", "s3:GetBucketVersioning", versioning)

    def object_lock() -> List[Check]:
        try:
            cfg = s3.get_object_lock_configuration(Bucket=bucket)["ObjectLockConfiguration"]
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "ObjectLockConfigurationNotFoundError":
                return [Check("bucket.object_lock", FAIL, "Object Lock is NOT enabled on this bucket (it can only be enabled at creation)")]
            raise
        res = [Check("bucket.object_lock", PASS if cfg.get("ObjectLockEnabled") == "Enabled" else FAIL,
                     f"ObjectLockEnabled: {cfg.get('ObjectLockEnabled')}")]
        rule = (cfg.get("Rule") or {}).get("DefaultRetention")
        if not rule:
            res.append(Check("bucket.object_lock.default_retention", WARN,
                             "no default retention (the application writes explicit retention per object; a default is a recommended net)"))
        else:
            mode = rule.get("Mode")
            days = rule.get("Days") or (rule.get("Years") or 0) * 365
            problems = []
            if lock_mode and mode != lock_mode:
                problems.append(f"default mode {mode} != configured CLINICAL_ARTIFACT_LOCK_MODE {lock_mode}")
            if staging_days and days < staging_days:
                problems.append(f"default {days} days < staging retention {staging_days} days")
            res.append(Check("bucket.object_lock.default_retention", FAIL if problems else PASS,
                             "; ".join(problems) if problems else f"default retention {mode} {days} days"))
        return res

    guarded("bucket.object_lock", "s3:GetBucketObjectLockConfiguration", object_lock)

    def pab() -> List[Check]:
        try:
            cfg = s3.get_public_access_block(Bucket=bucket)["PublicAccessBlockConfiguration"]
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "NoSuchPublicAccessBlockConfiguration":
                return [Check("bucket.public_access_block", FAIL, "no bucket-level public access block")]
            raise
        missing = [k for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets") if not cfg.get(k)]
        return [Check("bucket.public_access_block", FAIL if missing else PASS, ("not blocked: " + ", ".join(missing)) if missing else "all four blocks on")]

    guarded("bucket.public_access_block", "s3:GetBucketPublicAccessBlock", pab)

    def owner() -> List[Check]:
        try:
            rules = s3.get_bucket_ownership_controls(Bucket=bucket)["OwnershipControls"]["Rules"]
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "OwnershipControlsNotFoundError":
                return [Check("bucket.ownership_controls", WARN, "no ownership controls (ACLs may be enabled)")]
            raise
        value = rules[0].get("ObjectOwnership") if rules else None
        return [Check("bucket.ownership_controls", PASS if value == "BucketOwnerEnforced" else WARN, f"ObjectOwnership: {value}")]

    guarded("bucket.ownership_controls", "s3:GetBucketOwnershipControls", owner)

    def enc() -> List[Check]:
        try:
            rules = s3.get_bucket_encryption(Bucket=bucket)["ServerSideEncryptionConfiguration"]["Rules"]
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "ServerSideEncryptionConfigurationNotFoundError":
                return [Check("bucket.encryption", FAIL, "no default encryption configured")]
            raise
        d = (rules[0].get("ApplyServerSideEncryptionByDefault") or {}) if rules else {}
        res = []
        algo, key = d.get("SSEAlgorithm"), d.get("KMSMasterKeyID")
        res.append(Check("bucket.encryption", PASS if algo == "aws:kms" and key else FAIL,
                         f"SSEAlgorithm {algo}; KMS key {'named' if key else 'NOT named (the AWS-managed key or SSE-S3 is in use)'}"))
        res.append(Check("bucket.encryption.bucket_key", PASS if rules and rules[0].get("BucketKeyEnabled") else WARN,
                        f"BucketKeyEnabled: {bool(rules and rules[0].get('BucketKeyEnabled'))} (reduces KMS request cost)"))
        if key and kms is not None:
            try:
                meta = kms.describe_key(KeyId=key)["KeyMetadata"]
                res.append(Check("kms.key_state", PASS if meta.get("KeyState") == "Enabled" else FAIL,
                                 f"KeyState {meta.get('KeyState')}, KeyManager {meta.get('KeyManager')}; a disabled or deleted key makes every locked object unreadable"))
            except Exception as exc:  # noqa: BLE001
                res.append(Check("kms.key_state", UNKNOWN, f"kms describe_key failed ({_code(exc)})", "kms:DescribeKey"))
        return res

    guarded("bucket.encryption", "s3:GetEncryptionConfiguration", enc)

    def policy() -> List[Check]:
        try:
            doc = json.loads(s3.get_bucket_policy(Bucket=bucket)["Policy"])
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "NoSuchBucketPolicy":
                return [Check("bucket_policy", FAIL, "no bucket policy: TLS-only and the delete/bypass denies are missing")]
            raise
        return evaluate_bucket_policy(doc, account_id)

    guarded("bucket_policy", "s3:GetBucketPolicy", policy)

    def lifecycle() -> List[Check]:
        try:
            rules = s3.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "NoSuchLifecycleConfiguration":
                return [Check("bucket.lifecycle", PASS, "no lifecycle rules (nothing can expire a version)")]
            raise
        bad = [r.get("ID", "?") for r in rules if r.get("Status") == "Enabled" and (r.get("Expiration") or r.get("NoncurrentVersionExpiration") or r.get("Transitions"))]
        return [Check("bucket.lifecycle", FAIL if bad else PASS,
                      ("expiring or transitioning rules enabled: " + ", ".join(bad)) if bad else f"{len(rules)} rule(s), none expires or transitions")]

    guarded("bucket.lifecycle", "s3:GetLifecycleConfiguration", lifecycle)

    def logging_() -> List[Check]:
        enabled = bool(s3.get_bucket_logging(Bucket=bucket).get("LoggingEnabled"))
        return [Check("bucket.access_logging", PASS if enabled else WARN,
                      "server access logging on" if enabled else "server access logging off (CloudTrail S3 data events must then be confirmed by the infrastructure owner)")]

    guarded("bucket.access_logging", "s3:GetBucketLogging", logging_)

    def replication() -> List[Check]:
        try:
            s3.get_bucket_replication(Bucket=bucket)
            return [Check("bucket.replication", INFO, "replication is configured: version ids on the replica are UNVERIFIED (plan item R-7)")]
        except Exception as exc:  # noqa: BLE001
            if _code(exc) == "ReplicationConfigurationNotFoundError":
                return [Check("bucket.replication", INFO, "no replication configured")]
            raise

    guarded("bucket.replication", "s3:GetReplicationConfiguration", replication)

    if simulate_role_arn and iam is not None:
        try:
            policy_doc = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            wanted = sorted({a for s in _statements(policy_doc) if s["Effect"] == "Allow" for a in _as_list(s["Action"]) if a.startswith("s3:")})
            res_arn = f"arn:aws:s3:::{bucket}/final/probe"
            sim = iam.simulate_principal_policy(PolicySourceArn=simulate_role_arn, ActionNames=list(wanted) + list(DENIED_FOR_APPLICATION), ResourceArns=[res_arn, f"arn:aws:s3:::{bucket}"])
            decisions: Dict[str, List[str]] = {}
            for r in sim.get("EvaluationResults", []):
                decisions.setdefault(r["EvalActionName"], []).append(r["EvalDecision"])
            bad_allow = [a for a in DENIED_FOR_APPLICATION if "allowed" in decisions.get(a, [])]
            out.append(Check("iam.application_role_denies", FAIL if bad_allow else PASS,
                             ("the role is ALLOWED: " + ", ".join(bad_allow)) if bad_allow else "delete, bypass and bucket-administration actions are not allowed for the role"))
        except Exception as exc:  # noqa: BLE001
            out.append(Check("iam.application_role_denies", UNKNOWN, f"simulation failed ({_code(exc)})", "iam:SimulatePrincipalPolicy"))
    return out


def summarise(checks: List[Check]) -> int:
    if any(c.status == FAIL for c in checks):
        return 1
    if any(c.status == UNKNOWN for c in checks):
        return 4
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# enforcement probes (the behaviours only a real bucket can show)
# ─────────────────────────────────────────────────────────────────────────────

EMULATOR_KNOWN_DIFFERENCES = {
    "wrong_checksum_refused": "moto accepts a wrong ChecksumSHA256 (real S3: BadDigest)",
    "raw_shortening_refused": "moto accepts a raw retention shortening (real S3: refused in COMPLIANCE; AccessDenied without the bypass permission in GOVERNANCE)",
    "put_without_lock_header_refused": "moto does not evaluate the bucket policy (real S3 with docs/review/s3/bucket_policy.json: AccessDenied)",
    "version_delete_with_bypass_refused": "moto honours the bypass flag in GOVERNANCE (real S3: IAM deny / no permission)",
    "unversioned_delete_refused": "moto adds a delete marker (real S3 with the application policy: AccessDenied)",
    "unversioned_read_refused": "moto does not evaluate IAM (real S3 with the application policy: AccessDenied)",
}


def run_probes(s3: Any, bucket: str, prefix: str, mode: str, retain_until: dt.datetime, *, include_delete_probes: bool, emulated: bool) -> List[Check]:
    import base64

    from clinical import artifact_store as astore

    store = astore.S3ObjectStore(bucket, mode, prefix=prefix, client=s3)
    out: List[Check] = []
    removed_by_probe: List[str] = []
    body = b"%PDF-1.7 probe " + uuid.uuid4().bytes
    stored = astore.verified_put(store, "probe/a", body, retain_until)
    full = store._full("probe/a")

    def expect_refused(ident: str, fn: Callable[[], Any], text: str) -> None:
        try:
            fn()
            observed, ok = "ACCEPTED", False
        except Exception as exc:  # noqa: BLE001
            observed, ok = "refused " + _code(exc), True
        known = EMULATOR_KNOWN_DIFFERENCES.get(ident) if emulated else None
        status = PASS if ok else (WARN if known else FAIL)
        if not ok and "delete" in ident:
            removed_by_probe.append(ident)
        out.append(Check(f"probe.{ident}", status, f"{text}: {observed}" + (f" [EMULATED: {known}]" if (known and not ok) else "")))

    wrong = base64.b64encode(hashlib.sha256(b"not the body").digest()).decode()
    expect_refused("wrong_checksum_refused",
                   lambda: s3.put_object(Bucket=bucket, Key=store._full("probe/bad"), Body=body, ChecksumAlgorithm="SHA256", ChecksumSHA256=wrong,
                                         ObjectLockMode=mode, ObjectLockRetainUntilDate=retain_until),
                   "a write whose body does not match the supplied SHA-256 must be refused by S3 itself (BadDigest)")
    earlier = retain_until - dt.timedelta(hours=6)
    expect_refused("raw_shortening_refused",
                   lambda: s3.put_object_retention(Bucket=bucket, Key=full, VersionId=stored.version_id, Retention={"Mode": mode, "RetainUntilDate": earlier}),
                   "a raw SHORTENING of the retention (bypassing the client guard) must be refused")
    expect_refused("put_without_lock_header_refused",
                   lambda: s3.put_object(Bucket=bucket, Key=store._full("probe/nolock"), Body=body),
                   "a write carrying no Object Lock mode must be refused (needs docs/review/s3/bucket_policy.json installed)")
    expect_refused("unversioned_read_refused", lambda: s3.get_object(Bucket=bucket, Key=full),
                   "a read WITHOUT a version id must be refused (the application policy grants GetObjectVersion only)")
    try:
        astore.verified_read(store, "probe/a", stored.version_id, astore.sha256_hex(body), len(body))
        out.append(Check("probe.pinned_read_ok", PASS, "the pinned version still reads back byte-identical after every probe above"))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("probe.pinned_read_ok", FAIL, f"the pinned version no longer verifies ({type(exc).__name__})"))
    if include_delete_probes:
        expect_refused("version_delete_refused", lambda: s3.delete_object(Bucket=bucket, Key=full, VersionId=stored.version_id), "a version delete must be refused")
        expect_refused("version_delete_with_bypass_refused",
                       lambda: s3.delete_object(Bucket=bucket, Key=full, VersionId=stored.version_id, BypassGovernanceRetention=True),
                       "a version delete WITH BypassGovernanceRetention must be refused for the application principal")
        expect_refused("unversioned_delete_refused", lambda: s3.delete_object(Bucket=bucket, Key=full), "an unversioned delete (a delete marker) must be refused")
    else:
        out.append(Check("probe.delete_probes", INFO, "not run (pass --include-denied-delete-probes to attempt the three expected-refused deletes on a throw-away object)"))
    out.append(Check("probe.removed_by_probes", WARN if removed_by_probe else INFO,
                     ("a probe delete SUCCEEDED on a throw-away object: " + ", ".join(removed_by_probe)) if removed_by_probe else "no probe removed anything"))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# contract
# ─────────────────────────────────────────────────────────────────────────────

MODULE = """
import os, uuid
from clinical.artifact_store import S3CompatibleObjectStore, S3ObjectStore, emulator_client
from clinical.tests.artifact_store_contract import ArtifactStoreContract


class TestS3MeetsTheContract(ArtifactStoreContract):
    def make_store(self):
        if os.environ.get("CLINICAL_TEST_S3_COMPATIBLE_ENDPOINT"):
            return S3CompatibleObjectStore(
                os.environ["CLINICAL_TEST_S3_BUCKET"], os.environ["CLINICAL_TEST_S3_LOCK_MODE"],
                endpoint_url=os.environ["CLINICAL_TEST_S3_COMPATIBLE_ENDPOINT"],
                access_key_id=os.environ["AWS_ACCESS_KEY_ID"], secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
                prefix=os.environ["CLINICAL_TEST_S3_PREFIX"], region=os.environ.get("CLINICAL_TEST_S3_REGION") or None,
                ca_bundle=os.environ.get("CLINICAL_TEST_S3_CA_BUNDLE") or None,
            )
        client = None
        if os.environ.get("CLINICAL_TEST_S3_EMULATED_ENDPOINT"):
            client = emulator_client(os.environ["CLINICAL_TEST_S3_EMULATED_ENDPOINT"], os.environ.get("CLINICAL_TEST_S3_REGION") or "us-east-1")
        return S3ObjectStore(
            os.environ["CLINICAL_TEST_S3_BUCKET"], os.environ["CLINICAL_TEST_S3_LOCK_MODE"],
            prefix=os.environ["CLINICAL_TEST_S3_PREFIX"], client=client, region=os.environ.get("CLINICAL_TEST_S3_REGION") or None,
        )
"""


class _Collect:
    def __init__(self) -> None:
        self.results: List[Dict[str, str]] = []

    def pytest_runtest_logreport(self, report):  # noqa: ANN001
        if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
            self.results.append({"test": report.nodeid.split("::")[-1], "outcome": report.outcome})


def run_contract(args: argparse.Namespace) -> int:
    import pytest

    emulated = bool(args.emulated_endpoint)
    onsite = getattr(args, "s3_compatible_endpoint", None)
    if onsite:
        from clinical import artifact_store as astore

        label = f"ON-PREMISES S3-compatible ({onsite})"
        s3 = astore.S3CompatibleObjectStore(
            args.bucket, args.lock_mode, endpoint_url=onsite, access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
            secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"), region=args.region, ca_bundle=args.ca_bundle,
        )._s3()
    else:
        label = "EMULATED (moto), NOT real S3" if emulated else "REAL Amazon S3"
        s3, _sts, _iam, _kms = build_clients(args.region, args.emulated_endpoint)
    run_id = uuid.uuid4().hex[:12]
    prefix = "/".join(p for p in ((args.prefix or "").strip("/"), "final", f"contract-{run_id}") if p)
    retain_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=args.retention_days)
    print(f"[{label}] bucket={args.bucket} mode={args.lock_mode} prefix={prefix} retention={args.retention_days} day(s)")

    pre = run_doctor(s3, args.bucket, lock_mode=args.lock_mode, staging_days=None)
    essential = [c for c in pre if c.ident in ("bucket.exists", "bucket.versioning", "bucket.object_lock")]
    for c in essential:
        print(f"  preflight {c.status:<7} {c.ident}: {c.detail}")
    if any(c.status != PASS for c in essential):
        print("PREFLIGHT FAILED: the contract needs an existing bucket with versioning and Object Lock; nothing was written.")
        return 1

    env_backup = {k: os.environ.get(k) for k in ("CLINICAL_TEST_S3_BUCKET", "CLINICAL_TEST_S3_LOCK_MODE", "CLINICAL_TEST_S3_PREFIX",
                                                  "CLINICAL_CONTRACT_RETENTION_DAYS", "CLINICAL_TEST_S3_EMULATED_ENDPOINT", "CLINICAL_TEST_S3_REGION",
                                                  "CLINICAL_TEST_S3_COMPATIBLE_ENDPOINT", "CLINICAL_TEST_S3_CA_BUNDLE")}
    os.environ.update({
        "CLINICAL_TEST_S3_BUCKET": args.bucket, "CLINICAL_TEST_S3_LOCK_MODE": args.lock_mode, "CLINICAL_TEST_S3_PREFIX": prefix,
        "CLINICAL_CONTRACT_RETENTION_DAYS": str(args.retention_days), "CLINICAL_TEST_S3_REGION": args.region or "",
    })
    if emulated:
        os.environ["CLINICAL_TEST_S3_EMULATED_ENDPOINT"] = args.emulated_endpoint
    if onsite:
        os.environ["CLINICAL_TEST_S3_COMPATIBLE_ENDPOINT"] = onsite
        os.environ["CLINICAL_TEST_S3_CA_BUNDLE"] = args.ca_bundle or ""
    collector = _Collect()
    try:
        with tempfile.TemporaryDirectory(prefix="s3-contract-") as work:
            path = pathlib.Path(work) / "test_s3_contract.py"
            path.write_text(MODULE, encoding="utf-8")
            sys.path.insert(0, str(ROOT))
            rc = int(pytest.main(["-p", "no:cacheprovider", "-q", "--rootdir", work, str(path)], plugins=[collector]))
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    probes = run_probes(s3, args.bucket, prefix, args.lock_mode, retain_until, include_delete_probes=args.include_denied_delete_probes, emulated=emulated)
    for c in probes:
        print(f"  {c.status:<7} {c.ident}: {c.detail}")
    # the one thing this tool undoes: a legal hold left ON under its own prefix
    from clinical import artifact_store as astore

    store = astore.S3ObjectStore(args.bucket, args.lock_mode, prefix="", client=s3)
    cleared, versions = 0, 0
    for key, version_id, _size in store.list_versions(prefix + "/"):
        versions += 1
        try:
            if store.head(key, version_id).legal_hold:
                store.set_legal_hold(key, version_id, False)
                cleared += 1
        except astore.ArtifactStoreError:
            pass
    print(f"  created {versions} object version(s) under {prefix}/ (locked until {retain_until.isoformat()}); released {cleared} stray legal hold(s); this tool deletes nothing itself (see probe.removed_by_probes)")
    failed = rc != 0 or any(c.status == FAIL for c in probes)
    evidence = {
        "label": label, "tool": "scripts/run_artifact_store_contract.py contract", "when_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "bucket": args.bucket, "region": args.region, "s3_compatible_endpoint": onsite or None, "lock_mode": args.lock_mode, "prefix": prefix, "retention_days": args.retention_days,
        "contract_pytest_exit": rc, "contract_tests": collector.results, "probes": [c.as_dict() for c in probes],
        "object_versions_created": versions, "legal_holds_released_at_end": cleared, "python": platform.python_version(),
        "boto3": __import__("boto3").__version__, "result": "FAIL" if failed else "PASS",
    }
    _write_evidence(args.evidence_file, evidence)
    print(f"RESULT [{label}]: {evidence['result']} ({len(collector.results)} contract tests, {len(probes)} probe lines)")
    return 1 if failed else 0


def _write_evidence(path: Optional[str], evidence: Dict[str, Any]) -> None:
    if not path:
        return
    blob = json.dumps(evidence, indent=2, sort_keys=True, default=str)
    pathlib.Path(path).write_text(blob + "\n", encoding="utf-8")
    print(f"evidence written to {path} (sha256 {hashlib.sha256(blob.encode()).hexdigest()[:16]}...)")


# ─────────────────────────────────────────────────────────────────────────────
# command line
# ─────────────────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command")
    for name in ("doctor", "contract"):
        sp = sub.add_parser(name)
        sp.add_argument("--bucket", required=True)
        sp.add_argument("--region")
        sp.add_argument("--emulated-endpoint", help="LOOPBACK emulator URL only (moto); labels the run EMULATED")
        sp.add_argument("--evidence-file")
    d = sub.choices["doctor"]
    d.add_argument("--expect-lock-mode", choices=["GOVERNANCE", "COMPLIANCE"])
    d.add_argument("--staging-days", type=int)
    d.add_argument("--simulate-role-arn", help="optional: IAM policy simulation of the application role (needs iam:SimulatePrincipalPolicy)")
    d.add_argument("--json", action="store_true")
    c = sub.choices["contract"]
    c.add_argument("--lock-mode", required=True, choices=["GOVERNANCE", "COMPLIANCE"])
    c.add_argument("--confirm-disposable-bucket", required=True, help="repeat the bucket name: this bucket will receive locked throw-away objects")
    c.add_argument("--allow-compliance-irreversible", action="store_true")
    c.add_argument("--retention-days", type=int, default=2)
    c.add_argument("--prefix", default="")
    c.add_argument("--include-denied-delete-probes", action="store_true")
    c.add_argument("--s3-compatible-endpoint", help="https URL of an ON-PREMISES S3-compatible store (MinIO); keys from AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY")
    c.add_argument("--ca-bundle", help="with --s3-compatible-endpoint: the hospital CA that signs the store's certificate")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    sys.path.insert(0, str(ROOT))
    args = build_parser().parse_args(argv)
    if not args.command:
        sys.stderr.write(
            "usage: run_artifact_store_contract.py doctor|contract ... (see --help). The old form `CLINICAL_TEST_S3_BUCKET=... "
            "python scripts/run_artifact_store_contract.py` is gone: the contract now needs --lock-mode and --confirm-disposable-bucket.\n"
        )
        return 2
    problem = refuse_ambient_endpoint()
    if problem:
        sys.stderr.write("REFUSED: " + problem + "\n")
        return 2
    if args.emulated_endpoint:
        try:
            from clinical import artifact_store as astore

            astore.emulator_client(args.emulated_endpoint)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"REFUSED: {exc}\n")
            return 2
    if args.command == "contract":
        if args.confirm_disposable_bucket != args.bucket:
            sys.stderr.write("REFUSED: --confirm-disposable-bucket must repeat --bucket exactly.\n")
            return 2
        if args.lock_mode == "COMPLIANCE" and not args.allow_compliance_irreversible:
            sys.stderr.write("REFUSED: COMPLIANCE-locked objects cannot be removed or shortened by anyone until the date passes; add --allow-compliance-irreversible to accept that.\n")
            return 2
        if args.s3_compatible_endpoint:
            import urllib.parse

            if args.emulated_endpoint:
                sys.stderr.write("REFUSED: --s3-compatible-endpoint and --emulated-endpoint are two different targets; give one.\n")
                return 2
            if urllib.parse.urlparse(args.s3_compatible_endpoint).scheme != "https":
                sys.stderr.write("REFUSED: --s3-compatible-endpoint must be an https URL.\n")
                return 2
            if not (os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY")):
                sys.stderr.write("REFUSED: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY to a throw-away key of the on-site store.\n")
                return 2
        elif args.ca_bundle:
            sys.stderr.write("REFUSED: --ca-bundle applies only with --s3-compatible-endpoint.\n")
            return 2
        if args.retention_days < 1 or args.retention_days > 30:
            sys.stderr.write("REFUSED: --retention-days must be 1..30 for a contract run.\n")
            return 2
        return run_contract(args)
    s3, sts, iam, kms = build_clients(args.region, args.emulated_endpoint)
    label = "EMULATED (moto), NOT real S3" if args.emulated_endpoint else "REAL Amazon S3"
    checks = run_doctor(s3, args.bucket, lock_mode=args.expect_lock_mode, staging_days=args.staging_days, sts=sts, iam=iam, kms=kms,
                        simulate_role_arn=args.simulate_role_arn)
    if args.json:
        print(json.dumps([c.as_dict() for c in checks], indent=2))
    else:
        print(f"[{label}] bucket {args.bucket} (read-only doctor)")
        for c in checks:
            print(f"{c.status:<8}{c.ident:<44}{c.detail}" + (f"   [needs {c.needs}]" if c.needs and c.status in (UNKNOWN, FAIL) else ""))
    rc = summarise(checks)
    _write_evidence(args.evidence_file, {"label": label, "tool": "doctor", "when_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                                         "bucket": args.bucket, "checks": [c.as_dict() for c in checks], "exit": rc})
    return rc


if __name__ == "__main__":
    sys.exit(main())
