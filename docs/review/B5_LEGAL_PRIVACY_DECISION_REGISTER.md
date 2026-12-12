# B5. Legal/Privacy decision register (Object Lock mode, retention, staging retention, erasure, patient identifier, legal holds)

**Prepared 2026-11-29 by GEPER Engineering (closure mission, worker W7). STATUS OF EVERY DECISION BELOW: AWAITING AUTHORISED REVIEW. NO APPROVAL OF ANY KIND HAS BEEN OBTAINED.**

**What this document is.** The decision package for blocker **B5** of `FINAL_RELEASE_READINESS_ASSESSMENT.md` ("Legal/Privacy decisions: Object Lock mode, retention, staging
retention duration, erasure vs immutability (VF-18), patient-identifier format"). It gives, for each decision, the technical consequences of each choice, the
security and privacy implications, the options, an **engineering recommendation clearly labelled as engineering's**, the evidence Legal/Privacy needs (already
produced, with paths), the exact rollback, the status, and a **blank approval block**. It extends items 4 and 5 of
[`CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md`](CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md) and item 3 of the same file (patient identifier); those items stay valid and
are kept consistent with this register (a cross-reference note was added to that file).

**What this document is not.**
* It is **not an approval** and records none. Every approval block is blank on purpose and must be completed only by the named role, in their own hand.
* It makes **no legal conclusion**. It does not say what DPDP, GDPR, NABL, ISO 15189, CDSCO or any other rule requires; where a repository document quotes such a rule it is
  cited as that document's text. A statement about "personal data" below means "data that identifies or can be linked to a person **as the product's own documents use
  the term**"; whether it is personal data in law is for Legal.
* It changes **no logic, no default and no flag**. `CLINICAL_ARTIFACT_LOCK_MODE` and `CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS` remain unset (fail closed);
  `CLINICAL_REPORT_PLATFORM_SAMPLE_ID` remains OFF.
* Engineering recommendations are about **technical reversibility, blast radius and what the code can enforce**. They are not recommendations on what the law or the
  hospital's policy should be.

Items marked **(emulated)** ran against a test double; items marked **(documented, not observed)** restate the provider's published behaviour as recorded in
`RPT01_D07_LOCK_MODE_COMPARISON.md` (Amazon S3 documentation read 2026-11-28; other providers unverified); nothing here was run against a real object store.

| ID | Decision | Today | Decider (role) | Status |
|---|---|---|---|---|
| LP-1 | Object Lock mode: Governance or Compliance | unset; finalise and release refuse | Hospital Legal/Privacy officer, then the founder | AWAITING AUTHORISED REVIEW |
| LP-2 | Retention periods: final artefacts, audit log, patient records (and everything else with no period) | 1825 / 3650-day product floor "NOT a legal finding" for VCF-lineage artefacts; audit log and patient records have **no** period and **no** purge | Legal/Privacy (counsel), with the founder | AWAITING AUTHORISED REVIEW |
| LP-3 | Staging retention duration | unset; **no report can be finalised or released until it is set** | Founder, bounded by Clinical (maximum) and Legal/Privacy (ceiling) | AWAITING AUTHORISED REVIEW |
| LP-4 | Erasure requirements versus immutability (VF-18) | **no erasure or anonymisation function exists**; the application cannot delete a stored object | Legal/Privacy, then the founder | AWAITING AUTHORISED REVIEW |
| LP-5 | Patient identifier format (report, audit log, the local unlinked path) | nothing printed on the linked report; the local path can print name, DOB, gender | Clinical owner AND Legal/Privacy (both) | AWAITING AUTHORISED REVIEW |
| LP-6 | Legal holds (D-07 workflow) and deletion requirements | workflow built, one hold per report; no role holder designated | Legal/Privacy, with the hospital that designates the role holders | AWAITING AUTHORISED REVIEW |

