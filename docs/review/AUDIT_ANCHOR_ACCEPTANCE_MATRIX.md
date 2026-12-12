# QA-BUG-003 (QA-FINDING-003): acceptance matrix, evidence and remaining external dependencies

**Exact status: PARTIALLY FIXED.** The audit log is **not** tamper-proof and the feature is **not** production-ready. It is a tamper-*evidence*
mechanism: changes to history that has been anchored in a store the database administrator cannot rewrite are detectable by an independent
verifier. Do not mark FIXED until every row below reaches "real infrastructure" **and** "independently reviewed" and the owner approves.

Evidence levels used in this document (never merged): **Code** = implemented; **Auto** = verified by automated tests (real PostgreSQL 16 and
in-memory/moto stores); **Real** = verified against real external infrastructure (a real bucket, KMS key, IAM, separate account); **Reviewed** =
independently reviewed by a DBA / Security reviewer; **Approved** = approved for production by the owner.

## 1. Criterion by criterion
| # | Criterion | Code | Auto | Real | Reviewed | Approved | Evidence (where) and what is missing |
|---|---|---|---|---|---|---|---|
| 1 | Audit records are independently anchored | Yes | Yes (in-memory store; moto S3 for the runner and `w6_emulated_anchor_checks.py`) | **No** | No | No | Sealer, signer, publisher, receipts: `clinical/audit_anchor_service.py`; tests `TestPublishing`, `TestOutageAndRecovery`. **Missing:** a run against a real Object-Lock bucket and real KMS key (rehearsal steps 1 to 4, `scripts/audit_anchor_rehearsal.py`). |
| 2 | Signatures can be independently verified | Yes | Yes (Ed25519 file signer; ECDSA P-256 DER signatures verify with plain `cryptography`; KMS request shape checked with botocore's model; moto KMS signature accepted by the registry) | **No** | No | No | `audit_anchor_signing.py`, `TestKmsSigner`, `w6_emulated_rehearsal_runner_checks.py`. **Missing:** a signature from a real KMS key verified with the exported public key (rehearsal step 3). |
| 3 | Historical tampering is detected | Yes | Yes (about twenty distinct tamper cases on real PostgreSQL, incl. consistent rewrite of rows and ledger) | **No** (against real anchors) | No | No | `TestTamperingIsDetected`, `TestExternalRecordTampering`; evidence table in `AUDIT_ANCHOR_REVIEW_EVIDENCE.md` §4. **Limit:** an edit inside the unanchored tail, made before sealing, is not detectable (test pins it; `AUDIT_ANCHOR_TAIL_MONITORING.md`). **Missing:** rehearsal steps 5, 7, 8 on real anchors. |
| 4 | The external destination cannot be rewritten by the PostgreSQL administrator | Partly: the service never deletes, overwrites or shortens, refuses GOVERNANCE mode and emulator endpoints; bucket and key policy are only a *template* | Partly: moto honours COMPLIANCE-mode delete refusal; **moto evaluates no IAM or bucket policy, so it proves nothing about the administrator** | **No** | No | No | `rehearsal-account.cfn.yaml` (cfn-lint clean, never applied), rehearsal step 6 (the DBA-reachable identity attempts delete, bypass, retention shortening, overwrite, signing; IAM simulation). **Missing:** a separate account with different administrators, the real bucket, the real key, and the adversarial pass. **This criterion is the least met.** |
| 5 | Key custody and rotation are documented | Yes | Yes (rotation, retirement, revocation, re-attestation tests) | **No** (no production key exists) | No | No | `docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md` §3 and integration plan §3, §5, §6; `TestKeyRotationAndRevocation`. **Missing:** an executed rotation and revocation drill with two real keys (rehearsal step 9) and a named key custodian. |
| 6 | Failure and recovery paths are tested | Yes | Yes (store outage, signer outage, transient retry, crash-then-adopt, conflict, duplicate receipts, late rows, truncation) | **No** (fault-injected only; no real outage) | No | No | `TestOutageAndRecovery`; rehearsal step 10 is fault-injected, not a real provider outage. **Missing:** a real denial/unreachability drill and a restore-from-backup drill. |
| 7 | DBA and security reviews are completed | n/a | n/a | n/a | **No** | No | The review package is prepared: `AUDIT_ANCHOR_REVIEW_EVIDENCE.md` (catalogue output, threat-to-test table, open points, blank sign-off), `AUDIT_ANCHOR_DBA_RUNBOOK.md`. **Missing:** the reviews themselves. |

## 2. What changed since this PR was opened (engineering work done without cloud access)
* A rehearsal runner (`scripts/audit_anchor_rehearsal.py`) that performs steps 1 to 10 against a real rehearsal account or, in an opt-in test, moto; guarded so it
  cannot run against a production database, an unconfirmed account or a bucket not named `rehearsal`. Its logic has run end to end against moto only.
* A review-only CloudFormation template and README for a throw-away account (not applied).
* A test pinning the unanchored-tail limitation; a tail-monitoring document; a DBA/security review evidence package with measured catalogue output.
* Not done, because they need your decisions or spend: any AWS resource, any real KMS call, any real bucket call, the DBA/security reviews, production approval.

## 3. Remaining external dependencies (each blocks at least one row above)
| Dependency | Owner | Blocks |
|---|---|---|
| Provider decision and budget approval (recommendation: AWS S3 Object Lock COMPLIANCE + KMS `ECC_NIST_P256`; prices must be confirmed in the AWS Pricing Calculator, see the decision brief) | Owner / Finance | 1, 2, 4, 5, 6 |
| A separate, throw-away rehearsal account, then the production anchor account with administrators who are not the DBA team (SCPs, root custody, break-glass) | Owner / Security | 4 |
| Legal decision on the retention period (none chosen here; the lock is irreversible), the region, and verifier data handling | Legal / Privacy | production bucket creation |
| Running the rehearsal (`audit_anchor_rehearsal.py run`) and retaining the evidence JSON and CloudTrail excerpts | Engineering after approval | 1 to 6 (Real) |
| Named DBA and security reviewers; their sign-off in `AUDIT_ANCHOR_REVIEW_EVIDENCE.md` §6 | Owner | 7 |
| A scheduled external verifier job in an environment the DBA does not control; a pinned trust registry under two-person control; paging for exit codes 2 and 3 and for `anchor_lag` | Security / Platform | operating the control |
| A decision on the maximum acceptable unanchored tail (seal interval) and on the optional second near-real-time audit copy / off-host DDL logging | Security | residual risk acceptance |
| A restore-from-backup drill and a real provider outage drill | Platform | 6 (Real) |
| Production approval | Owner | everything (Approved) |

## 4. Honest summary of the guarantees
* **Detection, not prevention.** A PostgreSQL superuser can still disable the triggers and change rows.
* **After anchoring**, edits, deletions, insertions, reordering and consistent rewrites of the local ledger are detected, provided the anchors live in a store and under a key the
  administrator cannot reach and the verifier uses a registry the administrator cannot change. **Today none of those three conditions has been demonstrated on real infrastructure.**
* **Before anchoring** (the tail, bounded by the seal interval), nothing is detected and a change that is later sealed is signed as written.
* The anchors protect integrity of history, not confidentiality, and not the correctness of what was originally logged.
