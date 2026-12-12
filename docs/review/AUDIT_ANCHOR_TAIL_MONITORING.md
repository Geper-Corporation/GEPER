# The unanchored audit-log tail: how it is monitored, what protects it, and what does not

Companion to `docs/AUDIT_LOG_INTEGRITY.md`. **Status: implemented in code and tests; the paging route and the real run are not set up.**

## 1. What the tail is
The anchor service seals `audit_log` rows into batches at an interval and signs them into an external store. The **tail** is every row with
`log_id` greater than the last *anchored* id: rows written since the last successful seal-and-publish. Its size is bounded by
(seal interval) + (publish delay). Nothing external vouches for the tail yet.

## 2. What the tail is protected by (preventive, and only against non-superusers)
* Append-only triggers on `audit_log` (BEFORE UPDATE / DELETE per row, BEFORE TRUNCATE): refused for the table owner and every application role.
* Least privilege: the application roles hold INSERT (and tenant-bound SELECT where they had it); the anchor role cannot read or write audit rows;
  the verifier role is read-only (`docs/review/AUDIT_ANCHOR_REVIEW_EVIDENCE.md`, Q3 to Q3c).
* **None of this stops a PostgreSQL superuser**: `ALTER TABLE ... DISABLE TRIGGER` or `session_replication_role = replica` bypasses the triggers
  (the test `test_it_is_NOT_a_barrier_against_a_superuser_and_this_test_says_so` demonstrates it). For the tail there is nothing downstream
  that detects such an edit **until the row is anchored**.

## 3. The limitation, demonstrated (not hidden)
`test_LIMITATION_an_edit_inside_the_unanchored_tail_is_not_detectable_and_once_sealed_the_edited_value_is_what_is_signed`
(`clinical/tests/test_audit_anchor_publish_verify.py`) and rehearsal step 8 show the three facts together:
1. The verifier reports the tail (`unanchored_tail`, a warning, exit 0 when nothing else is wrong); it does not call a tail edit tampering.
2. A superuser's edit inside the tail is therefore **not detectable**.
3. When the edited row is sealed, the **edited value is what gets signed**. The control proves history did not change *after* anchoring; it
   cannot prove a row was correct before it.
Anything after anchoring is caught (`rows_modified`, `rows_deleted`, ...): same test, last assertion.

## 4. How the tail is monitored (implemented)
| Signal | Where | Meaning | Reaction |
|---|---|---|---|
| `anchor_lag` | sealer (`evaluate_health`), verifier (`--max-lag`) | the oldest unanchored row is older than `CLINICAL_AUDIT_ANCHOR_MAX_LAG_SECONDS` (sealer) / `--max-lag` (verifier) | the tail is too long: the sealer is down, busy or blocked; exit non-zero (3 for the verifier); page |
| `publish_backlog` | sealer | sealed batches unpublished longer than `CLINICAL_AUDIT_ANCHOR_MAX_UNPUBLISHED_SECONDS` | the store or the KMS key is unreachable; batches stay pending, nothing is lost; page |
| `table_behind_anchor` | sealer and verifier | the table's highest id is below an anchored id: rows removed or the table reset | **treat as tampering**: exit 2 |
| `late_rows_detected` | sealer (`audit_anchor_recent_check`) | rows appeared in a range already sealed, or a sealed range no longer hashes to its digest | **treat as tampering**: exit 2 |
| `unanchored_tail` | verifier | informational: how many rows and how old | dashboards; no page by itself |
| seal busy | sealer | an in-flight writer holds the table; the sealer refuses to guess and retries | exit 1 if persistent |

Exit codes (sealer cycle and verifier): 0 ok, 1 operational, 2 tamper, 3 missing or late, 4 configuration. Events are also written to
`audit_anchor_events` (bounded diagnostic JSON, no audit content). Everything above is covered by tests listed in the review evidence.

## 5. What protects the tail better (decisions and work NOT done)
These are recommendations for the owner and Security; none is implemented by this change.
1. **Shorter seal interval.** The tail shrinks with the interval; cost is small (`AUDIT_ANCHOR_DECISION_BRIEF.md` §4). The residual window never reaches zero.
2. **A second, independent near-real-time copy of audit events** (for example streaming each audit write to a separate log service the DBA cannot
   alter). That would cover the tail the way anchors cover history. Not built; it needs a destination decision and a data-protection review
   because the stream would carry audit content.
3. **Alert on the act of tampering, off-host.** Ship PostgreSQL logs with DDL logging (`ALTER TABLE ... DISABLE TRIGGER`, `ALTER SYSTEM`, role
   changes) to a system the DBA team cannot edit. No event trigger was added in the database itself: a superuser can drop it, and it would sit
   on every DDL statement in the cluster. Off-host logging is the realistic control.
4. **Restrict who is a superuser** and use the managed-service administrator model where the provider does not give the application owner
   superuser rights; the existing managed-PostgreSQL preflight (`scripts/managed_pg_preflight.py`) is the place to enforce it.
5. **Run `verify --max-lag` on a schedule shorter than the audit retention you care about** so lag and table-behind alarms are seen quickly.

## 6. Operator checklist
* The sealer runs continuously; its exit code and `anchor_lag` / `publish_backlog` page the on-call route (not yet configured).
* The verifier runs on a schedule from an environment the DBA does not control, with the pinned registry; exit 2 pages security immediately.
* Review `audit_anchor_events` weekly for `publish_failed` clusters; they predict lag.
* Decide and record the acceptable tail (the maximum lag) with Security: that number is a risk acceptance, not a technical default.
