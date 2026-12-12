# External anchoring of the audit log: design, key custody and the provider decision

Companion to `docs/AUDIT_LOG_INTEGRITY.md`. **Nothing here has been provisioned.** No bucket, KMS key, IAM role or account exists, no
cost has been incurred, and no provider has been chosen by the owner. §6 is the decision and approval needed.

## 1. Architecture

```
 PostgreSQL (DBA-controlled)                        sealing service (own host/identity)              external, DBA-unreachable
 ┌────────────────────────┐   audit_anchor_seal()   ┌───────────────────────────────┐   PutObject    ┌──────────────────────────┐
 │ audit_log (append-only │ ───────────────────────▶│ role clinical_audit_anchor    │ ─────────────▶ │ object store, versioned, │
 │  triggers)             │   ids, counts, digests  │ builds anchor JSON, SIGNS it  │  + retention   │ COMPLIANCE-mode lock     │
 │ audit_anchor_* ledger  │◀─────── receipt ────────│ (KMS Sign / key file)         │    lock        │ audit-anchors/<dep>/<seq>│
 └────────────────────────┘                         └───────────────────────────────┘                └────────────┬─────────────┘
              ▲ raw rows (read-only role)                                                                           │ read-only
              └────────────────────────── independent verifier (auditor's host) ◀── trust registry (pinned) ◀───────┘
```

* **Batch**: the contiguous id range `(after_log_id, last_log_id]`, its row count, `range_digest` (SHA-256 over `log_id:rowdigest` lines in
  id order; each row digest is SHA-256 of a length-prefixed canonical form, UTC microsecond timestamp), `prev_batch_digest` (hash chain),
  and `sealed_at`. `batch_digest` is the SHA-256 of that header. Gaps in `log_id` (rolled-back inserts) are legitimate and are covered:
  the range digest contains the ids.
* **Anchor object** `audit-anchors/<deployment>/<seq:012d>.json`: `{anchor: {schema, deployment_id, seq, ranges, counts, digests,
  sealed_at_us, signed_at_us, key_id, algorithm}, signature}`; the signature covers a domain tag and the canonical JSON of the whole body
  (key id and algorithm included). Contains **no** organisation, user, resource or content: ids, counts and digests only.
* **Sequence and time**: `seq` is contiguous from 1 and chained by `prev_batch_digest`; `sealed_at_us` never decreases; `signed_at_us ≥
  sealed_at_us`. These times are asserted by the database clock and the signer's clock. The store's own version timestamps (visible in the
  provider console and in S3 `ListObjectVersions`) are the only *independent* clock and are not yet compared automatically (see §7).
* **Ordering safety**: `log_id` is assigned at `nextval()` but visible at COMMIT. The sealer reads its upper bound, then requires that no
  other backend holds a row-exclusive lock on `audit_log` (an in-flight INSERT holds one from statement start to commit); only then does it
  read the range. Rows taking an id later are above the bound. Requires `CACHE 1` on the sequence (migration refuses otherwise).
* **Idempotency**: one object key per seq; before writing, the publisher lists the key — a valid matching version is **adopted** (crash
  recovery), anything else is a **conflict** that stops publication and alarms. Receipts are `UNIQUE (seq, store_id)`.

## 2. What the verifier does and does not trust

Trusts: the trust registry file (public keys; pinned outside the database), the external store's contents *as signed*. Does **not** trust any
PostgreSQL function, the ledger tables, or receipts: it reads raw audit columns, rebuilds the canonical form and hashes in Python.
Detects: modified/deleted/inserted/reordered rows; table shorter than anchored; ledger ≠ external; invalid/forged/untrusted-key/retired-key/
revoked-key signatures; conflicting anchors; holes in the sequence; broken chain; time regression; unreadable store (never "no anchors");
anchor lag. Cannot detect: pre-seal tampering, the unanchored tail, joint compromise of key and store, a compromised verifier host.

## 3. Key custody, rotation, revocation, recovery

