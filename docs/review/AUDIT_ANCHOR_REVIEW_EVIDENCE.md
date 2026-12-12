# Audit-log anchoring (migration 0028): DBA and security review evidence package

**Status: prepared for review. No review has taken place; nothing here is a sign-off.** Evidence below was measured on a scratch
PostgreSQL 16.15 database built from `clinical/schema.sql`, and from automated tests; none of it comes from a real hospital database or real AWS.
Companion documents: `AUDIT_ANCHOR_DBA_RUNBOOK.md` (apply / verify / roll back), `AUDIT_ANCHOR_INTEGRATION_PLAN.md`,
`AUDIT_ANCHOR_DECISION_BRIEF.md`, `AUDIT_ANCHOR_TAIL_MONITORING.md`, `AUDIT_ANCHOR_ACCEPTANCE_MATRIX.md`.

## 1. What a reviewer is being asked to judge
| For | Question |
|---|---|
| DBA | Is the migration safe to apply and to roll back? Are the roles, grants, triggers and functions what they should be? What can a superuser still do, and is that honestly stated? |
| Security | Do the controls detect tampering with anchored history? Are the keys, the store and the trust registry separated from the people who could abuse them? Are the limits (tail, superuser, account closure) acceptable? |

## 2. Reproduce the evidence
```bash
# a scratch database, built from the shipped schema
createdb rehearsal_evidence && psql rehearsal_evidence -v ON_ERROR_STOP=1 -f clinical/schema.sql
psql rehearsal_evidence -X -f docs/review/audit_anchor_rehearsal/review_queries.sql        # sections 3.x below
# automated tests (real PostgreSQL)
CLINICAL_TEST_DSN=<scratch dsn> CLINICAL_TEST_DB_DISPOSABLE=1 python -m pytest clinical/tests/test_audit_anchor_*.py -q
# the migration path equals the schema.sql path (catalogue snapshots compare equal); the rollback chain runs 0028's rollback first
CLINICAL_TEST_DSN=<scratch dsn> CLINICAL_TEST_DB_DISPOSABLE=1 python -m pytest clinical/tests/test_verify_data11_migrations_and_rollback.py clinical/tests/test_onb_db_migration.py -q
```