**Order of decision (engineering's reading of the dependencies; the decider may reorder).** LP-4 and LP-1 first (they are the same question seen from two sides), then LP-2 and LP-3
(the staging period depends on the mode), then LP-6, and LP-5 in parallel with Clinical.

---

## Evidence produced for this register (2026-11-29, worker W7; scripts and raw outputs outside the repository)

All commands from `/home/user/GEPER` with the sprint venv; scratch PostgreSQL 16.15 of this worker (port 54380). Raw outputs:
`/tmp/claude-0/-home-user-GEPER/8416f4ea-02fc-517a-b82d-6729309942d3/scratchpad/verify2/w7/` (not in the repository).

| Ref | What was run | Result |
|---|---|---|
| W7-E1 | `pytest clinical/tests/test_stab_d07_artifact_store.py test_stab_d07_final_artifact_gate.py test_stab_rpt02_platform_sample_id.py test_stab_rpt02_d02_vcf_sample.py test_closure_data10_retention_policy_range.py test_closure_data16_rpt19_portal_tombstone.py` against the scratch cluster | **135 passed** (48 s) |
| W7-E2 | Introspection of `clinical/artifact_store.py` (`erasure/store_interface.txt`) | `FinalArtifactStore` and `S3ObjectStore` expose only `extend_retention, head, list_versions, put_immutable, read, set_legal_hold`; **no name containing delete / remove / erase / purge / expire / bypass in the module**; the only S3 operations the module names are `put_object`, `get_object`, `head_object`, `put_object_retention`, `put_object_legal_hold` and `list_object_versions` (read from the `_call(...)` sites, lines 294-351); no DAO method in `clinical/data_access.py` matching erase / anonymis / redact / forget / delete_patient |
| W7-E3 | Privilege matrix of every login role on the identifying tables, after all 23 migrations as in the working tree (`erasure/grants_matrix_output.txt`; first run 03:08 UTC, **re-run 05:01 UTC on a fresh database after the last edit of migrations 0022/0023 at 04:09 UTC**: the two runs differ only for `clinical_auth`, whose grants were narrowed by that edit (worker W5's VF-14 minimisation, `verify2/W5.md`): it no longer reads `patients` or `audit_log` and no longer holds table-level `SELECT`/`UPDATE` on `patient_logins`; every statement in LP-4.2 is from the 05:01 run) | see section LP-4.2 |
| W7-E4 | A superuser's `UPDATE` and `DELETE` on an `audit_log` row inside a rolled-back transaction (`erasure/grants_matrix.sql` part 3) | **both succeed**: the audit log's append-only property is enforced by grants, not by a trigger, so the database owner can alter it |
| W7-E5 | Real renderer: the same synthetic document rendered with no identifier, with a platform sample UUID, with three illustrative identifier strings in the same row, and through the local unlinked path with a synthetic name (`identifier_examples/render_examples_output.txt`) | section LP-5.3 |
| W7-E7 | Worker W6's results (2026-11-29, **emulated moto 5.2.6, not AWS**): contract runner 9/9 in both lock modes; 91 in-process emulated tests; 24 + 46 tests on endpoint selection and the policy files; DR drill (200 reports, 600 objects) | `verify2/W6.md`; `S3_OBJECT_LOCK_VERIFICATION_PLAN.md`; `DISASTER_RECOVERY_RUNBOOK.md` |
| W7-E6 | Earlier evidence still valid (V5, 2026-11-28): E5/E6/E7/E8 of `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md`: 60 + 59 tests, both lock modes through the real `S3ObjectStore` with a recording fake client (**emulated**), the two staging queries valid against the real schema | unchanged |

---

# LP-1. Object Lock mode: Governance or Compliance

## LP-1.1 The decision asked
Which Object Lock mode the final-artefact store uses: `GOVERNANCE` or `COMPLIANCE` (the only two values the code accepts; there is **no default**). The founder's D-07 decision
(`GEPER_DECISION_RECONCILIATION.md` sections 8-9) selected "immutable, versioned object storage with object lock" and deliberately left the mode until Legal/Privacy has been heard.

## LP-1.2 Who decides
Hospital Legal/Privacy officer (answers the four questions of `RPT01_D07_LOCK_MODE_COMPARISON.md` section 3), then the **founder** (selects the mode). The hospital also decides who, if anyone, holds a bypass-governance right.

## LP-1.3 Technical consequences (what the code does in each mode)

| Aspect | Governance | Compliance | Source |
|---|---|---|---|
| Request the service sends | `ObjectLockMode=GOVERNANCE`, `ObjectLockRetainUntilDate=finalise + staging days` | identical except `COMPLIANCE` (**emulated**, V5-E7) | `clinical/artifact_store.py`; `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` 4.3 |
| Extend the lock (first release: release + the report's `retention_days`) | allowed; the interface only ever extends | allowed; same | `data_access.py::_extend_final_artifact_retention`; `artifact_store.py` |
| Shorten or remove before the date | only a principal holding `s3:BypassGovernanceRetention` that also sends the bypass header (documented, not observed) | nobody, including the account's root user; only closing the whole account (documented, not observed) | `RPT01_D07_LOCK_MODE_COMPARISON.md` section 1 |
| Application's own ability to delete or shorten | **none in either mode**: the interface has no such method (W7-E2) and the service credential must not carry delete-version or bypass rights | same | `artifact_store.py`; `docs/CLINICAL_DEPLOYMENT.md:101-103` |
| Legal hold | independent of retention; blocks permanent deletion of that version even for a bypass holder | same | comparison section 1 |
| Mode recorded | per stored object (`report_final_artifacts.lock_mode`); changing the configured mode later affects **new** writes only | same | migration 0019; comparison section 4 |
| Tamper **evidence** (SHA-256 in PostgreSQL, verified on write and read, reconciliation) | identical | identical | `verified_put`, `verified_read`, `reconcile_final_artifacts` |

## LP-1.4 Security and privacy implications
* **Governance:** the guarantee against a privileged insider is only as strong as the control of the bypass permission and of the account owner. A compromised administrative credential can shorten or delete a locked version.
  Over-long or mistaken dates are correctable (cost of erring long is lower).
* **Compliance:** strongest tamper-**resistance** (no override exists). A mistaken or over-long lock cannot be undone; an erasure obligation that arises before the lock date cannot be honoured by the store. The date can only be extended. **Irreversible for objects already written.**
* **Neither mode changes tamper-evidence**, and neither protects the PostgreSQL rows (W7-E4: the database owner can alter the audit log; the rows referencing the objects are protected by grants only).
* Provider behaviour is unverified: a "Compliance" claim holds only on a provider that offers the "not even the owner" property; this must be proven per provider by `scripts/run_artifact_store_contract.py` (rewritten on 2026-11-29 by worker W6 with a read-only `doctor` mode and a `contract` mode for a disposable bucket; **run only against an emulator**, moto 5.2.6: 9 of 9 checks in GOVERNANCE and 9 of 9 in COMPLIANCE, with the emulator's known differences stated; the emulator accepts a raw retention shortening and a wrong checksum, so the client guard and the read-back verification are load-bearing; **real S3 is BLOCKED BY INFRASTRUCTURE**, `S3_OBJECT_LOCK_VERIFICATION_PLAN.md`).

## LP-1.5 Options
* **1A Governance**, with an audited bypass procedure written by the hospital (nothing is shipped: the bypass principal, its audit and a two-person control would have to be designed).
* **1B Compliance** (accepts that no erasure before the date can be served by the store; see LP-4).
* **1C Defer** (today): no report can be finalised or released; no signed report can reach the portal or a LIMS.
* **1D Governance for validation and pilot buckets, Compliance later for production** (new writes use the new mode; existing objects keep theirs). Technically supported (the mode is per object).

## LP-1.6 Engineering recommendation (ENGINEERING'S, on reversibility only; not a legal recommendation)
Engineering's earlier written position stands (`RPT01_D07_LOCK_MODE_COMPARISON.md` section 5): obtain Legal's answers to questions 1 and 2 first. In addition, on the **one technical asymmetry**: Governance-to-Compliance is
reversible for new writes, Compliance-to-anything is not for written objects. If a bucket must be configured before Legal has answered (for example for the first real-S3 contract run, blocker B7, or a validation environment), engineering
recommends **Governance, on a bucket that holds no real patient report**, and recommends **against Compliance on any bucket that will hold a real patient report until question 1 (erasure before the date) has a written answer**. Which mode a production bucket uses is Legal's and the founder's decision.

## LP-1.7 Evidence Legal/Privacy needs: already produced
`RPT01_D07_LOCK_MODE_COMPARISON.md` (the comparison and the four questions); `RPT01_D07_OBJECT_STORAGE_DESIGN.md` section 5 (retention under lock) and 11 (as built); `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` 4.3 (request shapes in both modes, emulated); this register (LP-4.2 privilege matrix, W7-E3/E4).
Also produced 2026-11-29 by worker W6 (emulated, not AWS): `S3_OBJECT_LOCK_VERIFICATION_PLAN.md` (the exact resource list for the infrastructure owner), `docs/review/s3/` (application-principal, auditor, bucket and KMS policies and the expected bucket configuration: no delete-version or bypass right for the service), `DISASTER_RECOVERY_RUNBOOK.md` (restore ordering for database plus bucket).
**Not available (cannot be produced from a sandbox):** a real-provider contract run (blocked by infrastructure); the hospital's own answers.

## LP-1.8 Rollback
Before any object is written: unset the variable; the pipeline fails closed again. After objects exist there is **no rollback of a lock**: Compliance objects stay locked until their date; Governance objects until a bypass holder acts. Rolling back migrations 0019 and 0020 drops reference tables only (`pg_dump` them first); objects are never deleted by a rollback.

## LP-1.9 Approval block (blank; Engineering has not filled it)
| Field | Hospital Legal/Privacy officer | Founder |
|---|---|---|
| Approver name and role (own hand) | | |
| Date | | |
| Decision (1A / 1B / 1C / 1D / other) | | |
| Written answers to the four questions (comparison section 3) | | |
| Bypass-right holder(s), or none | | |
| Provider | | |
| Conditions | | |

---

# LP-2. Retention periods: final artefacts, audit log, patient records

## LP-2.1 The decision asked
The retention period, and the end-of-life action, for each class of record the platform keeps. The founder's rulings (D0c, D2 re-ruled 2026-09-09, D3, D4, D6, D7 in `clinical/retention.py`) fix the **mechanism** (clock from first release; tombstone not delete; inherit the VCF period; the application cannot delete). The **numbers** are the product's own floor, expressly "NOT a legal finding" (`clinical/retention.py:153-161`); the counsel input is recorded as pending (register DATA-10: "BLOCKED - FOUNDER DECISION: counsel pending").

## LP-2.2 Who decides
Legal/Privacy (counsel) states the schedule; the founder ratifies. The hospital's own records-retention schedule is outside this repository.

## LP-2.3 What exists today, per record class (read from the code)

| Class | Retention period today | End-of-life action today | Where |
|---|---|---|---|
| **Final signed artefacts** (JSON and two PDFs, in the object store) | lock set at finalise = finalise + staging days (**unset**, LP-3); at first release extended to **first release + the report's own `retention_days`** | **none: nothing in the application ever removes an object** (W7-E2); removal after expiry is a separate operator act on the store | `data_access.py::finalise_report`, `::_extend_final_artifact_retention` |
| The report's `retention_days` | **1825 days (adult) / 3650 days (minor at collection)**, resolved once at VCF creation from age at collection (`MINOR_AGE_THRESHOLD_YEARS = 18`, "my own decision, not ruled"); per-organisation override via `set_retention_policy` within `RETENTION_POLICY_MIN_DAYS`..`MAX_DAYS` (defaults 1 to 36,500; environment-tunable) | tombstone (a PostgreSQL flag), run by `RetentionPrincipal.purge_expired`, **which nothing schedules** ("Records are kept indefinitely", `CLINICAL_DEPLOYMENT.md:23`) | `clinical/retention.py:153-161`; `data_access.py` (`set_retention_policy`, `RETENTION_POLICY_*`) |
| VCF, interpretations, reports (database rows), call sets, claim/return/notification events | inherit the VCF period at creation; clock from release | tombstone only; **"content redaction of tombstoned rows is NOT implemented"** | `retention.py` rulings D4, D6, D7 |
| **Audit log** | **none**: "audit_log itself is EXEMPT from retention and is never a purge target" (ruling D7) | none; append-only by grant for the application roles; **the database owner can alter or delete rows (W7-E4)** | `retention.py:49-52`; schema grants |
| **Client IP address and User-Agent on audit rows** (`audit_log.ip_address`, `audit_log.user_agent`; QA-OBS-004, migration 0034) | **none decided**: they are columns of `audit_log`, so ruling D7 applies unchanged (exempt from retention, never a purge target); personal data, minimised to the address and a 256-character User-Agent | none; append-only by grant for every application role (no UPDATE/DELETE on the columns); **no redaction or expiry exists and none is invented here** | `0034_audit_log_client_context.sql`; `tests/test_qa_retention_for_client_context_and_decision_records.py` |
| **QC correction requests and decisions** (`sample_qc_correction_requests`, `sample_qc_correction_decisions`; QA-BUG-010, migration 0035) | **none decided**: clinical decision records following the audit-log position (D7); they are the evidence for why a failed QC result was overridden | none; append-only; no purge implementation | `0035_sample_qc_failure_is_final.sql` |
| **Duplicate-patient decisions** (`patient_duplicate_decisions`; QA-BUG-002, migration 0036) | **none decided**: follows the audit-log position (D7) and the patient-record position below (no retention class) | none; append-only; no purge implementation | `0036_patient_duplicate_decisions.sql` |
| **Patient records** (`patients`, `external_identifiers`, `consents`, `orders`, `samples`, `patient_logins`, `patient_sessions`) | **none**: no retention class, no purge path; `RETENTION_ARTEFACT_CLASSES = ("vcf",)`; patients can only be marked `disabled` | none | `retention.py` (no patients/consents/orders in any `_purge_*`); `schema.sql` |
| Backups, WAL, replicas, dumps | none; "their erasure is an unresolved policy item"; no automated backups exist | none | `retention.py:725-737`; `CLINICAL_DEPLOYMENT.md` |
| Logs (access logs carry record UUIDs and client addresses) | none | none | `CLINICAL_DEPLOYMENT.md` "Logs and privacy" |
| Copies outside GEPER (LIMS exports, downloaded PDFs, the local run directories of the engine, e-mail) | outside the platform's control | outside | n/a |

## LP-2.4 Technical consequences of choosing a period
* A shorter policy set later **does not shorten** what is already stored (the lock can only be extended; Governance: only through a bypass).
* A period **longer than the database rows' period** is harmless to integrity (the objects outlive the tombstoned rows; reconciliation reports objects with no live row as orphans).
* A **period shorter than the object lock** leaves the rows tombstoned while the object persists: the object remains readable to anyone with store access although the platform no longer shows it.
* The accepted range for the override is 1 to 36,500 days; a floor or ceiling needs only the two settings (no code change), but they apply to **new** policy values only.
* No class other than the VCF lineage has a mechanism, so any period Legal states for **patient records, the audit log, backups and logs** needs new work (a purge or anonymisation operation, authorised and audited) before it can be applied.

## LP-2.5 Security and privacy implications
* Indefinite retention (today, de facto) keeps identifying data (name, DOB, sex, portal e-mail) as long as the database exists; the audit log and patient rows have no end-of-life.
* An operable purge would be a **new destructive capability**; the founder's D0c ruling ("the application still cannot delete, which is what every claim rests on") must be reconciled with any such design. Engineering does not propose to weaken it.

## LP-2.6 Options
* **2A Keep the mechanism and the product floor** (1825/3650) as the interim operating value, **explicitly recorded as a floor, not a legal finding**, until counsel states the schedule.
* **2B Counsel states a schedule per class** (table in LP-2.9); engineering then sets `set_retention_policy` values (no code change for the VCF lineage) and scopes the new work for the classes that have no mechanism.
* **2C A shorter or longer policy than the floor** (counsel's number; accepted range 1 to 36,500 days).
* **2D Retain-everything stance for the audit log and patient identity rows** with a written rationale (and no purge built).

## LP-2.7 Engineering recommendation (ENGINEERING'S)
Do not set any production period before counsel's schedule (2B). Until then run with **2A**, recorded in the deployment's decision log as "product floor, not a legal finding". Engineering recommends that counsel's answer be given **per class** using the table in LP-2.9 because five of the eight classes in LP-2.3 have no mechanism at all, and the answer determines what must be built.

## LP-2.8 Evidence Legal/Privacy needs: already produced
LP-2.3 above (from the code); `clinical/retention.py` (rulings and the caveat on the numbers); `DATA-10` register entry and test `clinical/tests/test_closure_data10_retention_policy_range.py` (23 tests, passed in W7-E1); `CLINICAL_DEPLOYMENT.md` "Retention" rows.
**Not available:** counsel's schedule; the hospital's records-management policy; a sizing of existing audit rows holding names (the read-only tool `clinical/audit_payload_exposure_report.py` must be run by the hospital DBA against its own database, tracker row DB-17).

## LP-2.9 Approval block (blank), with the schedule counsel is asked to fill
| Record class | Period (days or "until event") | End-of-life action (tombstone / anonymise / erase / retain indefinitely) | Basis stated by counsel |
|---|---|---|---|
| Final signed artefacts (object store) | | | |
| VCF, interpretations, reports (database rows) | | | |
| Audit log | | | |
| Patients and external identifiers | | | |
| Consents, orders, samples | | | |
| Patient portal logins and sessions | | | |
| Backups, WAL, replicas | | | |
| Logs | | | |
| Not-yet-released ("staging") artefacts | see LP-3 | | |

| Field | Legal/Privacy (counsel) | Founder |
|---|---|---|
| Name and role (own hand) | | |
| Date | | |
| Option (2A / 2B / 2C / 2D / other) | | |
| Conditions | | |

**Rollback of a retention setting.** Change the policy value (new rows only; stored rows keep their resolved `retention_days`); locks already extended are never shortened (Governance bypass only).

---

# LP-3. Staging retention duration

## LP-3.1 The decision asked
`CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS`: the initial lock period given to a final artefact when it is written. It must cover the interval between finalise and first release, and it also fixes how long never-released artefacts (retracted before release, cancelled, orphans of a failed finalise) stay locked. **No default exists anywhere, so no report can be finalised or released until a value is set.** The founder said not to invent the number.

## LP-3.2 Who decides
The **founder** chooses a value at least Clinical's stated maximum approval-to-first-release delay (plus a margin) and at most Legal/Privacy's ceiling on holding never-released patient-derived content. If the two bounds do not overlap, that conflict is the finding to escalate.

## LP-3.3 Technical consequences (code facts)
* Unset, empty, zero, negative or non-numeric: `ArtifactStoreNotConfigured`; finalise and every release (portal, LIMS, external) refuse (HTTP 409 `final_artifact_not_ready`, 503 `final_artifact_store_unavailable`).
* `retain_until = written_at + staging days` (`data_access.py::finalise_report`); at first release extended to release + `retention_days` only if later; never shortened.
* **Too short:** the lock may lapse before the first release; if something outside the software then removes the unlocked object, release is refused (fail closed) and the report must be re-finalised. No wrong report is released. (Whether S3 accepts a new retention on a version whose lock has lapsed is **not verified**.)
* **Too long:** never-released objects hold patient-derived content with no retention clock of record; in Compliance they cannot be removed earlier; in Governance only through a bypass.
* The value is read from the API container environment once per distinct configuration and affects **new** writes only.

## LP-3.4 Security and privacy implications
Every never-released artefact (a retracted-before-release report, a cancelled order's report, an orphan from a failed finalise) contains a rendered clinical report (sample id, run id, the clinician's name and registration number, variants, which are genomic data). Legal must say how long that may be held and whether a retracted or cancelled report's artefact must be removable earlier (this is LP-1 question 1 again).

## LP-3.5 Options
3A leave unset (today); 3B one value derived by the method; 3C per-environment values (short in validation, derived in production). The number is the founder's.

## LP-3.6 Engineering recommendation (ENGINEERING'S)
Decide LP-1 first (the cost of erring long differs by mode). Then use the method in `RPT01_D07_STAGING_RETENTION_PROPOSAL.md` section 4. Engineering proposes **no number**. If the hospital has no history yet (no approved report has ever been released), Clinical's stated maximum is the only input; recommend **3C** so that a validation environment can run with a deliberately short value on a Governance bucket holding only synthetic reports.

## LP-3.7 Evidence already produced
`RPT01_D07_STAGING_RETENTION_PROPOSAL.md`; the two read-only queries (validated against the real schema on an empty scratch database: `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` evidence E8; they return no patient data); 59 gate tests (W7-E1 includes them). **Not available:** the hospital's real approval-to-release distribution (tracker row DB-14); Clinical's maximum (tracker C-06); Legal's ceiling (tracker L-05).

## LP-3.8 Rollback
Unset or change the variable and recreate the API container; a changed value affects new writes only; existing objects keep the staging date they were written with (extend-only; shorten only through a Governance bypass).

## LP-3.9 Approval block (blank)
| Field | Founder | Clinical (maximum delay) | Legal/Privacy (ceiling) |
|---|---|---|---|
| Name and role (own hand) | | | |
| Date | | | |
| Bound stated (days) | n/a | | |
| Value chosen (days), per environment | | n/a | n/a |
| Conditions | | | |

---

# LP-4. Erasure requirements versus immutability (VF-18)

## LP-4.1 The decision asked
What the hospital does when a person asks for their data to be erased, or a court or the hospital's own policy requires it, **and the data sit in immutable storage and in append-only tables**. The application has **no erasure or anonymisation function** and **cannot delete a stored object** (W7-E2). The register keeps the question as DBP-18/21 and AUTH-07 (existing audit rows) and VF-18.

## LP-4.2 The exact technical consequences, by data location

Where identifying or linkable data sit, and what can be done to each **today**, by whom:

| Location | What it holds (observed or from code) | What the application can do | What a database owner / storage administrator can do |
|---|---|---|---|
| Final JSON + two PDFs in the object store (server-rendered) | **no patient name or DOB** (render input has none; "De-identified / Research Sample"), the VCF-derived sample id, run id, variants (genomic data), the approving clinician's name and registration number, `input_vcf` file name; with the platform-sample-id switch ON also the platform sample UUID | read, verify, extend a lock, set a legal hold. **Cannot delete, overwrite or shorten** | see the mode table below |
| Final artefacts of the **local, unlinked** path (`geper.review.signoff` with `geper_patient_meta.json`) | **can include** Patient Name, Date of Birth, Gender, Referring Physician (LP-5.2) | these are files on a lab machine, outside the store unless the lab uploads them | whoever holds the files |
| `patients` (`name`, `dob`, `sex`, `disabled`) | name, DOB, sex | `clinical_app`: no privilege on the table (provisioning-only login after 0022/0023); **`clinical_web` and `clinical_worker` hold table-level `SELECT, INSERT, UPDATE`, so they can rewrite `name`, `dob`, `sex`, `disabled`** (W7-E3 section 2) and **no `DELETE` on any table**; **no code path** performs a rewrite; `DELETE` would also fail on the foreign keys from `consents`, `orders`, `external_identifiers`, `patient_logins`, `patient_sessions` | owner/superuser: anything |
| `external_identifiers` | hospital identifiers (`id_type`, `id_value`) | web/worker `SELECT, INSERT, UPDATE`; no reader exists in any report path | owner/superuser |
| `patient_logins` | portal e-mail (an e-mail is stored; the audit log no longer carries it for new rows) | `clinical_auth`: no table-level privilege, column-level `UPDATE` on 7 credential-state columns (not `email`); web/worker: `INSERT` plus **column-level `UPDATE` on `email` and 12 other columns** (W7-E3 section 4); no delete | owner/superuser |
| `consents`, `orders`, `samples` | patient linkage, consent history | web/worker: `SELECT, INSERT` and column-level `UPDATE` on consents (`withdrawn_at`, `withdrawn_by`, `superseded_by`), orders (`state`, `placed_at`, `cancelled_at`) and samples (QC columns); no delete (W7-E3 section 4) | owner/superuser |
| `audit_log` | existing rows **may hold patient name and date of birth (pre-AUTH-07) and portal e-mail (pre-DATA-14)**; new rows hold ids and a withheld marker | `INSERT` and `SELECT` only; **no role has `UPDATE`, `DELETE` or `TRUNCATE`** (W7-E3) | **owner/superuser can `UPDATE` and `DELETE` (W7-E4)**: a redaction of legacy rows is technically possible only outside the application and is itself a tamper of the audit trail |
| `report_final_artifacts`, `report_legal_hold_events`, `release_events`, `reports`, `vcfs` | hashes, version ids, object keys, report content, VCF content | web/worker `SELECT, INSERT`; retention role `SELECT` + `UPDATE (tombstoned_at, tombstoned_by)` only; **no delete** | owner/superuser |
| Backups, WAL, replicas, dumps | a copy of everything above | **none exist or are scheduled**; an operator's own backups are outside the application | the hospital's backup policy |
| Logs | record UUIDs in URL paths, client addresses | none | the hospital's log policy (`CLINICAL_DEPLOYMENT.md` "Logs and privacy") |
| LIMS exports, e-mailed or downloaded PDFs | copies | none | outside the platform |

**What a deletion request that covers a signed report can and cannot do, by Object Lock mode (documented behaviour of Amazon S3, not observed; no real store was available):**

| | Governance | Compliance |
|---|---|---|
| Before the retain-until date, no legal hold | A principal with `s3:BypassGovernanceRetention` can delete the version (the service must not hold this right). **Possible**, by a procedure the hospital would have to write; nothing is shipped | **Impossible** for anyone short of closing the account. The object stays until the date; a request can only be answered "held until `<date>`" |
| Before the date, legal hold in force | Blocked even for a bypass holder; the hold must first be released (two different `Legal and Privacy` people in the built workflow) | Blocked (and the date blocks anyway) |
| After the date and no hold | Deletable by a principal with delete rights, or by a lifecycle rule (**not** configured by GEPER); nothing in GEPER deletes | same |
| PostgreSQL rows that reference the object (hash, version id, key) | unchanged by an object delete; `reconcile_final_artifacts` would report the object missing and **release/verification would fail closed** for that report | same |
| The database's own copy of the report content (`reports`) | no erasure function; tombstone hides it; rows remain | same |

**Retraction is not erasure (RPT-13, W2 results, 2026-11-29).** A retracted report is refused on the next request of the same staff session (download 409 `report_retracted`; release 409; the portal shows the fixed withdrawal notice), but **nothing is deleted or altered**: the stored hashes, the seal, the final-artefact record and the retraction row are unchanged, and the **originals are preserved for audit**: an Auditor or Administrator can read a retracted report's stored bytes through an audited, audit-only route (`GET /review/reports/{id}/retracted-final-report/{kind}`, retracted reports only, re-hashed on every read). A deletion request therefore cannot be answered by retracting the report; it would also have to be reconciled with that preserved audit copy (LP-4.4 option 4D scope).

**Net effect today, in either mode:** a request that covers a signed report **cannot be fulfilled by the application**. In Governance it can be fulfilled for the object **only** by an out-of-band, audited operator procedure that does not exist; in Compliance not at all before the date. For the
**database**, no mode matters: a request touching `patients`, `external_identifiers`, `patient_logins` or `audit_log` also cannot be fulfilled by the application as shipped; tombstoning and disabling are the only available acts and neither removes data.

## LP-4.3 Security and privacy implications
* A bypass right (Governance) is the most powerful credential in the design: it must never be given to the service, and its use must be two-person and audited. A broken bypass control defeats the immutability claim.
* Anonymising or pseudonymising `patients` rows in place is technically permitted to the web and worker logins (W7-E3) but is **unaudited by design today** (no code path) and would not change the immutable objects, the audit log or the backups.
* The audit log's append-only property depends on grants, not on a mechanism that resists the owner (W7-E4); a redaction procedure for legacy rows must be treated as an exceptional, recorded administrative act.
* Erasure and legal holds interact (LP-6): a held report cannot be erased even where a bypass exists.
* **A restore from backup brings back whatever the backup held** (derived, not run): the disaster-recovery runbook restores the database and the bucket together (it says nothing about erasures); any erasure design needs a rule for backups and for re-applying erasures after a restore (the application has no backup scheduling today, `CLINICAL_DEPLOYMENT.md`).

## LP-4.4 Options (none is implemented; what each needs from Legal)

| Option | What it is | Technical shape (what would have to be built) | What it needs from Legal |
|---|---|---|---|
| **4A Legal exemption documented** | The hospital records, per class, that retention obligations override erasure for signed clinical reports (and states what it does tell a data subject) | none (documentation only); keep tombstone + disable patient + stop portal access as the operational response | A written position per class: which records are exempt, on what stated basis, and the wording given to a requester |
| **4B Tombstoning plus access removal** (exists) | Mark records tombstoned, disable the patient, withdraw consent, retract/withdraw reports so the portal stops showing them (RPT-13, DATA-16/RPT-19 behaviours) | exists; it **hides, it does not erase** | Confirmation that access removal is an acceptable interim for each request type, and what is said to the requester |
| **4C Crypto-shredding by per-object keys** | Encrypt each artefact (client-side envelope encryption) with its own data key held outside the store; "erase" = destroy the key, leaving unreadable ciphertext under the lock | **new architecture**: key management and custody (D-09-style two custodians?), a plaintext-hash policy (the SHA-256 in PostgreSQL would still bind the plaintext; verify-on-read cannot succeed after the key is gone, so the gate must treat a "shredded" state as a recorded terminal state, not an integrity incident), key-destruction audit, backups of keys vs data. Works in **both** modes because it does not delete the object | Whether destroying the key counts as erasure for the hospital's purposes (a legal question; engineering does not assert it), the permitted residual (ciphertext, hash, object key, version id, timestamps), and who may order a destruction |
| **4D A bounded erasure/anonymisation workflow** | A designed, audited, Legal-approved operation limited to named data classes (for example: `patients` identifying columns to a fixed pseudonym; `external_identifiers` and `patient_logins` rows; Governance-mode object removal through a separate bypass principal for **never-released** or retracted artefacts) with a request record, two-person authorisation, refusal while a hold is in force, and a certificate of what was and was not erased | **new work**: a dedicated principal and role, schema for erasure requests, DAO operations, tests, a DBA/storage runbook, interaction with D0c ("the application cannot delete"), with the founder's ruling needed for that conflict | The scope per class, the two-person rule, what stays (audit ids, hashes), time limits, how a request is evidenced, and whether released signed reports are in or out of scope |

Options are **not exclusive**: 4A plus 4B describes the system as it can be operated today; 4C or 4D add capability and are new, unauthorised work with no estimate.

## LP-4.5 Engineering recommendation (ENGINEERING'S, on what the code can enforce)
1. **Obtain Legal's written position on questions 1 and 2 of the lock-mode comparison and the per-class exemption (4A) before choosing anything to build.** Engineering will not design a destructive capability without the scope.
2. Until then operate with **4A + 4B** and state plainly to the hospital that **the application cannot erase**; the sign-off wording of LP-4.7 records that Legal knows it.
3. If Legal answers that erasure of signed reports before the retention date can be required: engineering recommends **4D in Governance mode** for objects (the only route in which the store can honour it) **and** that crypto-shredding (4C) be evaluated as the alternative that also works in Compliance; it recommends **against** building either before the founder has ruled on how D0c ("the application cannot delete") coexists with it.
4. Independent of the above, engineering recommends that the **existing audit rows** question (AUTH-07, tracker L-02) be answered after the hospital DBA has run the read-only sizing tool (DB-17); a redaction by a DBA is possible but is an edit of the audit trail and should be an explicit, recorded exception.

## LP-4.6 Evidence already produced
LP-4.2 (this register, W7-E2/E3/E4); `RPT01_D07_LOCK_MODE_COMPARISON.md`; `RPT01_D07_OBJECT_STORAGE_DESIGN.md` section 5 ("whether a data-subject erasure request can override an unexpired lock is the open question the register keeps as DBP-18/21"); `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` 4.5 item 4 and 3.3; register entries DATA-14 and AUTH-07; `clinical/audit_payload_exposure_report.py`.
**Not available:** any Legal position; a real-store behaviour test; a count of audit rows holding names on a hospital database.

## LP-4.7 Rollback
Nothing is implemented, so there is nothing to roll back. If 4C or 4D were later authorised and built, the rollback is "disable the principal / do not enable"; **an erasure already carried out is not reversible**, which is why the approval block asks for the two-person rule.

## LP-4.8 Approval block (blank)
| Field | Legal/Privacy officer | Founder |
|---|---|---|
| Name and role (own hand) | | |
| Date | | |
| Written position on erasure requests inside the lock window | | |
| Option(s) (4A / 4B / 4C / 4D / other) | | |
| Per-class scope and exemptions | | |
| Acknowledgement: **the application as shipped cannot erase a signed report or a stored object** (Y/N) | | |
| Conditions | | |

---

# LP-5. Patient identifier format (report, audit log, local unlinked path)

## LP-5.1 The decision asked
The founder's decision of record: the signed report carries the platform sample ID **and an approved privacy-preserving patient identifier, never the full name**; the **format** needs Clinical **and** Legal/Privacy approval (`GEPER_DECISION_RECONCILIATION.md` section 10, row 13). Nothing is derived, guessed or printed today. The decision asked: (a) what, if anything, identifies the patient on the signed report; (b) what identifier the audit log may carry; (c) how date of birth and initials are treated wherever an identifier appears; (d) what happens to the local unlinked path that can print name, DOB and gender (VF-15).

## LP-5.2 Who decides
**Both** the Clinical owner and the Hospital Legal/Privacy officer. The data controller's policy is outside the repository.

## LP-5.3 What the report prints today (rendered by the real renderer, W7-E5)

All from the repository's synthetic test document (`tests.test_signoff._make_document()`); header block of the signed PDFs (text extracted with `pdftotext -layout`). **Cases C, D and E are NOT implemented options**: no patient-identifier row exists, so the illustrative strings were placed in the existing "Platform Sample ID" row purely to show space and wrapping in the real layout.

**A. No identifier (today, default; flag OFF).** Full / short PDF:
```
   Patient                                           De-identified / Research Sample
   Sample ID                                         SAMPLE01
   Run ID                                            BIJ-RUN-20260806T00000
   Genome Reference Build                            GRCh38
-- short:
  Patient                       De-identified / Research Sample               Sample ID                  SAMPLE01
  Run ID                        BIJ-RUN-20260806T00000                        Reference Build            GRCh38
```
**B. Platform sample UUID (the one implemented identifier; flag ON).** The short PDF now keeps the UUID on one line (the wrapped-UUID presentation defect VF-13 was fixed on 2026-11-29: see B6 item CL-2):
```
   Platform Sample ID                                7d3c1c3e-5a52-4a0e-9b0b-0d8f3f2b6a11
-- short:
  Patient                       De-identified / Research Sample               Sample ID                  SAMPLE01
  Platform Sample ID            7d3c1c3e-5a52-4a0e-9b0b-0d8f3f2b6a11
```
**C/D/E. Illustrative strings in the same row (layout only):** `GP-7F3K-9Q2M` (a pseudonymous code), `MRN 00123456` (a hospital number), `A.K. / 1990` (initials and a birth year). All three fit on one line in both PDFs.
**F. The local, unlinked path (`geper.review.signoff` merging the physician into an existing `geper_patient_meta.json`; exists today; synthetic name):**
```
  Patient Name                                    SYNTHETIC Example Name
  Date of Birth                                   1990-01-01
  Gender                                          F
  Referring Physician                             Dr Identity Check
-- short:
  Patient Name                  SYNTHETIC Example Name                        Date of Birth               1990-01-01
  Gender                        F                                             Referring Physician         Dr Identity Check
```
This block is bound into the content hash (RPT-20, version 3). **Linked** runs are rendered server-side and cannot carry it (the render input has no name field; pinned by test); the **local unlinked path remains** (register VF-15).
Worker W2's results file (`verify2/W2.md` section 5; 6 tests in `geper/tests/test_vf15_unlinked_signoff_patient_identifiers.py`) pins exactly what prints where on that path, and adds three facts for Legal/Privacy:
* it **prints** patient name, date of birth, gender and referring physician in the full PDF header table and in the short PDF identity block, **and the patient name in both PDFs' page-header band** ("Summary Report -- `<name>`"); without a usable `patient_name` both PDFs print "De-identified" and no DOB, gender or physician row (DOB and gender are not printed even if present);
* the source file `geper_patient_meta.json` (name, DOB, gender, physician, consent) is **stored in plain text** in the run directory; it is **not** in `geper_results.json`, the Markdown report, the manifest, the audit log, the LIMS JSON/CSV, `status` or `list-pending` output;
* **finding (not changed):** `patient_meta_sha256` (in the results document and the manifest) is an **unsalted SHA-256 of the printed block**, so anyone holding the exported results JSON can confirm a guessed name + DOB (+ gender, physician) offline. Salting, keying or moving it into the manifest only is a decision for this register (LP-5, option group "local unlinked path" below).

## LP-5.4 Technical consequences
* Any identifier option needs a **new content-hash version** ("a new hash version, never retroactive", `GEPER_DECISION_SHEET.md:37`), a renderer change in `geper/report/summary.py::_build_patient_header_table` and `summary_short.py::_build_identity_block`, a row in the signed JSON, and positive and negative tests that no name reaches the render input.
* A **change of identifier** later needs a new report version (stored objects are immutable); nothing is rewritten.
* The identifier printed must stay equal to the platform record; the server-side render removes the earlier corrupt-patient-meta hazard (RPT-09) for linked runs only.
* **Audit log.** New rows: `patient_created` carries `sex` only, the patient is the `resource_id` UUID; portal enrolment carries the patient id; both writers withhold `dob`, `date_of_birth`, `birth_date`, `patient_name`, `patient_dob`, `full_name`, `patient_email` at any depth (DATA-14). **Existing rows** may hold name/DOB/e-mail and cannot be changed by the application (LP-4.2, W7-E4); the treatment is a Legal ruling then possibly a migration (AUTH-07).
* Record UUIDs appear in URL paths and access logs (`CLINICAL_DEPLOYMENT.md` "Logs and privacy").

## LP-5.5 Security and privacy implications
A direct identifier on a PDF travels with the file (e-mail, print, LIMS upload) and, in Compliance mode, is held to the lock date and cannot be removed earlier (LP-1/LP-4). The more identifying the option, the larger the erasure problem it creates in the immutable store; options with a **pseudonym whose key is held outside the report** (3B/3E) keep the document itself low in linkability, at the cost of a key-custody procedure (3E).

## LP-5.6 Options (as `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` 3.4)
| Option | Prints | Exists in code today? | Legal/Clinical questions |
|---|---|---|---|
| 3A none (today) | "De-identified / Research Sample" + Sample ID (+ Platform Sample ID if RPT-02 is approved) | yes | Is sample-id identification sufficient for the receiving clinician and the laboratory's accreditation? |
| 3B the platform patient UUID | a UUID | the value exists; no row | Is a UUID acceptable on paper when UUIDs are treated as sensitive in logs? |
| 3C a hospital identifier (MRN) | a hospital number | `external_identifiers` exists; no reader, no `id_type` vocabulary | Is it privacy-preserving or direct? Who controls the type? |
| 3D initials plus a DOB element | e.g. initials and a year | `patients.name`, `patients.dob` | Do initials or any DOB element meet "privacy-preserving"? |
| 3E keyed pseudonym | an opaque code | none (new key custody) | Who holds the key, rotation, can the hospital re-identify? |
| 3F laboratory accession | an order/accession number | order ids exist; no accession field | Issued by the laboratory system, not by GEPER? |
And, for the local unlinked path: **3G keep as is**; **3H disable the name/DOB/gender block for any run that is to be signed for clinical use (print the de-identified block only)**; **3I label it "local, unlinked, not for clinical release"** (a content decision for Clinical; the label wording is theirs); **3J (in addition to any of the above) key or salt `patient_meta_sha256`, or keep it out of the exported results JSON** (the finding above; a content-hash/manifest change, new work).

## LP-5.7 Engineering recommendation (ENGINEERING'S)
For a first pilot: **3A plus the Platform Sample ID (RPT-02, subject to Clinical)**, because the platform sample UUID is already bound to the VCF sample column by the enforced D-02 check (a submitted run's printed Sample ID equals the platform UUID) and needs no new identifier,
no key custody and no new hash version. If the receiving clinician needs a further identifier, engineering recommends a **pseudonymous platform-issued code (3B or 3E)** over initials, DOB elements or a name, **for the linkability and erasure reasons in LP-5.5**. For the local unlinked path engineering recommends **3H** for any run signed for clinical use, subject to the clinical-use decision for unlinked runs (B6 item CL-4 and B1), **and 3J** (the unsalted hash lets an exported results file be tested against a guessed name and date of birth; engineering regards this as a privacy defect independent of which identifier is chosen). All of this is for the Clinical owner and Legal/Privacy to decide; nothing here is implemented.

## LP-5.8 Evidence already produced
W7-E5 renders (LP-5.3); `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` section 3 (code references, E4, E10); tests: render input carries no patient name, AUTH-07/DATA-14 audit tests (`clinical/tests/test_closure_data14_audit_details_bounds.py`, 16 tests). **Not available:** an approved format; a count of audit rows holding name/DOB on a hospital database; a written hospital policy on identifiers.

## LP-5.9 Rollback
Not applicable until something is implemented. If an identifier were later approved, built and enabled, the rollback is "do not enable it"; **reports already finalised keep what they printed** (immutable).

## LP-5.10 Approval block (blank; both roles must sign)
| Field | Clinical owner | Legal/Privacy officer |
|---|---|---|
| Name and role (own hand) | | |
| Date | | |
| Decision (3A-3I / other); printed label; where printed (JSON, full, short, LIMS) | | |
| Audit-log treatment: new rows; **existing rows** | | |
| DOB and initials treatment | | |
| Local unlinked path (3G / 3H / 3I / other) and the unsalted `patient_meta_sha256` (3J) | | |
| Conditions | | |

---

# LP-6. Legal holds (D-07 workflow) and deletion requirements

## LP-6.1 The decision asked
Whether the legal-hold workflow as built is the one the hospital wants, who holds the `Legal and Privacy` role, what a hold must reference, how holds interact with erasure and retention, and what a "deletion requirement" means for a held report.

## LP-6.2 Who decides
Hospital Legal/Privacy, with the hospital designating role holders (an Administrator grants the role through the existing role assignment).

## LP-6.3 The workflow as built (code facts, `clinical/data_access.py`: `place_legal_hold`, `request_legal_hold_release`, `review_legal_hold_release`; migration 0020; function names are cited because `data_access.py` is edited concurrently and line numbers move)
* **Who places:** a person holding the new `Legal and Privacy` role; **reason and scope mandatory**, matter **reference optional**; actor and time recorded. **Scope is one report** (and so its three final artefacts); a patient-wide hold is one hold per report sharing a reference.
* **Who releases:** two steps by **two different `Legal and Privacy` people**: one requests with a reason; a different one authorises or declines with their own reason. The database guard trigger refuses the same person, a person without the role, a missing request and an out-of-order event. A decline leaves the hold in force.
* **Audit:** an append-only `report_legal_hold_events` table (status derived, never stored); every event audited (`legal_hold_release_requested`, `legal_hold_release_reviewed`, placement). The application role has `SELECT, INSERT` only; the database owner can alter it (W7-E4 applies to any grant-protected table).
* **Effects while in force:** retention will not tombstone the report; the store's legal-hold flag is set on all three object versions (and on objects created after the hold at finalise); cleared only when the last hold on the report is released. A hold blocks permanent deletion of the version in both lock modes (documented, not observed).
* **Not covered by a hold:** the PostgreSQL rows other than the report's retention eligibility (patients, consents, audit rows) are **not** frozen by it (no mechanism deletes them anyway); backups; logs.
* **Operational pitfall (derived from the code):** a hold needs **two distinct** `Legal and Privacy` holders to be released. With one role holder, a hold can be placed but never released.

## LP-6.4 Interaction with erasure and retention (technical)
* Erasure request on a **held** report: nothing the application offers can proceed (it offers nothing); under 4D/4C a hold must be a hard refusal that is recorded (a "request deferred" event), not silently skipped.
* A hold **suspends purge** (tombstone) of the report but not of anything else; the retention clock (release + days) keeps running; lock extension does not depend on holds.
* A hold placed **after** an erasure/shredding would be meaningless: the order of operations (hold check first, in the same transaction as the destruction record) must be part of any erasure design.

## LP-6.5 Security and privacy implications
The hold control is only as strong as who holds the role and the separation of the two people; the store-side hold flag is placed by a separate principal from the service in the intended deployment (`MIGRATION_0014_0017_DBA_RUNBOOK.md` 7b). A hold with a vague scope keeps patient content longer than needed; a missing hold leaves a report exposed to the retention mechanism.

## LP-6.6 Options
6A Confirm the workflow as built, designate at least two role holders, define the matter-reference format. 6B Change the release rule (for example a single approver, or a named senior role): new work. 6C Add patient-wide holds (a hold that fans out over a patient's reports): new work. 6D Add a "deletion request" record that is checked against holds: part of LP-4 4D.

## LP-6.7 Engineering recommendation (ENGINEERING'S)
**6A**, and in particular designate **at least two** `Legal and Privacy` holders before go-live (otherwise no hold can be released). Engineering has read "release should require authorised review" as "a different authorised person must review"
(`RPT01_D07_OBJECT_STORAGE_DESIGN.md` section 11); Legal should confirm that reading. Do not add 6B/6C/6D before LP-4 is decided.

## LP-6.8 Evidence already produced
36 gate tests and the legal-hold tests (W7-E1, passed); `RPT01_D07_OBJECT_STORAGE_DESIGN.md` sections 6 and 11; migration 0020 and its rollback; `CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` 4.3 and 4.5 item 5. **Not available:** a designated role holder; Legal's confirmation of the workflow; a real-store hold run (flag mirroring is tested against the in-memory store only).

## LP-6.9 Rollback
Hold events are append-only; there is no undo of a placed hold except the two-person release. Rolling back migration 0020 drops the reference table only (dump it first); the store-side flags on objects remain until cleared by their separate principal.

## LP-6.10 Approval block (blank)
| Field | Legal/Privacy officer | Hospital (role-holder designation) |
|---|---|---|
| Name and role (own hand) | | |
| Date | | |
| Workflow confirmed as built (Y/N); reading of "different authorised person" confirmed (Y/N) | | |
| `Legal and Privacy` role holders designated (at least two) | | |
| Matter-reference format | | |
| Rule for an erasure request on a held report | | |
| Conditions | | |

---

## Consolidated list of what only Legal/Privacy can supply (the exact evidence checklist)
1. Written answers to the four questions of `RPT01_D07_LOCK_MODE_COMPARISON.md` section 3 (LP-1, LP-4).
2. A retention schedule per record class (LP-2.9), including patients, audit log, backups and logs.
3. A ceiling on holding never-released patient-derived content, and whether a retracted or cancelled report's artefact must be removable earlier (LP-3).
4. A written position on deletion requests per class, with the acknowledgement that the application cannot erase (LP-4.8).
5. A ruling on existing audit rows that hold names, DOB or portal e-mails (needs the DBA sizing run first, tracker DB-17).
6. Approval, with Clinical, of the patient-identifier format and of the local unlinked path's name/DOB/gender block (LP-5.10).
7. Designation of at least two `Legal and Privacy` role holders and confirmation of the hold workflow (LP-6.10).
8. A position on logs (who reads them, retention, whether record UUIDs in URL paths are personal data): tracker L-08.

## Cross-references
`APPROVAL_TRACKER.md` rows L-01..L-09, F-15, F-16, DB-14, DB-15, DB-17, I-01, I-05; `FINAL_RELEASE_READINESS_ASSESSMENT.md` B5, VF-15, VF-18; `B6_CLINICAL_DECISION_REGISTER.md` (CL-2, CL-4 for the same identifier and the unlinked path).
