# Audit-log integrity (QA-FINDING-003, tracked as QA-BUG-003)

**Status: PARTIALLY FIXED.** The code, the migration and the tests are done and pass against real PostgreSQL. The finding is **not** closed,
because the control that matters against a PostgreSQL superuser, an external signed copy in storage the database administrator cannot
rewrite, has been **built and tested only against a simulated store**. No bucket, key or signing identity exists. Section 7 lists exactly
what is left and who must do it.

## 1. The threat, stated without comfort

`audit_log` records who read and changed genetic data. Before migration 0028 it was protected by privileges alone: the five application
roles could not UPDATE, DELETE or TRUNCATE it, but the table owner and any superuser could rewrite it silently, and nothing in the
database could tell. PostgreSQL cannot defend a table against the people who administer PostgreSQL: a superuser can disable triggers
(`ALTER TABLE ... DISABLE TRIGGER`, `SET session_replication_role = replica`), redefine functions, edit the ledger, and restore an old
backup. **Nothing in this change claims to prevent that.** The control is *detection*: evidence is copied, signed, to somewhere the
database administrator cannot reach, and compared against the live table by a verifier the database administrator does not run.

## 2. What was added (migration 0028, `clinical/audit_anchor*.py`)

| Layer | What | Stops / detects |
|---|---|---|
| Triggers | `BEFORE UPDATE`, `BEFORE DELETE`, `BEFORE TRUNCATE` on `audit_log` refuse for **every** role, owner included | Stops accidental or careless rewrites and any non-superuser path (a role that gains UPDATE by mistake, a mis-scoped grant). Does **not** stop `DISABLE TRIGGER`, `session_replication_role`, or dropping the trigger. |
| Ledger | `audit_anchor_batches` (ordered, contiguous, hash-chained ranges of audit rows), `audit_anchor_receipts`, `audit_anchor_events`; all append-only | Early warning only. A superuser can edit these too. |
| Sealer | `audit_anchor_seal()` cuts the next range only when no INSERT into `audit_log` is in flight | A late-committing row can never fall between two batches. |
| External anchor | each batch is signed (Ed25519 file key or an AWS KMS key) and written, with a retention lock, to a separate object store | **This is the part a superuser cannot change.** |
| Independent verifier | `python -m clinical.audit_anchor_service verify --trust FILE` recomputes every sealed range from raw rows **in Python** and compares with the signed copies | Detects modified, deleted, inserted, reordered rows, truncation, a rewritten ledger, a forged or missing or conflicting anchor, a broken chain, time running backwards, anchor lag. |

### 2a. Client context on audit rows (migration 0034, QA-OBS-004)

Audit rows written while serving an HTTP request now also record the client address (`ip_address`, the existing trusted-proxy-aware resolution) and a sanitised, 256-character User-Agent (`user_agent`, new nullable column). Both are **personal data**; they live only in the append-only audit log, and the audit-retention period is still an open decision, not a default. The digest covers the new column without disturbing history: `geper-audit-row/1` is unchanged and used for every row with no user agent; a row that has one is hashed as `geper-audit-row/2` (the /1 fields plus the user agent), by both the SQL function and the independent Python verifier, which agree. A deployment verifying with an older verifier would fail only on rows that carry a user agent, so upgrade the verifier with the migration. The rollback of 0034 refuses while any row holds a user agent.

**Retention of the client context.** `ip_address` and `user_agent` are columns of `audit_log`, so the existing position applies without change: ruling D7 (`clinical/retention.py`) exempts the audit log from retention and makes it never a purge target, and LP-2 (`docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md`) records that no audit-log period has been decided. **No retention period is invented for the new columns or for the QC-correction and duplicate-patient decision tables.** What is enforced meanwhile: no application role can UPDATE or DELETE them, no purge implementation or retention class names them, and nothing redacts them; `clinical/tests/test_qa_retention_for_client_context_and_decision_records.py` pins that. Deciding a period (and whether a User-Agent or address may be redacted earlier than the row) is Legal/Privacy's decision under LP-2; it would be a separate, audited operation.

## 3. Roles and privileges (least privilege, tested)

* `clinical_audit_anchor` (NOLOGIN until the DBA grants it): `EXECUTE` on six `audit_anchor_*` functions and `SELECT` on the three ledger
  tables. **No privilege of any kind on `audit_log`** or any tenant, patient, report or session table; no row policy; cannot disable
  triggers, create or replace functions, or change `session_replication_role`. The sealer never sees an audit row's content: the
  `SECURITY DEFINER` functions return counts, ids and digests.
* `clinical_audit_verifier` (NOLOGIN until the DBA grants it): column `SELECT` on `audit_log` for every organisation (that is what an audit
  is) through one added row policy, and `SELECT` on the ledger. It can write nothing. It is for the auditor, not for the sealing service.
* Every other role: nothing on the new objects. `clinical_platform` could not read `audit_log` rows it did not write because of RLS; that
  limitation is removed *for this feature* by giving the anchor role no table access at all (functions run as the owner) instead of
  widening any existing role.
* The ledger holds ids, counts, digests and times: no organisation, user, resource or content, so there is no tenant data to isolate and
  the existing audit policies (tenant-bound, platform, provisioning, auth, retention) are unchanged (a test pins the policy set).

## 4. Reliability

