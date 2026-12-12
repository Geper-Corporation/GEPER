# Audit-log anchoring: non-production integration plan (AWS KMS, Object Lock, separate account, external verifier)

Status: **PLAN ONLY.** Nothing in this document has been provisioned, run against real infrastructure, or approved. No cloud resource has
been created and no charge has been incurred. Every step marked **[NEEDS APPROVAL]** must not start until the owner approves the provider,
the budget and (for retention) Legal. Companion documents: `docs/AUDIT_LOG_INTEGRITY.md` (what the control is and is not),
`docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md` (architecture, provider comparison), `docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md` (migration 0028),
`docs/review/AUDIT_ANCHOR_DECISION_BRIEF.md` (decisions needed).

The goal of this plan is a **non-production rehearsal** in a throw-away account that proves the five things the automated tests cannot:
the KMS signer works against a real key; the bucket really refuses deletion and retention shortening; the database administrator
really cannot rewrite the destination; the independent verifier works from a machine that has no database-administrator credentials; and
rotation, outage and re-attestation work end to end.

## 0. Principles (do not weaken)

1. The destination must be **unwritable-after-write by every principal reachable from the database host or the DBA team**, including the
   sealer's own identity. The sealer may `PutObject`; it may not delete, overwrite a locked version, shorten retention or reconfigure the bucket.
