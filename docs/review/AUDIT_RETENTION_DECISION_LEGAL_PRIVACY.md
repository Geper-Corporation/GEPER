# Audit retention: decision required from Legal / Privacy

Status: **OPEN. No retention period is decided, proposed or implied by this document.**
Owner of the decision: Legal / Privacy (with DBA and Security consulted).
Related: ruling D7 (`audit_log` is exempt from retention and is never purged), LP-2 (no period decided),
`docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md`, `docs/AUDIT_LOG_INTEGRITY.md`.

## Why this is needed now

Two recent changes widened what is kept for ever under D7:

1. `audit_log.ip_address` and `audit_log.user_agent` (migration 0034) record the client context of each audited action.
   Both can be personal data.
2. Three decision tables record who decided what: QC correction requests and decisions (migration 0035) and
   patient duplicate decisions (migration 0036).

No code purges any of these. A test (`test_qa_retention_for_client_context_and_decision_records.py`) pins that
there is no purge implementation, no role with UPDATE or DELETE on them, and no period constant in the code.

## Questions for Legal / Privacy

| # | Question | Notes |
|---|----------|-------|
| R1 | What retention period, if any, applies to `audit_log` rows? | Today: none, rows are kept. Period must come from Legal. |
| R2 | Do `ip_address` and `user_agent` follow the row, or may they be redacted earlier? | Redaction would be an UPDATE to an append-only table. |
| R3 | What period applies to QC correction requests and decisions? | Clinical safety records; may belong with the sample record. |
| R4 | What period applies to duplicate-patient decisions? | They reference patient identity data. |
| R5 | What period applies to audit anchors (`CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS`)? | This setting has no default. It must not be shorter than whatever R1 allows to be purged, or the anchors cannot prove the rows. |
| R6 | Who authorises a purge or redaction, and how is it evidenced? | Needs a named approver and an audit record. |
| R7 | Is a legal hold mechanism required? | Affects whether purge can run at all. |

## Technical consequences of each outcome (no recommendation)

* **Keep for ever (current behaviour).** Nothing to build. Storage grows. Privacy exposure of IP and user-agent persists.
* **Purge rows after a period.** Needs a new, separately audited operation, a role with a narrow DELETE grant,
  an anchor policy that survives deletion (R5), and a verifier that tolerates a documented gap. The append-only
  triggers would need a controlled exception. This is new work and needs its own review.
* **Redact IP and user-agent only.** Needs a controlled UPDATE path for two columns, and the row hash scheme
  (`geper-audit-row/2` covers `user_agent`) would no longer verify redacted rows unless redaction is hashed in.
  This interacts directly with QA-BUG-003 anchoring.
* **Different periods per table.** Possible, but each needs R6 and R7 answers.

## What engineering will not do

* Invent a period or default. `CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS` stays unset by default.
* Add a purge job before the decision exists.
* Add an MRN or other new identifier as part of any retention scheme.

## Sign-off

| Role | Name | Decision / date |
|------|------|-----------------|
| Legal / Privacy | | |
| DBA | | |
| Security | | |
