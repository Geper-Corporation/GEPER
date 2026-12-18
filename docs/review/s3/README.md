# Final-artefact bucket: least-privilege policies and configuration checklist (B7, W6)

Everything here is a PREPARED, REVIEWED SET OF FILES. None of it has been applied to a real AWS account by GEPER, and nothing here
has been run against real S3 or real IAM. Local evidence: `clinical/tests/test_w6_s3_policy_and_calls.py` derives the S3 calls the
code makes from the source (AST) and runs them through a small local evaluator of exactly these files (not the AWS policy simulator);
`scripts/run_artifact_store_contract.py doctor` checks a real bucket against `bucket_configuration_expected.json` (read-only).

| File | Attach to | Purpose |
|---|---|---|
| `application_principal_policy.json` | the role the clinical service runs as | exactly the calls `S3ObjectStore` makes; explicit Deny of delete, bypass-governance-retention, bucket and key administration |
| `bucket_policy.json` | the bucket | TLS 1.2+ only; delete/bypass for the break-glass role only; bucket administration for the infrastructure admin role only; every write must carry an Object Lock mode equal to the configured one; only the KMS key may encrypt |
| `kms_key_policy.json` | the SSE-KMS key | key administrators cannot use the key; the application uses it only through S3; a read-only DR reader can decrypt |
| `auditor_doctor_policy.json` | the identity that runs `scripts/run_artifact_store_contract.py doctor` | read-only bucket configuration and `kms:DescribeKey`; explicit Deny of every write |
| `bucket_configuration_expected.json` | (read by the doctor) | the checklist below as data |

## Placeholders (replace before use; the tests substitute fixed values and fail on an undocumented one)

`REPLACE_BUCKET`, `REPLACE_PREFIX` (the value of `CLINICAL_ARTIFACT_S3_PREFIX`; if it is empty, remove `REPLACE_PREFIX/` from the
resources and the `s3:prefix` condition), `REPLACE_REGION`, `REPLACE_ACCOUNT_ID`, `REPLACE_KMS_KEY_ARN`, `REPLACE_LOCK_MODE`
(`GOVERNANCE` or `COMPLIANCE`, equal to `CLINICAL_ARTIFACT_LOCK_MODE`), `REPLACE_APPLICATION_ROLE_ARN`, `REPLACE_BREAKGLASS_ROLE_ARN`,
`REPLACE_INFRASTRUCTURE_ADMIN_ROLE_ARN`, `REPLACE_KEY_ADMIN_ROLE_ARN`, `REPLACE_DR_READER_ROLE_ARN`.

## What the application principal may do, and why each action is there (derived from the code)

| IAM action | Resource | Code path that needs it |
|---|---|---|
| `s3:PutObject` | `bucket/PREFIX/final/*` | `put_immutable` (`put_object` with `ChecksumSHA256`) |
| `s3:PutObjectRetention` | same | the same `put_object` carries `ObjectLockMode` and `ObjectLockRetainUntilDate`; `extend_retention` at first release (`put_object_retention`, lengthening only: shortening in GOVERNANCE mode needs the denied bypass) |
| `s3:PutObjectLegalHold` | same | `set_legal_hold` (the implemented workflow places and clears holds inside the service, authorised by the `Legal and Privacy` role in the data layer). **Decision for the founder / Legal**: the design document asked for a separate legal-hold principal; the implemented code does not have one. Splitting it needs a second store identity (not implemented) |
| `s3:GetObjectVersion` | same | `read` and `head` always pin a version id |
| `s3:GetObjectRetention`, `s3:GetObjectLegalHold` | same | `head` returns the lock mode, retain-until and hold (used by `extend_retention`, `reconcile_final_artifacts`, the hold mirror) |
| `s3:ListBucketVersions` | the bucket, `s3:prefix` = `PREFIX/final/*` | `list_versions` (`list_object_versions`, the orphan scan) |
| `s3:GetBucketVersioning`, `s3:GetBucketObjectLockConfiguration` | the bucket, no prefix condition (neither request carries one) | `verify_bucket`, before the FIRST write: the store refuses to put a signed report in a bucket whose versioning or Object Lock it cannot confirm. Added 2026-12-18: without them the host role failed every release with `AccessDenied`, reported as "does not have Object Lock enabled" |
| `kms:GenerateDataKey`, `kms:Decrypt` | the one key, only `kms:ViaService` = S3 | SSE-KMS default encryption: writes need `GenerateDataKey`, reads need `Decrypt` |

Not granted, and denied explicitly even if someone later attaches a broader managed policy: `s3:DeleteObject`, `s3:DeleteObjectVersion`,
`s3:BypassGovernanceRetention` (so retention can never be shortened in GOVERNANCE mode and nothing can be removed), every
`s3:PutBucket*` / lifecycle / encryption / public-access / replication / logging write, object ACL and tagging writes, and
`kms:ScheduleKeyDeletion`, `kms:DisableKey`, `kms:PutKeyPolicy`, grants.

## Bucket configuration checklist (what the doctor checks; severity in brackets)

1. Created WITH Object Lock enabled (it cannot be switched on later without AWS Support) [FAIL].
2. Versioning Enabled [FAIL].
3. Default retention: recommended, mode equal to `CLINICAL_ARTIFACT_LOCK_MODE`, days >= `CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS` [WARN absent, FAIL mismatched]. On the throw-away contract bucket do NOT set a COMPLIANCE default.
4. Block Public Access, all four settings, at bucket AND account level [FAIL].
5. Object Ownership `BucketOwnerEnforced` [WARN].
6. Default encryption SSE-KMS with the named customer-managed key, bucket key on [FAIL / WARN]; key policy as `kms_key_policy.json`; deletion window 30 days; **a disabled or deleted key makes every locked object unreadable, so the key is part of the disaster-recovery plan** (DISASTER_RECOVERY_RUNBOOK.md).
7. Bucket policy as `bucket_policy.json`: TLS only, delete/bypass denied (break-glass role excepted, MFA required on that role), no foreign or public Allow [FAIL].
8. Lifecycle: NO expiration, noncurrent-expiration or transition rule enabled (the erasure policy DBP-18/21 is undecided); `AbortIncompleteMultipartUpload` 7 days is allowed [FAIL].
9. Access logging: server access logging, or CloudTrail S3 data events for `PutObjectRetention`, `PutObjectLegalHold`, `DeleteObjectVersion` attempts [WARN; CloudTrail cannot be seen by the doctor].
10. Replication or AWS Backup: whether version ids survive on the copy is UNVERIFIED; if they do not, `scripts/dr_verify_artifacts.py remap` is the recovery.
11. A CloudWatch/EventBridge alarm on `AccessDenied` for the denied actions (a denied delete is an incident signal).
12. Mode and retention values are DECISIONS (RPT01_D07_LOCK_MODE_COMPARISON.md, RPT01_D07_STAGING_RETENTION_PROPOSAL.md); none is defaulted in code.