2. The signing key is **never exported and never held by the application host**. The sealer is allowed `kms:Sign` only; it cannot change the
   key policy, schedule key deletion or export anything. Secrets never go in source, database tables, logs or ordinary environment files
   (`audit_anchor_service.reject_secret_environment` refuses secret-looking variables; credentials come from the platform's role mechanism).
3. The verifier trusts only (a) a **pinned public-key registry** it was given out of band and (b) the external store. It never trusts the
   database's functions or its anchor ledger, and it runs where the DBA has no write access.
4. GOVERNANCE-mode retention is refused by the service unless `CLINICAL_AUDIT_ANCHOR_ACCEPT_GOVERNANCE_MODE=1`; that setting is never used
   for closure evidence.
5. No emulator or test-endpoint path exists in the service (`CLINICAL_AUDIT_ANCHOR_S3_TEST_ENDPOINT_URL` is refused). Rehearsal uses real
   endpoints in a rehearsal account, or the test suite injects an in-memory/moto store as an object.

## 1. Accounts and administrative separation  **[NEEDS APPROVAL]**

| Account | Purpose | Who administers | Must NOT be administered by |
|---|---|---|---|
| **Anchor account** (new, separate AWS Organization member or standalone) | Holds the KMS key and the Object-Lock bucket(s) | A small security/records owner group (two named people, MFA, break-glass sealed) | The database administrators, the application developers, the hosting team that runs PostgreSQL |
| Application account (existing) | Runs the sealer container | Platform team | n/a (it has *no* administrative rights in the anchor account) |
| Verifier environment | Runs the scheduled independent verifier | Security/audit function | The DBA team |

* Organisation SCP (or equivalent) on the anchor account: deny `s3:PutBucketObjectLockConfiguration`, `s3:BypassGovernanceRetention`,
  `s3:DeleteObjectVersion`, `s3:PutLifecycleConfiguration` (expiry actions), `kms:ScheduleKeyDeletion`, `kms:DisableKey`, `kms:PutKeyPolicy`
  for everyone except a break-glass role that requires two-person approval; enable CloudTrail data events for the bucket and KMS to a
  **second** locked bucket in the same account.
* Root user: hardware MFA, credentials in a sealed envelope held by two people, no access keys.
* A one-line statement of who can still harm the record must be written into the decision log: with COMPLIANCE mode, even the anchor
  account's root cannot delete a locked version before its retain-until date; closing the account is the residual organisational risk.

## 2. Bucket (Object Lock)  **[NEEDS APPROVAL: provider, budget, retention]**

Create-time settings (Object Lock cannot be enabled retroactively without a support path; get it right at creation):

* Versioning **enabled**; Object Lock **enabled at creation**; default retention **COMPLIANCE**, period = the Legal-approved value (**not
  chosen here**; the service requires `CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS` and has no default).
* Block Public Access: all four settings on. ACLs disabled (BucketOwnerEnforced). SSE-KMS or SSE-S3 (content is non-personal digests and
  signatures; encryption is hygiene, not a control).
* Region: a Legal/Privacy decision (anchors contain no personal data: ids, counts, digests, times).
* Key layout is fixed by code: `audit-anchors/<deployment-id>/<seq:012d>.json` (re-attestation writes a new *version* of the same key).
* Bucket policy (sketch, to be reviewed; ARNs are placeholders):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "SealerWriteOnly", "Effect": "Allow",
     "Principal": {"AWS": "arn:aws:iam::<ANCHOR_ACCT>:role/audit-anchor-sealer"},
     "Action": ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions", "s3:GetObjectRetention"],
     "Resource": ["arn:aws:s3:::<BUCKET>", "arn:aws:s3:::<BUCKET>/audit-anchors/<DEPLOYMENT>/*"]},
    {"Sid": "VerifierReadOnly", "Effect": "Allow",
     "Principal": {"AWS": "arn:aws:iam::<ANCHOR_ACCT>:role/audit-anchor-verifier"},
     "Action": ["s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions", "s3:GetObjectRetention", "s3:GetBucketObjectLockConfiguration", "s3:GetBucketVersioning"],
     "Resource": ["arn:aws:s3:::<BUCKET>", "arn:aws:s3:::<BUCKET>/*"]},
    {"Sid": "NobodyDeletesOrReconfigures", "Effect": "Deny", "Principal": "*",
     "Action": ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutBucketObjectLockConfiguration",
                "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:PutReplicationConfiguration"],
     "Resource": ["arn:aws:s3:::<BUCKET>", "arn:aws:s3:::<BUCKET>/*"],
     "Condition": {"StringNotEquals": {"aws:PrincipalArn": "arn:aws:iam::<ANCHOR_ACCT>:role/audit-anchor-breakglass"}}},
    {"Sid": "TlsOnly", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
     "Resource": ["arn:aws:s3:::<BUCKET>", "arn:aws:s3:::<BUCKET>/*"], "Condition": {"Bool": {"aws:SecureTransport": "false"}}}
  ]
}
```

Note the sealer's `s3:PutObjectRetention` is for **extending** retention only; the code (`artifact_store.S3ObjectStore`) never shortens or
bypasses. Confirm in review whether the sealer needs `PutObjectRetention` at all (it is needed only if the put does not carry the lock
parameters); remove it if not.

## 3. KMS signing key  **[NEEDS APPROVAL: provider, budget]**

* One **customer-managed asymmetric key**: `ECC_NIST_P256`, usage `SIGN_VERIFY`, signing algorithm `ECDSA_SHA_256` (what `KmsSigner` requests).
  Created in the anchor account, **not** multi-Region, no automatic rotation (asymmetric keys do not rotate in place; rotation is a new key,
  see §6).
* Key policy: administrators (security group) may manage the key but **not** `kms:Sign`; the sealer role may `kms:Sign`,
  `kms:GetPublicKey`, `kms:DescribeKey` and nothing else; the verifier needs none (it holds the *public* key pinned out of band).
  Deny `kms:ScheduleKeyDeletion`/`kms:DisableKey`/`kms:PutKeyPolicy` to everyone except break-glass.
* The sealer calls `Sign` with `MessageType=RAW` over the canonical signing message (`audit_anchor.signing_message`), exactly the request
  shape validated offline with botocore's service model in `clinical/tests/test_audit_anchor_publish_verify.py`. **The first real call is
  the first time this has ever run against KMS**; the rehearsal in §8 records the result.
* Export `GetPublicKey` once, convert to the registry entry (`audit_anchor_signing.registry_entry`), and pin it (§5). The private half never
  leaves KMS.

## 4. Sealer deployment (application account)

* Runs `python -m clinical.audit_anchor_service run-loop` as its own container/service with **only** the database role
  `clinical_audit_anchor` (EXECUTE on the six `audit_anchor_*` functions; no direct table rights) and the cross-account `audit-anchor-sealer` role.
  Credentials: workload identity / instance role assumed into the anchor account; **no long-lived keys, no secrets in the environment**.
* Required settings (names are defined in `audit_anchor_service.settings_from_environment`; no defaults for retention or lock mode):
  `CLINICAL_AUDIT_ANCHOR_*` for deployment id, bucket, lock mode (COMPLIANCE), retention days, region, KMS key id and the sealer's DSN.
  Interval: the cost/lag trade-off in the decision brief; `max-lag` for `monitor` must be set from it.
* `monitor` (or the `run-once` exit codes) feeds the paging route: exit 0 healthy, non-zero for lag, conflict, outage; events are written to
  `audit_anchor_events` and are bounded diagnostic JSON.

## 5. Independent verifier and the pinned trust registry

* Runs as a scheduled job (suggest daily plus after any incident) in the **verifier environment**, not on the database host:
  `python -m clinical.audit_anchor_service verify --trust <registry.json> [--max-lag N]`.
* Database access: the **read-only** `clinical_audit_verifier` role (SELECT on `audit_log` only; policy `audit_verifier_read`). Store access:
  the `audit-anchor-verifier` read-only role. It never calls a database function and never reads the ledger as truth.
* **Pinning:** the registry JSON (public keys only; `not_before_seq`, `valid_until_seq`, `revoked_from_seq`) is committed to a repository the
  DBA team cannot push to (CODEOWNERS = security), **and** its SHA-256 is recorded in the decision log and checked by the job before each run
  (the job refuses to run if the digest differs). Changing the registry requires two approvals.
* Exit codes the scheduler must map to pages: 0 ok; 1 operational; **2 tamper (page immediately)**; 3 missing/late anchors; 4 configuration.
* The job's own host clock and the store's version timestamps are the only independent clocks; automated comparison of the store's
  timestamps with the signer time is a known gap (design §7) to close during the rehearsal.

## 6. Key rotation and revocation (procedures to rehearse)

1. **Planned rotation:** create the new KMS key; export its public key; add a registry entry with `not_before_seq = N+1` and set the old
   key's `valid_until_seq = N` (N = the last seq the old key signs); deploy the registry (two approvals); switch the sealer's key id at a
   batch boundary; run `verify` and confirm both key eras verify.
2. **Retirement:** the old key stays in the registry **forever** (history must stay verifiable); only its signing permission is removed.
3. **Suspected compromise / revocation:** set `revoked_from_seq` on the key at the first suspect seq; run `reattest --from-seq S` with
   the new key to write **new versions** of the affected objects (the old versions remain, locked); the verifier reports the old ones as
   `superseded_anchor` warnings and accepts the re-attested versions only if the key is trusted for that seq. Re-attestation re-signs the
   *same* batch digest; it cannot hide a database change because the verifier re-hashes the live rows.
4. Document who may approve each step and keep the old/new public-key fingerprints in the decision log.

## 7. Outage, recovery and re-attestation (behaviours already tested offline; to be rehearsed for real)

| Event | Expected behaviour | Evidence to capture in the rehearsal |
|---|---|---|
| Store unreachable | seal continues; publishing retries; `anchor_lag` grows; monitor pages at the threshold; nothing is lost (a batch without a receipt is *pending*) | outage drill: block the bucket endpoint for the sealer, observe events and paging, restore, observe drain |
| KMS unavailable | publish fails closed (nothing unsigned is ever written); same lag path | deny `kms:Sign` temporarily |
| Crash between write and receipt | next cycle lists the key, **adopts** the valid existing version, records the receipt (no duplicate) | kill the sealer after `PutObject` |
| Conflicting object at a key | publisher stops and alarms (`AnchorConflict`); verifier reports `anchor_conflict` | write a different valid-looking object under a rehearsal key |
| Database restored from backup | the sealer sees `table_behind_anchor` (rows missing relative to anchors) = the signal that history was lost or rolled back; the verifier reports TAMPER until an owner records an explained, approved restoration | restore a backup in the rehearsal and read the report |
| Registry/key compromise | §6.3 | tabletop plus one real re-attestation |

## 8. Rehearsal procedure (non-production, throw-away account)  **[NEEDS APPROVAL before any step]**

Cost control: use a single throw-away account, one bucket with a **very short** COMPLIANCE retention (the shortest the account allows; a locked
object stays in that account until it expires, so choose a retention you are content to pay storage for), one KMS key (deleted after rehearsal
with the minimum waiting period; note the key is billed per month, prorated hourly), a seal interval of minutes, and a few dozen batches. The
rehearsal's retention value is **not** the production retention and is not a recommendation.

1. Provision per §1 to §3 in the rehearsal account (human approval, billing alarm at a small fixed threshold).
2. Run the existing contract checks against the real bucket (versioning on; lock mode reported as COMPLIANCE by `head`; a deliberate delete
   of a locked version is **refused**; a deliberate retention shortening is **refused**; a second PUT to the same key creates a new version).
   Record the raw responses.
3. Run the sealer against a disposable PostgreSQL with generated audit rows for 24 h; run `verify`; expect exit 0.
4. Adversarial pass from the **DBA's point of view** (credentials a DBA would hold: database superuser, application-account admin):
   attempt to delete/overwrite/shorten anchors, change the bucket policy, sign with the key, or read the key: **all must be refused**.
   Then tamper with the database (edit, delete, insert, truncate, disable the trigger) and confirm the verifier exits 2 with the right kind.
5. Rotation drill (§6.1), revocation + re-attestation drill (§6.3), outage drills (§7).
6. Capture evidence (command lines, raw responses, verifier reports, CloudTrail excerpts) into a dated evidence note for the reviewers.
7. Tear down per the owner's instruction; record what could not be deleted because of retention.

## 9. What this plan does not do

* It does not make PostgreSQL tamper-proof. A superuser can disable the triggers and change rows; the control is **detection**: any change
  to anchored history is detectable by the independent verifier, provided the key registry and the external store are out of the DBA's reach.
* It does not detect tampering with rows **not yet anchored** (the unanchored tail, bounded by the seal interval) and does not detect a
  change made and then *anchored* (garbage in, signed garbage out); it proves history did not change *after* anchoring.
* It does not protect against compromise of the anchor account itself, loss of the account, or the verifier being run against a stale or
  attacker-supplied registry; those are organisational controls described in §1 and §5.