* **Production signer: asymmetric KMS key** (AWS KMS `ECC_NIST_P256`, `ECDSA_SHA_256`). The private key never leaves the service. Key policy
  grants `kms:Sign` to the sealing service's role **only**; `kms:GetPublicKey` to operators; **no** grant to any database-administration
  identity; key administrators and key users are different principals; deletion has the maximum pending window; CloudTrail on the key is
  shipped to the same locked storage. Request shape validated against botocore's model; **never run against a real KMS key.**
* **Fallback signer: Ed25519 key file** on a mounted secret (0600, service user). Acceptable for staging. It is as strong as that host: whoever
  administers the DB *and* can read that mount can forge anchors. Every anchor records its `algorithm`, so the verifier reports which grade it saw.
* **Never**: in source, a database table, a log, an ordinary env file. The service refuses a key in any `CLINICAL_AUDIT_ANCHOR_*` variable;
  tests assert no key bytes reach logs, ledger, events or store, and no PEM is committed.
* **Key ids** are unique and never reused (`kms-2026a`). The **trust registry** (public keys only, JSON, `docs`-style review in version
  control with signed commits plus an offline copy held by the auditor) maps `key_id → algorithm, public key, not_before_seq,
  valid_until_seq, revoked_from_seq`.
* **Rotation (planned)**: create the new key; note the next seq `N` (`SELECT max(seq)+1`); add the new key with `not_before_seq=N`; set the
  old key's `valid_until_seq=N-1`; deploy the registry; switch `CLINICAL_AUDIT_ANCHOR_KEY_ID`/KMS id; run; verify. Old anchors verify forever.
* **Revocation (suspected compromise)**: set `revoked_from_seq` on the key to the first batch it may have signed under attacker control;
  create the replacement key (`not_before_seq` ≤ that seq); `python -m clinical.audit_anchor_service` re-attest (`reattest`) every batch from
  that seq under the new key — a **new version** of the same object key, the original is never removed. The verifier then accepts the
  trusted copy, reports the revoked copy as `superseded_anchor` (warning) and reports `anchor_conflict` if the two disagree.
  If the *store* credentials may also have leaked, treat as joint compromise (§2): freeze, preserve, investigate out of band.
* **Loss of the signing key**: not a data-loss event. Register a new key at the next seq; the gap in *signing authority* is recorded in the
  registry note. Anchors already stored remain verifiable with the public key.
* **Loss of the trust registry**: rebuild from the KMS public keys (`GetPublicKey`) and the key-id history in the version-control log.

## 4. Failure modes and monitoring

`run-once`/`run-loop` exit codes: 0 ok, 1 operational (store/signer down: retried), 2 tampering, 3 missing/late, 4 configuration.
Page on: any 2; any 3 persisting over two cycles; `publish_backlog` (default >30 min); `anchor_lag` (default >15 min). **Monitoring must
not live only in the database** (a DBA can stop the sealer and edit its status): run `verify --max-lag` from the auditor's host on a schedule;
a missing newer anchor while the table has newer rows is reported there as `anchor_lag`.

## 5. Provider comparison (no prices quoted; nothing provisioned)

Requirements: write-once retention enforced **by the provider**, not by our code; no principal reachable by the DB administrator can shorten
it; an independent signing key in a service that exposes a Sign operation but not the key.