Sealing never depends on the external store: an outage delays *anchoring*, never an audit row. A batch with no receipt is pending by
definition; nothing is "marked failed". Publishing retries with back-off, stops at the first batch that will not publish (so the
verifier's hole detection stays meaningful), records a `store_unreachable` / `publish_failed` / `publish_conflict` event, and returns a
non-zero exit. A crash between the store write and the receipt is recovered by **adopting** the object already there (never writing a
second version); a different object under the batch's key is a **conflict** and is never overwritten. Duplicate receipts are prevented by
`UNIQUE (seq, store_id)`. Alerts (`anchor_lag`, `publish_backlog`, `late_rows_detected`, `table_behind_anchor`, `seal_busy`) are written to
the event table, logged at ERROR and drive the exit code (`0` ok · `1` retry · `2` tampering · `3` missing/late · `4` configuration).

**Hardening after the post-merge audit** (`clinical/tests/test_audit_anchor_service_gaps.py`): (1) `reattest` refuses, before signing anything, any
ledger row that does not hash to its own `batch_digest`, so a doctored row is never given a fresh signature; (2) `run-loop` survives a dropped
database connection (it reconnects next cycle, exits non-zero after `--max-consecutive-failures` consecutive failures, and ends cleanly on SIGTERM
with the worst exit code seen); (3) an object already in the store is adopted only if its signature is confirmed (by the service's own key, or
by a trust registry), otherwise it is a conflict and no receipt is recorded.

## 5. What the guarantee is

1. A row sealed into a batch that was published to the external store **cannot be altered, deleted, inserted-around or reordered without
   the verifier reporting it**, provided the verifier runs where the database administrator cannot influence it, with a trust registry
   pinned outside the database, against the external store.
2. Rows after the newest anchor are **not covered** (the lag is reported). Rows altered **before** they were sealed are not detectable.
3. Signatures are checked against public keys with sequence windows (rotation, retirement, revocation).
4. If the signing key **and** the external store are both compromised, the control fails.

## 6. What was tested (real PostgreSQL 16; `clinical/tests/test_audit_anchor_*.py`, 130 tests, including 7 migration-structure pins)

UPDATE/DELETE/TRUNCATE by owner and by every application role; trigger-bypass by a superuser (shown to *succeed*, then detected);
role privileges for anchor/verifier/others; cross-organisation isolation; sealing order, gaps, contiguity, in-flight-writer refusal,
advisory-lock exclusion, isolation-level and sequence-cache refusal, a four-writer concurrency hammer; Python/SQL agreement on the
canonical form for hostile data; modified/deleted/inserted/reordered/truncated rows; a *consistent* rewrite of rows **and** ledger;
edited, removed, swapped, forged, conflicting external anchors; broken chain; backwards time; unreadable store; outage and in-order
recovery; transient retry; signer outage; crash-then-adopt; conflict; duplicate receipts; key rotation, retirement, not-yet-valid,
revocation and re-attestation; KMS request shape (botocore model); no key material in logs, ledger, events or store; no PEM committed.

## 7. Closure status and what remains

| Criterion | Status |
|---|---|
| 1. Audit records independently anchored | **Not met in operation.** Implemented; only exercised against a simulated store. |
| 2. Signatures independently verifiable | **Met** (public keys + trust registry; tested). |
| 3. Historical tampering detected | **Met** in test. |
| 4. External destination cannot be rewritten by the PostgreSQL administrator | **Not met.** Requires a provisioned object-locked bucket in a separate account and a signing identity the DBA does not hold (`docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md` §6). An in-memory store proves nothing here. |
| 5. Key custody and rotation documented | **Documented**; the production key does not exist. |
| 6. Failure and recovery paths tested | **Met** in test. |
| 7. DBA and security reviews completed | **Not done.** `docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md` is the review package. |

**Exact status: PARTIALLY FIXED.** Do not mark FIXED until 1, 4 and 7 are true.

### Evidence levels (kept separate on purpose)

| Level | State |
|---|---|
| Implemented in code | Yes: migration 0028 + rollback + `schema.sql`; `audit_anchor.py` (independent verifier), `audit_anchor_signing.py` (KMS signer, file signer, trust registry), `audit_anchor_service.py`. |
| Verified through automated tests | Yes: real PostgreSQL 16 integration tests and an in-memory/moto store; the KMS signer only against botocore's service model (request shape), never a real key. |
| Verified against real external infrastructure | **No.** No real bucket, KMS key, IAM policy or separate account has been exercised. |
| Independently reviewed | **No.** DBA and security review packages exist (`docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md`); no review has happened. |
| Approved for production | **No.** Provider, budget, retention and account separation are undecided. |

**What this control is, and is not.** The audit log is **not tamper-proof**: a PostgreSQL superuser can disable the triggers and change rows.
The control is *tamper evidence*: once a range of rows has been anchored (signed, in a store the DBA cannot rewrite) any later change to
those rows, deletion, insertion, reordering, or rewriting of the local ledger is detectable by the independent verifier. It does **not**
detect changes to rows not yet anchored (the unanchored tail, bounded by the seal interval), does not make a tampered row *wrong before it is
anchored* detectable, and is only as strong as the separation of the external store, the signing key and the pinned key registry from the DBA.

Next steps: `docs/review/AUDIT_ANCHOR_INTEGRATION_PLAN.md` (non-production integration plan) and
`docs/review/AUDIT_ANCHOR_DECISION_BRIEF.md` (provider, account, Object Lock, KMS, cost and retention decisions).

Detailed, per-criterion evidence at each level, the remaining external dependencies, the review package, the unanchored-tail analysis and the
non-production rehearsal are in `docs/review/AUDIT_ANCHOR_ACCEPTANCE_MATRIX.md`, `docs/review/AUDIT_ANCHOR_REVIEW_EVIDENCE.md`,
`docs/review/AUDIT_ANCHOR_TAIL_MONITORING.md` and `docs/review/audit_anchor_rehearsal/README.md`.