## 3. Catalogue evidence (captured output of `review_queries.sql`)
```text
== Q1 migration ledger row
 version |        name         | checksum_prefix  
---------+---------------------+------------------
      28 | audit_log_anchoring | 56748b143559cf62
(1 row)

== Q2 triggers on audit_log and on the ledger
         table         |          trigger          |  state  | per_row | truncate_guard 
-----------------------+---------------------------+---------+---------+----------------
 audit_anchor_batches  | trg_aab_append_only_d     | enabled | t       | f
 audit_anchor_batches  | trg_aab_append_only_t     | enabled | f       | t
 audit_anchor_batches  | trg_aab_append_only_u     | enabled | t       | f
 audit_anchor_batches  | trg_aab_chain             | enabled | t       | f
 audit_anchor_events   | trg_aae_append_only_d     | enabled | t       | f
 audit_anchor_events   | trg_aae_append_only_t     | enabled | f       | t
 audit_anchor_events   | trg_aae_append_only_u     | enabled | t       | f
 audit_anchor_receipts | trg_aar_append_only_d     | enabled | t       | f
 audit_anchor_receipts | trg_aar_append_only_t     | enabled | f       | t
 audit_anchor_receipts | trg_aar_append_only_u     | enabled | t       | f
 audit_log             | trg_audit_log_no_delete   | enabled | t       | f
 audit_log             | trg_audit_log_no_truncate | enabled | f       | t
 audit_log             | trg_audit_log_no_update   | enabled | t       | f
(13 rows)

== Q3 table privileges (role x table); a blank means NO privilege
          role           |                                      privileges                                       
-------------------------+---------------------------------------------------------------------------------------
 clinical_app            | audit_log:INSERT
 clinical_audit_anchor   | audit_anchor_batches:SELECT  audit_anchor_events:SELECT  audit_anchor_receipts:SELECT
 clinical_audit_verifier | audit_anchor_batches:SELECT  audit_anchor_events:SELECT  audit_anchor_receipts:SELECT
 clinical_auth           | audit_log:INSERT
 clinical_retention      | audit_log:INSERT
 clinical_web            | audit_log:SELECT+INSERT
 clinical_worker         | audit_log:SELECT+INSERT
(7 rows)

== Q3b column-level SELECT on audit_log (the verifier reads the audited columns only; has_table_privilege above does not see column grants)
          role           |                                                selectable_columns                                                
-------------------------+------------------------------------------------------------------------------------------------------------------
 clinical_audit_verifier | log_id, org_id, user_id, timestamp, actor_role, action, resource_type, resource_id, outcome, details, ip_address
(1 row)

== Q3c what the verifier / anchor roles can NOT do on audit_log
          role           | privilege  | held 
-------------------------+------------+------
 clinical_audit_anchor   | DELETE     | f
 clinical_audit_anchor   | INSERT     | f
 clinical_audit_anchor   | REFERENCES | f
 clinical_audit_anchor   | TRIGGER    | f
 clinical_audit_anchor   | TRUNCATE   | f
 clinical_audit_anchor   | UPDATE     | f
 clinical_audit_verifier | DELETE     | f
 clinical_audit_verifier | INSERT     | f
 clinical_audit_verifier | REFERENCES | f
 clinical_audit_verifier | TRIGGER    | f
 clinical_audit_verifier | TRUNCATE   | f
 clinical_audit_verifier | UPDATE     | f
(12 rows)

== Q4 the six definer functions: owner, security definer, pinned search_path, who may EXECUTE
           proname           |  owner   | definer |                   config                    |         executable_by_clinical_roles          | public_can_execute 
-----------------------------+----------+---------+---------------------------------------------+-----------------------------------------------+--------------------
 audit_anchor_append_only    | postgres | f       | {"search_path=pg_catalog, public, pg_temp"} |                                               | f
 audit_anchor_batch_digest   | postgres | f       | {"search_path=pg_catalog, public, pg_temp"} |                                               | f
 audit_anchor_batches_chain  | postgres | f       | {"search_path=pg_catalog, public, pg_temp"} |                                               | f
 audit_anchor_field          | postgres | f       | {"search_path=pg_catalog, public, pg_temp"} |                                               | f
 audit_anchor_pending        | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor                         | f
 audit_anchor_recent_check   | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor,clinical_audit_verifier | f
 audit_anchor_record_event   | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor                         | f
 audit_anchor_record_receipt | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor                         | f
 audit_anchor_seal           | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor                         | f
 audit_anchor_status         | postgres | t       | {"search_path=pg_catalog, public, pg_temp"} | clinical_audit_anchor,clinical_audit_verifier | f
(10 rows)

== Q5 row-level security on audit_log: policies and the new verifier policy
       policyname       |  cmd   |             roles              
------------------------+--------+--------------------------------
 audit_verifier_read    | SELECT | {clinical_audit_verifier}
 auth_all               | ALL    | {clinical_auth}
 platform_read          | SELECT | {clinical_platform}
 provision_insert       | INSERT | {clinical_app}
 tenant_bound           | ALL    | {clinical_web,clinical_worker}
 tenant_bound_retention | ALL    | {clinical_retention}
(6 rows)

== Q6 the two new roles: no login, no superuser, no inherited membership
         rolname         | can_login | superuser | rolcreaterole | rolcreatedb | rolbypassrls | member_of 
-------------------------+-----------+-----------+---------------+-------------+--------------+-----------
 clinical_audit_anchor   | f         | f         | f             | f           | f            |         0
 clinical_audit_verifier | f         | f         | f             | f           | f            |         0
(2 rows)

== Q7 audit_log sequence cache (must be 1 for the sealing guarantee)
 seqcache 
----------
        1
(1 row)

== Q8 what a SUPERUSER can still do (the honest limit): disabling a trigger is allowed to the table owner / superuser
             note              
-------------------------------
 owner of audit_log = postgres
(1 row)
```
How to read it:
* Q1: the ledger row exists with the checksum of the committed file (`sha256sum clinical/migrations/0028_audit_log_anchoring.sql` must start with these characters).
* Q2: `audit_log` has three guards (UPDATE, DELETE, TRUNCATE) and each ledger table has the same plus, for the batch table, a chain trigger. All enabled.
* Q3/Q3b/Q3c: the application roles gained **nothing** on `audit_log` (INSERT, plus tenant-scoped SELECT where they already had it). The anchor role holds no privilege on
  `audit_log` or any tenant table (only SELECT on the three ledger tables). The verifier role reads the audited columns of `audit_log` (column-level) and the ledger, and holds none of
  INSERT/UPDATE/DELETE/TRUNCATE/REFERENCES/TRIGGER on `audit_log`.
* Q4: six `SECURITY DEFINER` functions are executable by `clinical_audit_anchor` (and, for the two read-only helpers, `clinical_audit_verifier`) only; PUBLIC cannot execute any; every one pins
  `search_path = pg_catalog, public, pg_temp`. The remaining four listed (`append_only`, `batch_digest`, `batches_chain`, `field`) are internal trigger/helper functions: not definer, not executable by any clinical role.
* Q5: **one policy was added** (`audit_verifier_read`, SELECT, verifier role only); the five existing tenant-isolation policies are unchanged.
* Q6: both new roles are `NOLOGIN`, not superuser, not createrole/createdb/bypassrls, members of nothing. **They cannot connect until a DBA grants login or `SET ROLE` through a deliberate step.**
* Q7: the sealing guarantee needs `CACHE 1`; the migration refuses to apply otherwise.
* Q8: the table owner is the migrating superuser. **A superuser can still disable the triggers.** This is stated, tested and expected: the control is detection, not prevention.