| Option | Immutability | Key custody | Retention | Complexity for GEPER | Notes |
|---|---|---|---|---|---|
| **AWS S3 Object Lock, COMPLIANCE mode + KMS asymmetric key, in a separate AWS account** | Provider-enforced; no user (root included) can shorten retention or delete a locked version during retention | KMS never exports the private key; key policy separates signer from administrators | Per-object retain-until, extend-only | **Lowest**: `S3ObjectStore` already exists and is the founder-approved D-07 provider; this is a second bucket + account | Region choice (e.g. an India region) is a Legal/Privacy call; anchors contain no personal data. Account closure/suspension is an organisational risk to plan for. |
| AWS S3 Object Lock, GOVERNANCE mode | Bypassable by any principal with `s3:BypassGovernanceRetention` | as above | as above | same | **Refused by default** by this service (`ACCEPT_GOVERNANCE_MODE=1` to accept knowingly). Not sufficient for criterion 4. |
| Azure Blob immutable storage (time-based retention, **locked** policy) + Key Vault / Managed HSM sign | Provider-enforced once the policy is locked | HSM-backed keys; Sign without export | Extend-only | Medium: **no provider class exists here**; needs a new `FinalArtifactStore` implementation and the contract suite | Only if the hospital's cloud is Azure. |
| Google Cloud Storage bucket lock (locked retention policy) + Cloud KMS asymmetric sign | Provider-enforced once locked | KMS/HSM | Extend-only | Medium: new provider class + contract suite | Same condition. |
| On-premises MinIO object lock (compliance) + HSM | Enforced by software the on-prem admins run — **the DB administrator may be the same team**; weakest independence | HSM (e.g. network or USB HSM) | extend-only | High: operate it, separate duties, backups | Already marked "no provider claimed to work" in `artifact_store.py`. Acceptable only with a different organisational owner than the DBA. |
| RFC 3161 trusted timestamp authority (add-on) | Third party signs `batch_digest` + time | TSA's key | n/a | Low–medium | Gives an independent **clock** for the missing check in §1. Optional second layer; not a storage replacement. |
| Public transparency log (Sigstore Rekor etc.) (add-on) | Public append-only log | n/a | n/a | Low | Publishes digests and timing publicly; hash-only, but metadata exposure is a Legal call. |

**Recommendation (engineering, not a decision):** AWS S3 Object Lock COMPLIANCE + a KMS ECC_NIST_P256 key, both in a **separate AWS account**
whose root and administrators are not the DBA team, written by a cross-account role limited to `s3:PutObject` (+ `GetObject`,
`ListBucketVersions`, `GetObjectVersion` for the sealer's idempotency check) and **no** `s3:DeleteObject*`, `s3:BypassGovernanceRetention`,
`s3:PutBucketObjectLockConfiguration`, `s3:PutObjectRetention` (shortening), lifecycle or replication-delete rights. Cost: **to be
obtained from the provider's current price list and the owner's agreement**; the volume to price is: ≤ 1,440 PutObject + 1,440 KMS Sign
per day at a 60 s interval (≤ ~525,600 objects of ~1 KB per year); a 15–60 min interval divides that by 15–60.

## 6. What must be approved and provisioned before closure (not done here)

1. Provider decision (above) and budget; 2. a separate cloud account with different owners; 3. the bucket (versioning + Object Lock enabled
at creation, default COMPLIANCE retention, block public access, bucket policy denying delete/bypass, access logging to a second locked
bucket); 4. the KMS key and policy; 5. two IAM identities (sealer: write; verifier: read-only); 6. the retention period (Legal; this service
requires `CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS` and has no default); 7. run `scripts/run_artifact_store_contract.py`-style contract checks
against the real bucket (versioning, lock mode COMPLIANCE actually reported by `head`, conditional behaviour, a deliberate delete attempt
refused); 8. the DBA and security reviews of migration 0028 (`docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md`); 9. a scheduled external
`verify` job and its paging route; 10. the registry pinned and a rotation drill performed.

## 7. Known gaps (honest list)

* The real provider is unexercised: **S3ObjectStore has not run against any real bucket**, and nothing was run against a real KMS key.
* The store's independent timestamps are not compared; only signer/DB clocks are checked for monotonicity.
* A conditional create-only write (`If-None-Match: *`) is not used; idempotency relies on list-then-write under the DB advisory lock plus the
  verifier's conflict detection. Add it when the contract suite runs against real S3.
* The verifier is `O(rows)`; it streams but re-reads the whole sealed table. Add a "verified up to seq N" checkpoint (itself signed) if the
  table grows past what an overnight run covers.
* The first `ALTER TABLE ... DISABLE TRIGGER` by an owner is not itself alarmed (no event trigger was added: a superuser can drop it, and it would
  affect every DDL statement in the database). The verifier sees the consequence.
