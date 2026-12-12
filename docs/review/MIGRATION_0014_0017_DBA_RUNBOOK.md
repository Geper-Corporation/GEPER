# Hospital DBA runbook: migrations 0014 to 0024 (the file name keeps its first range)

**Status of this document.** Prepared, tested and signed by GEPER Engineering on **disposable scratch databases only**. Nothing here has been run
against, or inspected on, any hospital or production database. **This document is not an approval to deploy.** Each stage below still needs the
separately established approvals and the hospital's own authorisation; the hospital DBA executes it (founder decisions DATA-09 and DATA-11).

| Version | File | Founder decision | What it adds |
|---|---|---|---|
| 0014 | `clinical/migrations/0014_report_review_workflow.sql` | RPT-06, RPT-21 | tables `claim_resolutions`, `report_returns` |
| 0015 | `clinical/migrations/0015_retraction_notification_worklist.sql` | RPT-11 | table `retraction_notification_events` |
| 0016 | `clinical/migrations/0016_report_presented_artifacts.sql` | RPT-01 | table `report_presented_artifacts` |
| 0017 | `clinical/migrations/0017_least_privilege_grants.sql` | DATA-09, DATA-11 | narrower grants, three trigger functions and five triggers |
| 0018 | `clinical/migrations/0018_retraction_clinical_review.sql` | RPT-04 | table `retraction_review_events` (formal post-retraction clinical review: opened, assigned, completed) |
| 0019 | `clinical/migrations/0019_report_final_artifacts.sql` | RPT-01, D-07 | table `report_final_artifacts`: for the final signed results JSON and both PDFs, **the SHA-256, size and object-store reference (key and version id)**, not the bytes; the bytes live in immutable, versioned, object-locked storage. **Revised in place (see 7c); the earlier `bytea` form never left scratch databases** |
| 0020 | `clinical/migrations/0020_legal_hold_workflow.sql` | D-07 | role `Legal and Privacy`; append-only table `report_legal_hold_events` and its guard trigger (auditable legal holds on final artefacts) |
| 0021 | `clinical/migrations/0021_tenant_isolation_and_least_privilege.sql` | DATA-11 (follow-up) | `clinical_app` UPDATE narrowed to the written columns on `users`, `samples`, `exceptions`; `org_id` immutable on those three; row-level security (`clinical.org_id`, context-conditional) on `users`, `samples`, `exceptions`, `audit_log`; explicit policies keep `clinical_retention` working |
| 0022 | `clinical/migrations/0022_database_authenticated_tenant_isolation.sql` | DATA-11 (stronger architecture) | hashed session tokens (`sessions.token_hash`, `patient_sessions.token_hash`); `clinical_private.tenant_binding` (a schema no application role can open) and the definer functions `bind_tenant`, `bind_system_tenant`, `bound_tenant`, `mint_session`, `mint_patient_session`, `session_touch`, `session_end`; roles `clinical_web`, `clinical_worker`, `clinical_auth`; deny-by-default row-level security for those roles on every organisation-scoped table; legacy permissive policies keep `clinical_app` and `clinical_retention` unchanged |
| 0023 | `clinical/migrations/0023_application_cutover_legacy_role_retirement.sql` | DATA-11 (application cutover, Option A) | tenant-bound session-administration functions (`tenant_session_terminate`, `tenant_sessions_terminate_user`, `tenant_patient_sessions_terminate_login`, `tenant_sessions_terminate_all`, `tenant_totp_enrol`, `session_patient`), the retention binder (`bind_retention_tenant`, `retention_policy_schedule`), `worker_active_organisations`; **drops the legacy permissive policies** (`legacy_app`, `legacy_retention`, `org_isolation*`, `retention_*`) and binds `clinical_retention` per organisation; **retires `clinical_app` to INSERT-only on `organisations`, `users`, `role_assignments`, `audit_log`** (previous grants snapshotted in `clinical_private.legacy_app_grants`); `SELECT` on `schema_migrations` for the three new roles |
| 0024 | `clinical/migrations/0024_platform_operators_and_onboarding.sql` | hospital onboarding (design `docs/review/ONBOARDING_DESIGN.md`) | sixth role `clinical_platform`; tables `platform_operators`, `platform_operator_backup_codes`, `platform_sessions`, `staff_invitations`, `clinical_private.operator_binding`; 27 `organisations` columns; 38 new `SECURITY DEFINER` functions; narrowing of `clinical_web` / `clinical_worker` on `organisations`; unique index on `lower(email)` per organisation (**data preflight**); **its rollback DROPS the new tables (data loss)**. **Not independently assessed; no hospital DBA review.** Detail: section 7f and `docs/onboarding/MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md` |
| 0025 | `clinical/migrations/0025_platform_credential_verifier_and_onboarding_audit.sql` | ONB-41 (database-side credential verifier) and ONB-51 (data-minimised audit read) | 9 platform `SECURITY DEFINER` functions + 2 internal helpers; `clinical_platform` loses SELECT on `password_hash`, `totp_secret`, `activation_code_hash`, the backup-code table and all UPDATE on `platform_operators` / backup codes; one generated column `platform_operators.activation_code_set`; no row rewritten. Rollback `clinical/migrations_rollback/0025_platform_credential_verifier_and_onboarding_audit.rollback.sql` (run BEFORE the 0024 rollback). **Execute only after 0024 has been independently assessed; not assessed; no hospital DBA review.** Mandatory DBA logging pin: `docs/onboarding/ONB41_PARAMETER_LOGGING_VERIFICATION.md`. Detail: `docs/onboarding/MIGRATION_0025_ROLLBACK_AND_DBA_NOTES.md` |
| 0026 | `clinical/migrations/0026_genomic_result_documents.sql` | analysis-layer result storage (`docs/engines/CLINICAL_GENOMIC_RESULT_STORAGE.md`) | organisation table `genomic_result_documents` (immutable rows, the three tenant policies, SELECT for `clinical_web` / `clinical_worker`, column INSERT for `clinical_worker` only) and its trigger function `genomic_result_documents_immutable()` (not a definer). Additive: an older build ignores it. Rollback: `clinical/migrations_rollback/0026_genomic_result_documents.rollback.sql` (DESTRUCTIVE for the stored documents; export them first; run BEFORE the 0025 rollback) |
| 0027 | `clinical/migrations/0027_data_principal_requests.sql` | DPDP Data Principal requests (`docs/india_readiness/06_DPDP_GAP_CLOSURE.md`, gaps G-2, G-4, G-5) | two new append-only tables `data_principal_requests` and `data_principal_request_events` (tenant RLS, `auth_all`, no UPDATE/DELETE for any role); no existing row rewritten. Rollback `clinical/migrations_rollback/0027_data_principal_requests.rollback.sql` drops both tables and the requests in them: **export them first**; roll the application back first. **Execute only after DBA review; not assessed.** |
| 0028 | `clinical/migrations/0028_audit_log_anchoring.sql` | tamper-evident audit-log anchoring (QA-FINDING-003; full DBA procedure in `docs/review/AUDIT_ANCHOR_DBA_RUNBOOK.md`) | ledger tables `audit_anchor_batches`, `audit_anchor_receipts`, `audit_anchor_events`; six `clinical_audit_anchor`-only definer functions; roles `clinical_audit_anchor` / `clinical_audit_verifier`; append-only triggers on `audit_log`. Rollback `clinical/migrations_rollback/0028_audit_log_anchoring.rollback.sql` (drops the ledger, which is rebuildable only from the external store; roles stay) |
| 0029 | `clinical/migrations/0029_guardian_consent.sql` | India compliance engineering: guardian consent (`docs/india_readiness/29_ENGINEERING_IMPLEMENTATION.md`) | four append-only organisation tables (`guardian_consent_policy_versions`, `guardians`, `guardian_authorisations`, `guardian_authorisation_events`) and one nullable column `consents.authorised_by`; no existing row rewritten. Rollback `clinical/migrations_rollback/0029_guardian_consent.rollback.sql` drops them: **export first**; roll the application back first. **Execute only after DBA review; not assessed.** |
| 0030 | `clinical/migrations/0030_data_principal_request_periods.sql` | per-kind request response periods | table `data_principal_request_period_versions`; replaces the single 90-day CHECK on `data_principal_requests` with a window (grievance at most 90 days, other kinds at most 365). Rollback `clinical/migrations_rollback/0030_data_principal_request_periods.rollback.sql` FAILS if a non-grievance request was recorded over 90 days. **Execute only after DBA review; not assessed.** |
| 0031 | `clinical/migrations/0031_breach_reporting_workflow.sql` | breach-reporting ledger (records only; sends nothing) | six append-only tables (`breach_incidents`, `breach_evidence`, `breach_reports`, `breach_report_events`, `breach_affected_persons`, `breach_notice_deliveries`). Rollback `clinical/migrations_rollback/0031_breach_reporting_workflow.rollback.sql` is DESTRUCTIVE for the ledger: **export first**; run it BEFORE the 0030 and 0029 rollbacks. **Execute only after DBA review; not assessed.** |
| 0032 | `clinical/migrations/0032_shared_rate_limits.sql` | BE-008: login throttling shared across workers | one counter table `rate_limit_windows` (hashed keys and counts; no role may read or write it) and one function `rate_limit_hit(text, text, integer, integer)`, `EXECUTE` for `clinical_auth` and `clinical_platform` only. Additive; rollback `clinical/migrations_rollback/0032_shared_rate_limits.rollback.sql` drops both and the application falls back to per-worker counters (see `docs/india_readiness/35_LOGIN_THROTTLING.md`). Not an approval to deploy. |
| 0033 | `clinical/migrations/0033_breach_incident_fields.sql` | BE-011: structured incident fields | four optional columns on `breach_incidents` (`incident_category`, `affected_systems`, `detected_at`, `reporter_user_id`); the table stays INSERT-only. Additive; rollback `clinical/migrations_rollback/0033_breach_incident_fields.rollback.sql` drops the four columns (DESTRUCTIVE for them only: export first). The category list in the application is a placeholder pending counsel. Not an approval to deploy. |
| 0034 | `clinical/migrations/0034_audit_log_client_context.sql` | QA-OBS-004: client address and User-Agent on audit rows | one nullable bounded column `audit_log.user_agent`; `geper-audit-row/2` canonical text only for rows that carry one (older rows hash exactly as before). Rollback `clinical/migrations_rollback/0034_audit_log_client_context.rollback.sql` **refuses while any row holds a user agent**. **Execute only after DBA review; not assessed.** |
| 0035 | `clinical/migrations/0035_sample_qc_failure_is_final.sql` | QA-BUG-010: a failed QC result is final; two-person correction | two append-only tables (`sample_qc_correction_requests`, `sample_qc_correction_decisions`) and two triggers (a failed `samples` verdict cannot change except by an approved correction; the decider is never the requester or the original recorder). Rollback `clinical/migrations_rollback/0035_sample_qc_failure_is_final.rollback.sql` **refuses while any correction history exists**: export it first. **Execute only after DBA review; not assessed.** |
| 0036 | `clinical/migrations/0036_patient_duplicate_decisions.sql` | QA-BUG-002: possible-duplicate patient decisions | index `patients_org_dob_sex` and the append-only table `patient_duplicate_decisions`. Rollback `clinical/migrations_rollback/0036_patient_duplicate_decisions.rollback.sql` **refuses while any decision exists**: export it first. **Execute only after DBA review; not assessed.** |
| 0037 | `clinical/migrations/0037_organisation_timezone.sql` | India DOB timezone: organisation IANA timezone | nullable `organisations.timezone` (shape CHECK, column SELECT for the request and background roles) and the operator-only `platform_set_organisation_timezone`. Changes no behaviour until `CLINICAL_DOB_USE_ORG_TIMEZONE` is set. Rollback `clinical/migrations_rollback/0037_organisation_timezone.rollback.sql` **refuses while any organisation has a timezone set**. **Execute only after DBA review; not assessed.** |
| 0038 | `clinical/migrations/0038_idempotent_writes.sql` | BE-019: `Idempotency-Key` for retried writes | one table `idempotency_keys` (hashes of keys and requests, state, and the JSON response of a successful call), row-level security by organisation, `SELECT/INSERT/UPDATE/DELETE` for `clinical_web` and `clinical_worker` only. Additive; rollback `clinical/migrations_rollback/0038_idempotent_writes.rollback.sql` drops the table (a retry then runs again, as before). Not an approval to deploy. |
| 0039 | `clinical/migrations/0039_order_cancellation_requests.sql` | A patient can ask for one of their own test orders to be cancelled; staff decide | adds the nullable column `data_principal_requests.order_id` (with a foreign key to `orders` and a check that only an `order_cancellation` request names an order) and the kind `order_cancellation` to the two kind lists (`data_principal_requests`, `data_principal_request_period_versions`). Additive; no new table and no new grant. Rollback `clinical/migrations_rollback/0039_order_cancellation_requests.rollback.sql` removes the column and puts the earlier kind lists back as `NOT VALID`. Not an approval to deploy. |
| 0040 | `clinical/migrations/0040_patient_report_summaries.sql` | The sealed plain-language summary of a report for the patient (option B1) | adds one append-only table, `patient_report_summaries` (one row per report, bound to the report's approved content hash; SELECT and INSERT only for the web and worker roles, row-level security like the other tenant tables). Changes no behaviour by itself: the portal serves a summary only when the deployment switch `CLINICAL_PATIENT_SUMMARY_ENABLED` is on (default off). Rollback `clinical/migrations_rollback/0040_patient_report_summaries.rollback.sql` drops the table and refuses while any summary exists. Not an approval to deploy, and not an approval to switch the feature on. |
| 0041 | `clinical/migrations/0041_order_cancellation_reason.sql` | Why a test order was cancelled, in the words the hospital chose for the patient | adds the nullable column `orders.cancellation_reason` (at most 300 characters, and only on a cancelled order), with `UPDATE` for `clinical_web` and `clinical_worker` on that one column, and replaces the order transition guard so the reason is set by the cancellation itself and never changed afterwards. No row changes. Rollback `clinical/migrations_rollback/0041_order_cancellation_reason.rollback.sql` restores the guard and drops the column (export first: the recorded reasons are lost). Not an approval to deploy. |
| 0042 | `clinical/migrations/0042_patient_login_phone.sql` | A patient's own mobile number for the text-message sign-in code | adds the nullable columns `patient_logins.phone` and `patient_logins.phone_verified_at`, readable and writable by the authenticator role only (the request and worker roles never see them). Nobody has a number until they add and confirm one. Rollback `clinical/migrations_rollback/0042_patient_login_phone.rollback.sql` drops both columns. Not an approval to deploy. |
| 0043 | `clinical/migrations/0043_report_list_index.sql` | The staff report list (`GET /review/reports`), newest first | adds one ordinary B-tree index, `reports_org_created` on `reports (org_id, created_at DESC, id DESC)`. No row changes and no grant changes. `CREATE INDEX` holds a lock that blocks writes to `reports` while it builds: on a large table the DBA may prefer to build the same index first with `CREATE INDEX CONCURRENTLY` (the migration file says how to reconcile that). Rollback `clinical/migrations_rollback/0043_report_list_index.rollback.sql` drops the index; the list still works, more slowly. Not an approval to deploy. |
| 0044 | `clinical/migrations/0044_hospital_directory.sql` | public hospital directory | role `clinical_directory`; table `directory_listings` with row-level security and NO table privilege for any role; operator and public-read `SECURITY DEFINER` functions; no earlier table or row changes. Rollback `clinical/migrations_rollback/0044_hospital_directory.rollback.sql` DROPS the table (export first). Not an approval to deploy; not run on any hospital database. |
| 0045 | `clinical/migrations/0045_record_provenance.sql` | Where a record came from (verified, synthetic, revoked) | adds the table `record_provenance` with row-level security; the request and background roles may only read it, an operator writes it on the administrative DSN (`python -m clinical.data_provenance`). The hospital directory reads it to mark synthetic organisations. No row changes. Rollback `clinical/migrations_rollback/0045_record_provenance.rollback.sql` DROPS the table (export first). Not an approval to deploy; not run on any hospital database. |
| 0046 | `clinical/migrations/0046_analysis_requests.sql` | A lab asks for a QC-passed sample's VCF to be analysed by the Bij AI service (staff UI route 4) | adds one new, empty table `analysis_requests` with row-level security (the usual three tenant policies), its partial unique index `analysis_requests_one_active` and two ordinary indexes. The request and worker roles hold the same privileges: read, insert, and update of the status columns only; a request's own fields can never be changed and no role may delete (only the system principal changes a status, in the application). No existing row or grant changes. Real patient data go only to GEPER's own Bij AI service (decision D7, `docs/FOUNDER_ENGINEERING_DECISIONS.md`, recorded 2026-12-12); the sender refuses any other host when `GEPER_ANALYSIS_SENDER_DATA_CLASS=patient`. Rollback `clinical/migrations_rollback/0046_analysis_requests.rollback.sql` refuses while any request exists, then drops the table. Not an approval to deploy. |
| 0047 | `clinical/migrations/0047_patient_detail_changes.sql` | Staff correct a patient's name, date of birth or sex (`PATCH /clinic/patients/{patient_id}`) | adds the insert-only table `patient_detail_changes` (details before and after, reason, who, when) with row-level security; the request and background roles may read and insert, never update or delete; the retention role may read. No earlier row, column or grant changes. Rollback `clinical/migrations_rollback/0047_patient_detail_changes.rollback.sql` REFUSES while any correction is recorded (export first). Not an approval to deploy; not run on any hospital database. |

The matching rollback scripts are in `clinical/migrations_rollback/`. **They are never applied by the migration runner** (they live outside `migrations/` on
purpose) and are for the DBA to run by hand, in reverse order, in a maintenance window.

## 1. Prerequisites

1. The database is at schema version **13** (`python -m clinical.migrate --status` says so) and `--verify` is clean. 0014-0024 apply in order; none can be skipped. **Before stage 0024:** the case-only duplicate e-mail preflight must be zero (`python -m clinical.migrate --preflight`, section 7f item 1).
2. A **verified backup** taken immediately before the window, and a restore rehearsed on a scratch copy. Forward-only is the runner's rule; **the backup is the
   recovery path** for anything this document does not cover.
3. The administrative DSN in `CLINICAL_BOOTSTRAP_DSN` (the same account `clinical/bootstrap.py` uses). Never `CLINICAL_DSN`.
4. The application release that contains the matching code (`DataAccess` methods for 0014-0016; the two-person, DATA-02 and DATA-04 changes) is **not yet running**, or
   the window is long enough to deploy it straight after. Migrations 0014-0016, 0018, 0019 and 0020 are additive and an older build ignores their tables. **0017 is not**: see section 5.
5. Maintenance window: 0014-0016, 0018, 0019 and 0020 take brief `ACCESS EXCLUSIVE` locks only on tables they create (0020 also replaces one CHECK constraint on `role_assignments`, a short lock on that table). 0017 takes short locks on `orders`, `consents`, `exception_events`,
   `vcfs`, `interpretations` and `reports` (privilege changes and trigger creation). The runner's bounded DDL lock wait (`--ddl-lock-timeout`) refuses and rolls back
   cleanly instead of stalling the application.

## 2. Execute (per stage, after that stage's approval)

**STAGE BY STAGE (VF-08, the way this upgrade is to be run).** The runner has per-stage control: `--migrate --up-to N` applies the pending migrations up to and including version N, in order, and stops;
`--migrate --only N` applies exactly N and refuses while a lower version is unrecorded. One stage = one migration, a backup before each, a pause for that stage's approval and checks after it. The full
staged package (digests per stage, the loop, rollback, backup/restore requirement, the scratch evidence) is `docs/review/B4_STAGED_MIGRATION_PACKAGE.md`; the commands are:

```bash
export CLINICAL_BOOTSTRAP_DSN='postgresql://<admin>@<host>:5432/<database>'
N=14                                                         # the stage being taken (14 ... 24), never skipped, never out of order
pg_dump -Fc "$CLINICAL_BOOTSTRAP_DSN" > backup_before_$N.dump       # a verified backup immediately before the stage
python -m clinical.migrate --preflight                       # read-only readiness report; exit 5 means a blocker, nothing was changed
python -m clinical.migrate --migrate --up-to $N              # applies up to N, each migration in ONE transaction, in order; exit 0 and "stage: reached version N" = the stage holds
psql "$CLINICAL_BOOTSTRAP_DSN" -Atc "select checksum from schema_migrations where version=$N"    # must equal the stage's checksum in the package table
python -m clinical.migrate --migrate --up-to $N              # a no-op ("applied: (nothing pending)"): proves idempotence
# ... section 3 checks for the stage, sign-off, then the next N ...
python -m clinical.migrate --verify                          # only after the LAST stage: exits non-zero unless the database matches the whole migration set
python -m clinical.migrate --status
```
A plain `python -m clinical.migrate --migrate` (every pending migration) still exists and is equivalent to running all stages without pauses. A staged run that fails part-way says so: the earlier
migrations of the same run stay applied and are named in the message (`PARTIAL RUN: ...`); the failing migration changed nothing.

Each migration is one transaction: it either applies completely and is recorded in `schema_migrations` with its checksum, or changes nothing. A refused or
interrupted run is safe to repeat. The migration's own `MIGRATION-ASSERT` post-conditions are NOT evaluated inside the apply transaction: they are the verdict printed after `--migrate`, reported by `--verify` (non-zero exit on drift) and by the application's `/readyz`. Always run `--verify` after `--migrate`.

## 3. Verify after each stage (read-only)

```sql
SELECT version, name FROM schema_migrations ORDER BY version;             -- ends with 14..17 as applied
SELECT to_regclass('claim_resolutions'), to_regclass('report_returns'),    -- 0014
       to_regclass('retraction_notification_events'),                       -- 0015
       to_regclass('report_presented_artifacts');                           -- 0016
SELECT has_table_privilege('clinical_retention','reports','UPDATE'),        -- 0017: f
       has_column_privilege('clinical_retention','reports','tombstoned_at','UPDATE'),   -- t
       has_table_privilege('clinical_app','exception_events','UPDATE'),     -- f
       has_column_privilege('clinical_app','consents','withdrawn_at','UPDATE');         -- t
```

**Stage 0024** (read-only; the full list is section 7f item 4): `SELECT max(version) FROM schema_migrations;` is 24; `SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace AND prosecdef;` is 69; `SELECT has_table_privilege('clinical_platform','patients','SELECT');` is `f`; `SELECT has_table_privilege('clinical_web','organisations','INSERT');` is `f`.

Then the application's own `/readyz` must answer ready.

## 4. Rollback (hospital DBA, with GEPER Engineering on call)

Use only when a stage must be undone and **no later migration is applied** (undo in reverse: **0024**, 0023, 0022, 0021, 0020, 0019, 0018, 0017, 0016, 0015, 0014). If anything later was applied, or data
you must keep was written, **restore the backup instead**.

1. **Export what the rollback would destroy** (**0024 drops five tables and discards every operator account, operator session, backup code and invitation: export what you need first, see 7f item 5**; 0014-0016 and 0018-0020 each drop tables; 0017 drops no data; 0019 holds the keys, version ids and hashes needed to find and verify the stored final artefacts, and 0020 the legal-hold audit history, so take `pg_dump -t report_final_artifacts -t report_legal_hold_events` first; the OBJECTS in the object store are never deleted by a rollback):
   `\copy (SELECT * FROM claim_resolutions) TO 'claim_resolutions.csv' CSV HEADER` (and likewise `report_returns`, `retraction_notification_events`, `report_presented_artifacts`).
2. Stop or drain the application containers that use the new code.
3. Per stage, in ONE transaction, then remove its history row:

```bash
# 0038, 0037, 0036, 0035 and 0034 first (each refuses while it holds data: export and clear it deliberately), then 0033, 0032, 0031, 0030 and 0029, if applied, in that order (0031 and 0029 are DESTRUCTIVE: export the breach ledger and the guardian records first; 0033 drops four optional columns, export them first; 0032 only drops counters):
for v in 38:idempotent_writes 37:organisation_timezone 36:patient_duplicate_decisions 35:sample_qc_failure_is_final 34:audit_log_client_context 33:breach_incident_fields 32:shared_rate_limits 31:breach_reporting_workflow 30:data_principal_request_periods 29:guardian_consent; do
  psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f "clinical/migrations_rollback/00${v%%:*}_${v#*:}.rollback.sql"
  psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = ${v%%:*}"
done
# then 0028, if applied (drops the local anchor ledger; the external store is the record of truth, keep it):
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0028_audit_log_anchoring.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 28"
# then 0027, if applied (see the table above), then 0026:
# 0026, if applied (DESTRUCTIVE for genomic_result_documents; export it first):
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0026_genomic_result_documents.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 26"
# then 0025 if applied (see the table above)
# 0024 next (DESTRUCTIVE for platform_operators, platform_operator_backup_codes, platform_sessions, staff_invitations, clinical_private.operator_binding; take the backup and the exports first;
# what survives and what is lost: docs/onboarding/MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md section 6):
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0024_platform_operators_and_onboarding.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 24"
# only then 0023 (never run 0023's rollback while 0024 is still applied):
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0023_application_cutover_legacy_role_retirement.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 23"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0022_database_authenticated_tenant_isolation.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 22"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0021_tenant_isolation_and_least_privilege.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 21"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0020_legal_hold_workflow.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 20"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0019_report_final_artifacts.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 19"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0018_retraction_clinical_review.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 18"
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -1 -f clinical/migrations_rollback/0017_least_privilege_grants.rollback.sql
psql "$CLINICAL_BOOTSTRAP_DSN" -v ON_ERROR_STOP=1 -c "DELETE FROM schema_migrations WHERE version = 17"
# ... the same for 0016, 0015, 0014: the rollback file, then DELETE ... WHERE version = N:
#     clinical/migrations_rollback/0016_report_presented_artifacts.rollback.sql
#     clinical/migrations_rollback/0015_retraction_notification_worklist.rollback.sql
#     clinical/migrations_rollback/0014_report_review_workflow.rollback.sql
```

(`schema_migrations` is write-protected for `clinical_app`; the administrative account can delete the row. The runner is forward-only and has no rollback command by design.)

4. `python -m clinical.migrate --verify` and `--status` must report the previous version. Redeploy the **previous application build** (the new code needs the new tables).

The rollback of each stage was executed on a scratch database and the resulting schema, including privileges, compared with a freshly built database at the previous
version: identical (section 7).

## 5. Risks and what to watch (by stage)

* **0014-0016, 0018, 0019, 0020:** none for running systems (additive tables; 0020 also replaces one CHECK constraint on `role_assignments`). An application build older than this release simply never writes to them. **0019 stores NO bytes in PostgreSQL**: a row per report holds hashes, sizes and object references (a few hundred bytes), so database growth is negligible; the stored PDFs and JSON (about 0.3 to 1 MB per signed report, measured on a sample) live in the object store, which needs its own capacity, backup and access control. **Release and finalising are fail-closed until the object store is configured** (section 7b).
* **0017 is the only stage that can break a running application.**
  * `clinical_retention` loses table-wide UPDATE on `vcfs`, `interpretations`, `reports` (keeps the two tombstone columns). A custom retention job that updates anything else fails with a privilege error.
  * `clinical_app` loses table-wide UPDATE on `consents` and `orders` (keeps exactly the columns the application writes) and all UPDATE on `exception_events`. Any hand-written script or older build that updates other columns fails loudly.
  * New triggers refuse: changing `retention_days`; removing or rewriting a tombstone; changing a consent's identity columns; undoing or rewriting a withdrawal; moving a supersession pointer; changing an order's identity columns; moving a terminal order's state; moving an order backwards. They apply to every role, including the owner.
  * `samples`, `exceptions` and `users` are deliberately NOT narrowed by this file.
* **Before 0017:** run `SELECT count(*) FROM orders WHERE state IN ('reported','closed','cancelled')` etc. only if you want a feel for volume; the migration changes no row and needs no data preflight.

## 6. Recovery table

| Symptom | Cause | Action |
|---|---|---|
| `--migrate` exits with a lock-timeout refusal | another session holds a conflicting lock | nothing was changed; wait, or find the blocker with `--preflight`; repeat |
| `--migrate` fails mid-way | any error inside a migration | that migration rolled back completely; read the message, fix the cause, repeat |
| `--verify` reports `schema_migration_checksum_mismatch` | a migration file was edited after it was applied | restore the file from the signed package; never edit an applied migration |
| application error `permission denied for table ...` after 0017 | something updates a column outside the new grants | identify the statement; do not widen the grant: fix the caller; if urgent, roll back 0017 (section 4) |
| `retention_days is set once` / `a tombstone can be neither removed nor rewritten` | a script tried to rewrite retention state | the trigger is doing its job; stop the script |
| report approval refused with `OpenDisagreementError` etc. | the new workflow, working as designed | see `GEPER_BACKEND_STABILIZATION_REPORT.md` |

## 7. Evidence (scratch databases only)

(Sections 7 to 7e record the 0014 to 0023 work; **0024's evidence, with PostgreSQL 15.20, 16.15 and 17.12, is in section 7f and in `docs/onboarding/MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md` section 7.**) All of it on disposable scratch databases of a **PostgreSQL 16.15** server (the only version available to GEPER Engineering for this work). **PostgreSQL 15 and 17 were NOT run for this package**; the earlier 0012/0013 compatibility matrix (15/16/17) is a separate package. Run the migration tests on your supported version in a scratch database before the window:

```bash
CLINICAL_TEST_DSN='postgresql://<admin>@<scratch-host>:5432/<scratch-db>' CLINICAL_TEST_DB_DISPOSABLE=1 \
  python -m pytest clinical/tests/test_stab_migrations_0014_0017.py -q
```

`clinical/tests/test_stab_migrations_0014_0017.py` (the same tests, extended to every migration of the package up to 0019; 28 at 0017, each in its own throwaway database, built THROUGH the migrations):

| Claim | Test |
|---|---|
| fresh install reaches 17 with every table, function and trigger, verdict OK | `test_a_fresh_database_reaches_17_...` |
| upgrade from 13 WITH DATA applies exactly 14-17 and changes no existing row | `test_upgrade_from_13_with_data_...` |
| repeating applies nothing (API and CLI `--migrate`, `--verify`) | `test_repeating_the_runner_...` |
| an edited applied migration is refused by name (each of 14-17); schema.sql stamps equal the files | `test_an_edited_applied_migration_...`, `test_the_checksums_stamped_...` |
| a failing migration (0016 + `SELECT 1/0`) leaves nothing of itself, 14 and 15 stay, repair then finishes | `test_a_failing_migration_...` |
| a false post-condition is reported as drift, not ready | `test_a_false_post_condition_...` |
| two runners at once apply each version once | `test_two_runners_at_once_...` |
| rollback 17 to 14 returns the catalogue (tables, columns, constraints, indexes, triggers, functions, table and column privileges) to a database built at 13, keeps every other row, and the same database upgrades again; rollback scripts are re-runnable | `test_rolling_back_17_to_14_...`, `test_a_rollback_script_can_be_run_again_...` |
| the four new tables are insert-only for the application and tombstone-only for retention; constraints by name | the `test_a_report_return_...` group |
| 0017 as the roles: retention can tombstone only; `retention_days` write-once for every role; a tombstone cannot be removed or rewritten; `exception_events` append-only; consent withdrawal/supersession/identity rules; order forward-only, terminal orders frozen | the `clinical_retention_...` ... `test_order_state_...` group |

**Negative control:** with the 0017 file weakened (order backwards check, `retention_days` check and the `exception_events` revoke removed), 4 of these tests fail; the file was restored byte for byte.

**What this does not prove:** behaviour on a hospital database's own data volumes and roles, on PostgreSQL 15 or 17, behind a pooler, or with the hospital's own operational scripts (those that update `consents`, `orders` or `exception_events` outside the application will start failing by design: see section 5).

## 7b. Deployment note for 0019 and 0020 (RPT-01, D-07): the renderer, the object store and the legal-hold role

* **The final PDFs are generated by the service** (`geper/report/final_render_cli.py`, in a separate process) and **stored in an immutable, versioned, object-locked store**; this database holds only their SHA-256, size and object reference. The slim clinical image carries the renderer (see `docs/CLINICAL_DEPLOYMENT.md`).
* **The service is fail-closed without the store.** Until the object store is configured, finalising a report and releasing a report are REFUSED (nothing is half-done). Configure it with environment settings, none of which has a default for a value the founder has not decided: `CLINICAL_ARTIFACT_STORE=s3`, `CLINICAL_ARTIFACT_S3_BUCKET`, `CLINICAL_ARTIFACT_LOCK_MODE` (`GOVERNANCE` or `COMPLIANCE`; **undecided, Legal/Privacy input pending**), `CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS` (**undecided, the founder will set it**), optional `CLINICAL_ARTIFACT_S3_PREFIX` and `CLINICAL_ARTIFACT_S3_REGION`.
* **The bucket must have versioning and Object Lock enabled before the first sign-off.** Credentials for the service must allow put, get-by-version, head, list-versions, put-object-retention and put-object-legal-hold, and must **not** allow delete-version or bypass-governance-retention. A separate principal places and clears legal holds only through the application's Legal/Privacy workflow.
* **Only Amazon S3 is implemented**, and **only against botocore's service model in tests**: the S3 provider has **not** been exercised against a real bucket (`scripts/run_artifact_store_contract.py` runs the contract against one and has not been run). **No other S3-compatible or on-premises provider is claimed** until that contract has passed against it.
* **Release is fail-closed:** a report cannot be released to any consumer (portal, LIMS, external recipient) unless its final artefact row exists, belongs to the approved content, and all three stored objects read back at their recorded version with the recorded hash and size. An approved report with no final artefact (including every report approved before this release) cannot be released until its Approver finalises it (`geper-signoff finalise`).
* **Retention:** objects are first written with the staging retention, then at the report's FIRST release their retain-until is EXTENDED to `first release + the report's retention_days` (ruling D3: the clock starts at release). Locks are only ever extended. **The application cannot delete or overwrite a stored artefact**, and a report under a legal hold is never tombstoned by retention.
* **Legal holds** need a person holding the new `Legal and Privacy` role (granted by an Administrator through the existing role assignment); release needs a request and a review by a *different* Legal/Privacy person; every step is audited. Who is designated is the hospital's decision. No Legal or Privacy approval of the workflow is claimed.
* **Image size** grows by about 61 MB uncompressed over the previous slim image with the renderer and the S3 client (estimate from installed virtualenvs, not a measured image).
* **Not verified here:** `docker build` of the image; any real S3 bucket; an end-to-end sign-off against a built image; MinIO and every other provider.

## 7c. Migration 0019: history inspection (it was revised in place)

The founder's instruction: if 0019 had never been released or applied outside disposable scratch databases, revise it before release; if it had been applied in any shared environment, do not rewrite history, prepare a forward migration. Evidence examined (2026-11-28):

* `git ls-tree HEAD clinical/migrations/` ends at `0011`; migrations 0012 to 0024 are all untracked files in the working tree.
* `git log --all -- clinical/migrations/0019_report_final_artifacts.sql` returns nothing: the file is in no commit, tag or branch (`git tag` lists only `validation-baseline-2026-08-21`).
* Every execution of 0019 recorded in this repository's work was on disposable scratch PostgreSQL databases (the test suite builds and drops them).
* **What this evidence cannot show:** whether a copy of the earlier `bytea` file was handed to a hospital DBA or applied anywhere outside this repository. The founder holds that knowledge. **If any copy was applied to a shared environment, do NOT apply this revised file there: it would be refused as a checksum change, and a forward migration (which converts the `bytea` table to references after the object store is populated) would be required instead.** None is prepared, because the evidence says it is not needed.

## 8. What this package does not cover

* Hospital approval, the hospital change-control record and the DBA's own sign-off.
* Any hospital-specific role names or pooler configuration (the runner supports PgBouncer in transaction mode; see the 0012/0013 package).
* The application release process.


## 7c. Deployment note for 0021 (DATA-11 follow-up): least privilege and the organisation context

* **What it changes for the application.** The application role loses table-wide UPDATE on `users`, `samples` and `exceptions` and keeps UPDATE on exactly the columns the code writes (listed in the migration header). A future code change that writes another column on those tables needs a migration that grants it, or it fails with `permission denied for table ...` at that statement. Deploy the matching application build together with 0021 (the build sets `clinical.org_id`, section below).
* **Row-level security is ENABLED, not forced.** The table owner and the migration/bootstrap role are unaffected. The application role is bound to the organisation of the authenticated session when `clinical.org_id` is set; the application sets it per transaction from the session. With it unset (login, system actors) the policies are permissive. This is isolation against mislabelling and cross-tenant code paths, **not** against a fully compromised application role (which can set the setting itself); that would need a database role per tenant.
* **Retention role.** `clinical_retention` keeps SELECT on `users` and INSERT on `audit_log` through explicit policies; if it ever loses them, check `pg_policies` first.
* **audit_log.** Bound to the organisation of the authenticated transaction when one is set; NULL `org_id` stays allowed (unknown-organisation login attempts), and no existence check is made on a named organisation.
* **Verify after applying:** `SELECT relname, relrowsecurity FROM pg_class WHERE relname IN ('users','samples','exceptions','audit_log');` (all true), `\dp users`, and run the application's login and an audited action once.
* Not run on PostgreSQL 15 or 17 here, not executed on any hospital database; this is not an approval to deploy.


## 7d. Deployment note for 0022 (DATA-11 stronger architecture): roles, tokens, cutover

**This migration changes nothing for the running application.** No application code uses the new roles yet; the legacy `clinical_app` and `clinical_retention` roles keep their behaviour (permissive "legacy" policies, to be dropped at cutover). It prepares, and tests on scratch databases, the database side of tenant isolation that does not trust the application's word about which tenant it serves. The application cutover is separate work and is **not** part of this migration.

1. **Create the roles first if the executing role cannot** (`CREATE ROLE clinical_web NOLOGIN; CREATE ROLE clinical_worker NOLOGIN; CREATE ROLE clinical_auth NOLOGIN;`). Then, as the DBA and not in this repository: `ALTER ROLE clinical_web LOGIN PASSWORD '...'` etc., each with its own secret, never shared between components.
2. **Three components, three credentials.** `clinical_auth`: the authenticator (credential checks, TOTP, session minting; keep it small, separate and monitored: it can mint a session for any user). `clinical_web`: request handling; it binds a presented bearer token with `bind_tenant(token)` at the start of every transaction and cannot read or write `sessions`, read password hashes or TOTP secrets, or mint. `clinical_worker`: background work; it may call `bind_system_tenant(org)` and nothing else may.
3. **Tokens.** The authenticator generates 32 random bytes per session, stores only `sha256(token)` through `mint_session`, and gives the browser the token. The database never stores a token. Session identifiers already in use (`sessions.session_id` as the cookie) keep working for the legacy roles until cutover; they cannot bind (`token_hash` is NULL).
4. **Deny by default.** For the three new roles every organisation-scoped table returns no rows and refuses writes unless the transaction is bound; the binding is a row only the definer functions write, in the private schema `clinical_private`. The application cannot choose its organisation: the setting `clinical.org_id` is not read by any policy for these roles.
5. **After applying, verify:** `SELECT relname, relrowsecurity FROM pg_class WHERE relkind='r' AND relnamespace='public'::regnamespace;` (every table with an `org_id` column is `t`), `SELECT count(*) FROM pg_policies WHERE policyname = 'tenant_bound';` (equals the number of organisation-scoped tables), `\df+ bind_tenant` (SECURITY DEFINER, owner = the migration role), and `\dp sessions` (no grant to the new web and worker roles).
6. **Schedule `SELECT purge_tenant_binding();`** (owner only) daily; it removes binding rows older than a day.
7. **Before this is relied on:** the independent security assessment in `docs/review/DATA11_SECURITY_ASSESSMENT_CHECKLIST.md` (none has occurred), the application cutover, and the full suite re-run as the new roles. Not run on PostgreSQL 15 or 17 here, not executed on any hospital database; this is not an approval to deploy.

## 7e. Deployment note for 0023 (DATA-11 application cutover, Option A)

**This migration is the cutover.** After it the legacy login roles can no longer serve requests, by design: apply it **together with** the application release that connects as `clinical_web`, `clinical_worker` and `clinical_auth` (`docs/review/DATA11_APPLICATION_CUTOVER.md`). It needs hospital approval and the independent security assessment first; GEPER does not claim either.

1. **Order.** Back up. Give the three new roles LOGIN and a password each (`python -m clinical.bootstrap` with `CLINICAL_WEB_PASSWORD`, `CLINICAL_WORKER_PASSWORD`, `CLINICAL_AUTH_PASSWORD`: all three or none, or `ALTER ROLE ... LOGIN PASSWORD` yourself). Apply 0022 then 0023 (`python -m clinical.migrate --migrate`). Start the new application release with `CLINICAL_WEB_DSN`, `CLINICAL_AUTH_DSN` (API) and `CLINICAL_WORKER_DSN` (workers). The old `CLINICAL_DSN` is not read by those processes.
2. **Every existing session ends.** Sessions minted before the cutover carry no token hash and cannot bind; users log in again. Nothing is lost.
3. **`clinical_app` becomes the provisioning role.** It keeps `INSERT` on `organisations`, `users`, `role_assignments`, `audit_log` (the `python -m clinical.provision` job) and `SELECT` on `schema_migrations`, and nothing else; its `users` and `role_assignments` inserts are admitted only for an organisation that has no users, respectively no role assignments, yet (policy `provision_insert` calling `provisioning_may_insert`), so it can create a new organisation with its first Administrator but cannot enter an existing one (it can still write audit rows for any organisation). If an operator script still connects as `clinical_app` to read data it will get `permission denied`: give it a purpose-specific read-only role instead.
4. **`clinical_retention` is bound per organisation.** It binds one organisation per transaction through `bind_retention_tenant(org)`; unbound it sees no rows. The `RetentionPrincipal` library does this itself; a hand-written purge script must call it.
5. **The migration runner's history check.** 0023 declares that it supersedes five post-conditions that 0017 and 0021 asserted about `clinical_app` (`clinical/migrate.py`, `SUPERSEDED_POST_CONDITIONS`); `--verify` stays clean after 0023 and reports drift if 0023 is *not* recorded but those privileges are gone.
6. **After applying, verify (read-only):**
   * `SELECT has_table_privilege('clinical_app', 'samples', 'SELECT');` is `f`; `SELECT count(*) FROM pg_policies WHERE policyname IN ('legacy_app','legacy_retention','org_isolation','org_isolation_read','org_isolation_insert','retention_read','retention_insert');` is `0`;
   * `SELECT count(*) FROM pg_policies WHERE policyname = 'tenant_bound_retention';` equals the number of organisation-scoped tables (40 on this schema);
   * `SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosecdef ORDER BY 1;` lists exactly the 31 definer functions named in `clinical/tests/test_callset_migration.py` (the 30th and 31st, `auth_role_assignments` and `auth_recovery_request_details`, are the VF-14 least-privilege functions of the authenticator: one user's roles in one organisation, and one recorded MFA-recovery attestation; the 29th, `provisioning_may_insert`, is the verification fix that stops the INSERT-only provisioning role from adding a user or an Administrator assignment to an organisation that already has any; before that fix it could, see `docs/review/DATA11_INDEPENDENT_ASSESSMENT_PACKAGE.md` finding R-7);
   * **Authenticator privileges (VF-14), read-only check.** `clinical_auth` holds NO privilege on `patients` and `role_assignments`, no SELECT on `audit_log`, and only column privileges on `users` (SELECT 16 credential / lockout / enrolment columns, UPDATE 14), `patient_logins` (9 / 7), `totp_backup_codes` and `organisations` (`org_id`, `name`, `disabled`). Check: `SELECT table_name, privilege_type, count(*) FROM information_schema.column_privileges WHERE grantee = 'clinical_auth' GROUP BY 1, 2 ORDER BY 1, 2;` and `SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND has_any_column_privilege('clinical_auth', oid, 'SELECT') ORDER BY 1;` (expected: `organisations`, `patient_logins`, `schema_migrations`, `totp_backup_codes`, `users`). The exact matrix is asserted by `clinical/tests/test_verify_data11_tenant_matrix.py::TestTheAuthenticatorReachIsExactlyWhatTheMigrationGave`. What remains (it reads every organisation's credential columns, because it verifies every organisation's passwords) is an accepted risk (`DATA11_INDEPENDENT_ASSESSMENT_PACKAGE.md` section 4).
   * `/readyz` is 200 as `clinical_web` and answers 503 naming the variable if a role DSN is missing; log in once through the API and confirm the session row holds a 32-byte `token_hash` and that `sessions.session_id` is *not* what the browser holds.
7. **Rollback** (`migrations_rollback/0023_...rollback.sql`, one transaction, then `DELETE FROM schema_migrations WHERE version = 23`) restores `clinical_app` and `clinical_retention` exactly (from the snapshot `clinical_private.legacy_app_grants`, which the migration took before revoking anything) and **re-opens their tenant bypass**: use it only to put the pre-cutover application back. Run it before 0022's rollback, which drops the schema the snapshot lives in.
8. Not run on PostgreSQL 15 or 17 here, not executed on any hospital database; this is not an approval to deploy.
9. **Maintenance owned by the DBA (final closure).** Schedule `python -m clinical.maintenance purge-bindings` daily (administrative DSN) and alert on `python -m clinical.maintenance status` exiting 1. The binder cleans its own backend's rows in-band, so this only removes rows of backends that died mid-transaction. Session minting now needs a fresh single-use verification mark (`users.auth_verified_at`); workers bind through `worker_job_bind`; the application sends only the SHA-256 of the session token to the database (`docs/review/DATA11_APPLICATION_CUTOVER.md` section 8).

## 7f. Deployment note for 0024 (hospital onboarding: operator plane, organisation profile, staff invitations)

**Files:** `clinical/migrations/0024_platform_operators_and_onboarding.sql` and `clinical/migrations_rollback/0024_platform_operators_and_onboarding.rollback.sql`. Design: `docs/review/ONBOARDING_DESIGN.md` (sections 2a, 2b, 7 and 8). **Additive**: it edits none of 0001-0023 and changes no clinical row. **Nothing here is an approval to deploy**, no hospital DBA has reviewed it, and it was run only on scratch databases.

1. **Preflight (read-only, before the window).** `python -m clinical.migrate --preflight` reports version 24's data check: organisations holding two accounts whose e-mail differs only in letter case. **0024 refuses to run (SQLSTATE 23505, nothing changed) if any exist**, because it creates the unique index `users_org_lower_email_unique` that organisation-aware login relies on. `python -m clinical.migration_preflight --details 24` prints the organisation identifiers and counts only (never an address). The data owner decides which account stands; GEPER never repairs a row.
2. **Back up first.** Then apply `python -m clinical.migrate --migrate` as the DBA role (the table owner; the function owner becomes that role). The migration creates the cluster-level role `clinical_platform` `NOLOGIN` if it does not exist (create it first if the executing role cannot: `CREATE ROLE clinical_platform NOLOGIN;`). **Give it LOGIN and a password only if the operator plane is deployed** (`CLINICAL_PLATFORM_PASSWORD` for `python -m clinical.bootstrap`, which sets a SCRAM verifier; a hospital-on-premises deployment may leave it NOLOGIN, and then nothing of the operator plane can run).
3. **What changes for the running application:** `clinical_web` and `clinical_worker` LOSE their table-wide INSERT/UPDATE on `organisations` (they keep SELECT on the non-operator columns; `clinical_web` keeps `UPDATE (disabled)`, the one write `disable_organisation` makes). `clinical_app` (provisioning) is unchanged. `organisations` gains columns with defaults (`status='active'` for every existing organisation, `suspended` for a disabled one; `org_code` generated per row). Two lookup indexes on `users`. Four triggers (status/disabled in step, no new session for an organisation that is not active, no Approver self-grant by an application role). 69 `SECURITY DEFINER` functions exist after 0024 (31 after 0023, 38 added: 30 role-facing, 8 internal; the 38th, `platform_operator_is_bound()`, is the predicate of the platform role's read policies), each with a pinned `search_path` and EXECUTE granted per role (the exact matrix is `clinical/tests/test_onb_db_privileges.py`).
4. **Verify after applying (read-only).** `SELECT has_table_privilege('clinical_platform','patients','SELECT');` is `f` and so is every table outside `organisations`, `audit_log` (operator rows), `staff_invitations` (initial-administrator rows, no token hash), `platform_*` and `schema_migrations`; `SELECT has_table_privilege('clinical_web','organisations','INSERT');` is `f`; `SELECT count(*) FROM pg_policies WHERE policyname='tenant_bound' AND 'clinical_web' = ANY(roles);` equals the number of organisation-scoped tables (41 on this schema); `SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace AND prosecdef;` is 69; `SELECT version FROM schema_migrations ORDER BY 1 DESC LIMIT 1;` is 24. The platform role's READS of `organisations`, `audit_log` and `staff_invitations` are tied to the operator binding: connected as `clinical_platform` without a bound operator, `SELECT count(*) FROM organisations;` is 0 (the operator tables and `schema_migrations` stay readable without a binding, by design: operator login reads the operator row before a session exists).
5. **Rollback is DESTRUCTIVE for the new tables.** `clinical/migrations_rollback/0024_platform_operators_and_onboarding.rollback.sql` (one transaction, then `DELETE FROM schema_migrations WHERE version = 24`; roll it back BEFORE 0023) DROPS `platform_operators`, `platform_operator_backup_codes`, `platform_sessions`, `staff_invitations` and `clinical_private.operator_binding`: **every operator, operator session, backup code and invitation is discarded** (audit rows stay: the log is append-only). Organisations registered through the platform keep their rows, minus the added columns; a `pending` organisation keeps `disabled = true`. `clinical_web`/`clinical_worker` regain the table-wide SELECT, INSERT, UPDATE on `organisations`. The role `clinical_platform` stays with every privilege revoked (`DROP ROLE` it if it is unwanted). Tested as a catalogue comparison on scratch databases (`test_onb_db_migration.py`, `test_verify_data11_migrations_and_rollback.py`).
6. **Schedule `SELECT purge_operator_binding();`** (owner only; only if the operator plane is deployed) next to `purge_tenant_binding()`: it removes operator-binding rows of dead backends and rows older than a day.
7. Not run on any hospital database; PostgreSQL 15.20, 16.15 and 17.12 scratch clusters only; no independent assessment has occurred.
