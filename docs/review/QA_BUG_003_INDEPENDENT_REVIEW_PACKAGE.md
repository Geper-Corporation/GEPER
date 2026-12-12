# QA-BUG-003: independent security / DBA review package

Status: **PARTIALLY FIXED. The audit log is NOT tamper-proof and this is NOT production-ready.**
What is done is the software side. What remains is real infrastructure and two independent sign-offs.

## 1. What the software does today

* Hash-chained audit rows; verifier covers `user_agent` via `geper-audit-row/2`.
* Anchor sealing and verification code, with emulated and moto-backed (S3 and KMS) rehearsals.
* Tail-monitoring and a rehearsal script (`scripts/audit_anchor_rehearsal.py`).

## 2. Reviewer reading list

| Document | Purpose |
|----------|---------|
| `AUDIT_ANCHOR_ACCEPTANCE_MATRIX.md` | What each control claims and its evidence |
| `AUDIT_ANCHOR_DBA_RUNBOOK.md` | DBA procedures |
| `AUDIT_ANCHOR_DECISION_BRIEF.md` | Decisions needed |
| `AUDIT_ANCHOR_REVIEW_EVIDENCE.md` | Evidence index |
| `AUDIT_ANCHOR_INTEGRATION_PLAN.md` | Integration steps |
| `AUDIT_ANCHOR_TAIL_MONITORING.md` | Tail-truncation monitoring |
| `docs/AUDIT_LOG_INTEGRITY.md` | Integrity model and limits |

## 3. Automated evidence (local, this branch)

* All `clinical/tests/*anchor*.py`: 153 passed, with `moto[s3,kms]` installed (previously 1 skipped).
* 25 further rehearsal and emulated-anchor tests passed.
* These run against emulated storage. They prove the code, not the infrastructure.

## 4. What only real infrastructure can prove (NOT done)

1. A bucket with **COMPLIANCE-mode Object Lock**, in a **separate account** from the application.
2. A **KMS or Ed25519 signing key** that the application host cannot export, with the sealing done on a **separate host**.
3. **Trust-registry pinning** of the signing key's public half on the verifier.
4. A **scheduled verification job** with alerting, and a tested failure path.
5. A rehearsal of the DBA runbook against that real stack, including a tamper attempt and a restore.

No paid cloud resource was created, and none will be without explicit approval.

## 5. Sign-offs required

| Role | Scope | Name / date |
|------|-------|-------------|
| Independent security reviewer | Threat model, key custody, separation | |
| Independent DBA | Append-only enforcement, runbook rehearsal | |
| Legal / Privacy | Retention interaction (see `AUDIT_RETENTION_DECISION_LEGAL_PRIVACY.md`) | |

## 6. Known limits to state to the reviewers

* A database superuser can still alter rows and recompute the chain unless the external anchor is in place and verified.
* Until item 4.1 to 4.4 exist, anchors give detection only on the emulated path.
* Retention is undecided (R1 to R7); any purge or redaction would affect the verifier.