## 4. Threat to detection to test (all in `clinical/tests/`, real PostgreSQL unless noted)
| Threat | Expected result | Test |
|---|---|---|
| Non-superuser edits / deletes / truncates audit rows | refused by trigger / privilege | `test_audit_anchor_db.py::TestAuditLogIsAppendOnly` |
| Superuser bypasses the triggers | **succeeds** (shown), then detected after anchoring | `…::test_it_is_NOT_a_barrier_against_a_superuser_and_this_test_says_so` + `TestTamperingIsDetected` |
| Anchor role misuse (read audit rows, write ledger, drop triggers, change role) | refused | `TestAnchorRoleIsLeastPrivilege` |
| Search-path hijack of a definer function | no effect | `…::test_the_seal_functions_search_path_cannot_be_hijacked` |
| Row modified (incl. 1 microsecond, identical-looking JSON) / deleted / inserted into a gap / reordered / whole table replaced or wiped | `rows_modified` / `rows_deleted` / `rows_inserted`, exit 2 | `test_audit_anchor_publish_verify.py::TestTamperingIsDetected` |
| Rows **and** the local ledger rewritten consistently | caught by the external copy | `…::test_a_consistent_rewrite_of_rows_AND_the_database_ledger_is_still_caught_by_the_external_copy` |
| Anchor object edited / removed / forged with a rogue key / two valid-but-different anchors / swapped / chain broken / time runs backwards | `signature_invalid`, `missing_anchor`, `key_not_trusted`, `anchor_conflict`, `chain_break`, `time_regression` | `TestExternalRecordTampering` |
| Row committed late into a sealed range; table truncated | alarmed by the sealer itself | `TestOutageAndRecovery::test_a_row_that_commits_late…`, `…::test_truncation_is_alarmed_by_the_sealer_itself` |
| Out-of-order id visibility (BIGSERIAL assigned at nextval, visible at commit) | sealer refuses while a writer is in flight; requires CACHE 1 / READ COMMITTED | `TestSealing` (incl. four-writer concurrency test) |
| SQL and Python canonical forms disagree | byte-identical on hostile data | `TestCanonicalFormsAgree` |
| Store outage, KMS outage, crash between write and receipt, conflicting object, duplicate receipts | nothing lost, nothing duplicated, drains in order | `TestOutageAndRecovery` |
| Key rotation, retirement, not-yet-valid key, revocation, re-attestation | per registry windows | `TestKeyRotationAndRevocation` |
| Secrets in source, env, logs, ledger, events, store | none; refused by name | `test_audit_anchor_config.py::TestNoSigningSecretsAnywhereItShouldNotBe`, `::test_a_secret_in_the_environment_is_refused_by_name` |
| Emulated endpoint / GOVERNANCE mode used by accident | refused | `…::test_an_endpoint_override_is_refused_outside_a_test_harness`, `::test_governance_mode_is_refused_unless_knowingly_accepted` |
| Edit inside the **unanchored tail** | **not detectable** (limit, pinned by a test) | `…::test_LIMITATION_an_edit_inside_the_unanchored_tail…` |
| KMS request shape / DER signature | valid for botocore's service model; verifies with the exported public key (stubbed, and against moto's KMS in the opt-in runner test) | `TestKmsSigner`, `w6_emulated_rehearsal_runner_checks.py` |
| Migration, schema.sql and ledger checksum drift | pinned | `test_audit_anchor_migration_structure.py`, `test_verify_data11_migrations_and_rollback.py`, `test_onb_db_migration.py` |

## 5. Open points the reviewers should decide (raised by the author, not resolved)
1. **The verifier role reads every audit row of every organisation** (`audit_verifier_read` is `USING (true)`): resource ids, details and IPs included, because it must re-hash them. The environment that runs the
   verifier must therefore be treated like the database for data-protection purposes. Is a narrower design (verifier runs inside the database network, or hashes in-database) preferred?
2. A superuser disabling a trigger is **not itself alarmed** (no event trigger added; see `AUDIT_ANCHOR_TAIL_MONITORING.md` §5). Accept, or require off-host DDL logging?
3. The migration creates `NOLOGIN` roles. Who grants login/`SET ROLE`, and how are the sealer and verifier DSNs issued without a password in the environment?
4. The seal interval (maximum unanchored tail) is a risk acceptance for Security to set.
5. `KeyAdminRole`-style principals can rewrite a key policy; production needs an SCP and break-glass (integration plan §1).
6. The store's own timestamps are not yet compared with the signer's (design §7); a conditional create-only write (`If-None-Match`) is not used.
7. The verifier is O(rows) (streams the table). A signed "verified up to seq N" checkpoint is future work if the table outgrows an overnight run.
8. Retention is undecided and Legal-owned; the lock is irreversible.

## 6. Sign-off (blank until each review is done)
| Reviewer | Scope | Date | Outcome | Conditions / notes |
|---|---|---|---|---|
| DBA | migration, rollback, roles, grants, triggers, performance of seal/verify | | | |
| Security | threat model, key custody, store separation, registry pinning, tail acceptance | | | |
| Legal / Privacy | retention, region, verifier data handling | | | |
| Owner | provider, budget, production approval | | | |
