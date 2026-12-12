# GEPER QA — Bug Report

Severity scale: **High** = patient-safety / data-breach risk · **Medium** = data-quality or integrity gap, workaround exists · **Low** = hardening / observation.
All items were reproduced in this cycle on commit `29eac0c` (branch base) in a disposable environment (Python 3.12/3.13, PostgreSQL 16, CPU only). **No High-severity defect was found.**

| ID | Severity | Area | Title | Status |
|---|---|---|---|---|
| QA-BUG-001 | Medium | 03 Patient | Date of birth in the future is accepted | **Fixed** — `create_patient` refuses a date after today (UTC clock, no tolerance) or more than 150 years back (HTTP 400); regression `clinical/tests/test_qa_bug_001_date_of_birth_bounds.py`, QA probe now a normal test |
| QA-BUG-002 | Medium | 03 Patient / 09 DB | No duplicate-patient detection | **Fixed** (uncommitted, awaiting review, migration 0036): detection by normalised name + DOB + sex inside the organisation, audited clinician decision; never auto-merged, never hard-blocked |
| QA-FINDING-003 (tracked as QA-BUG-003) | Medium–Low | 02 Security / 11 Audit | `audit_log` is not tamper-proof against the table owner | **PARTIALLY FIXED** — migration 0028 triggers + signed external anchoring built and tested; **not closed**: no real immutable store, signing key, or DBA/security review yet (`docs/AUDIT_LOG_INTEGRITY.md` §7) |
| QA-BUG-010 | Medium | 05 QC / 08 Review | A failed-QC sample can be flipped back to passed with one plain call | **Fixed** (uncommitted, awaiting review): failed is final; two-person reasoned correction |
| QA-BUG-005 | Medium | 04 Pipeline | Protected C3 full-engine tests error (17) — fixture feeds sites-only VCF, sign-off refuses | **Fixed** (uncommitted, awaiting review): the protected fixture was corrected with the owner's approval; the RPT-10 sign-off gate is unchanged — see below |
| QA-OBS-004 | Low | 11 Audit | Data-change audit rows have no source IP | **Fixed** (uncommitted, awaiting review, migration 0034): trusted-proxy-aware client address and a sanitised User-Agent on every request-driven audit row |
| QA-OBS-006 | Low | 10 Performance | Login p50 ≈ 1.6 s with 10 simultaneous logins on 4 vCPU | **Investigated and benchmarked — root cause is CPU, by design; bcrypt cost 12 preserved, no code change**; repeatable benchmark `qa/clinical_api/test_qa_obs_006_login_benchmark.py` |
| QA-OBS-007 | Low–Medium | 10 Performance | `VCFParser.parse()` holds all records in RAM (≈ 0.54 KB/record) | **Fixed** (uncommitted, awaiting review): per-record memory cut ≈ 37 % AND the orchestrator now streams the VCF in bounded chunks (100,000 records: 66 MB → 0.7 MB peak) |
| QA-OBS-009 | Low | 06 Interpretation | Unrecognised ACMG class string is treated as *non*-reportable | **Fixed** — only exact `Benign` / `Likely Benign` are left out of the reportable count; regression `geper/tests/test_qa_obs_009_unknown_acmg_class_is_reportable.py` |
| QA-ENV-008 | Info | Setup | Fresh checkout needs `pip install -e .` or two Kim subprocess tests fail with `No module named 'shared'` | **Fixed** (uncommitted, awaiting review): quick-start step + a clear dependency pre-flight in the Kim CLI |

---

## QA-BUG-001 · Future date of birth accepted  *(Medium)*
**Where:** `POST /clinic/patients` → `DataAccess.create_patient` (`clinical/data_access.py`, ~line 7105: only `date.fromisoformat` is checked).
**Steps to reproduce**
1. Log in as an account holding role `Orderer` (cookie `clinical_session`).
2. `POST /clinic/patients` with `{"name":"Future","dob":"2999-01-01","sex":"F"}`.
**Expected:** `422` (DOB cannot be after today; ideally also an upper age sanity bound).
**Actual:** `201 {"patient_id": "…"}`; the row is stored.
**Impact:** wrong age-dependent logic, impossible patient on a clinical report.
**Status: FIXED.** `DataAccess.create_patient` now refuses a date of birth later than today (UTC, the injected clock; no tolerance) or more than `PATIENT_MAX_AGE_YEARS` (150) years back (exact to the day; the longest verified human lifespan is 122 years), as a `ValueError` the endpoint returns as 400. **Test:** `qa/clinical_api/test_qa_api_probe.py::test_future_date_of_birth_is_rejected` (the `xfail` marker is removed) and `clinical/tests/test_qa_bug_001_date_of_birth_bounds.py`. **Known boundary, UNRESOLVED PRODUCT ISSUE (see `docs/review/OPEN_PRODUCT_ISSUE_DOB_TIMEZONE_INDIA.md`), a decision for the product owner and NOT changed here:** the service has no organisation timezone, so a baby born in the first 5.5 hours of a local day in India is refused until UTC reaches that date (pinned by `test_KNOWN_BOUNDARY_…`).

## QA-BUG-002 · Duplicate patient records  *(Medium)*
**Steps:** as an Orderer, `POST /clinic/patients` twice with `{"name":"Asha Rao","dob":"1990-05-04","sex":"F"}`.
**Expected:** `409` (or a warning that requires an explicit, audited "register anyway").
**Actual:** two `201` responses, two distinct `patient_id`s; the DB has no unique/partial index to prevent it.
**Impact:** split clinical history, results attached to the wrong twin record, consent bound to one of two records.
**Test:** `test_duplicate_patient_is_detected` (`xfail strict`). Needs a product decision on the matching rule (exact vs. fuzzy; no MRN field exists).

**Status — FIXED (migration 0036, awaiting review).**

**Concurrent registrations (follow-up).** Two requests registering the same person at the same moment could both pass the check and both insert. `create_patient` now takes a transaction-scoped advisory lock keyed on (organisation, normalised name, date of birth, sex) before reading candidates, so the second request waits for the first to commit and then re-checks (409, or an audited reasoned decision). There is still NO unique constraint: a clinician's "register anyway" stays possible. Evidence: `TestConcurrentRegistrations` in `clinical/tests/test_qa_bug_002_duplicate_patient_decision.py` (lock holds a registration until released; an unrelated person does not wait; 6 rounds of two threads racing the same identity give exactly one patient and one conflict; two racing reasoned decisions both succeed; no unique index on the identity). Negative control: with the lock statement replaced by a no-op, 3 of those tests fail (both inserts succeed).
- Matching rule (approved): **normalised name + date of birth + sex, inside the caller's own organisation**. Normalisation is NFKC, case-folded, punctuation removed, whitespace collapsed. Accents and word order are *not* normalised (fuzzy matching is out of scope); disabled patients are not candidates. No MRN or other identifier was introduced.
- `POST /clinic/patients` on a match answers **409**, writes nothing and lists only that organisation's candidates. The registering clinician (Orderer) must then decide, with a reason: `POST /clinic/patients/duplicate-registration` ("this is a different person", creates the patient) or `POST /clinic/patients/duplicate-resolution` ("this is the person already registered", creates nothing). Each decision is stored in the append-only `patient_duplicate_decisions` table and audited (`patient_created` with `duplicate_decision`, or `patient_duplicate_resolved`). Nothing is merged automatically and a genuine duplicate-looking registration is never refused for good.
- Known limit: two registrations racing at the same instant can both pass the check (no unique index, by design, because legitimate duplicates must remain possible).
- The strict `xfail` was replaced by `qa/clinical_api/test_qa_api_probe.py::test_duplicate_patient_is_detected` (now a passing test) and `clinical/tests/test_qa_bug_002_duplicate_patient_decision.py` (39 tests, including a tenant-isolation negative case).

## QA-FINDING-003 · Audit log can be rewritten by the table owner  *(Medium–Low)*
**Steps:** connect as the schema owner / superuser; `UPDATE audit_log SET action='tampered' WHERE org_id=…;` then `DELETE FROM audit_log WHERE org_id=…;`.
**Expected:** both refused (immutability trigger / hash chain).
**Actual:** both succeed. The five application roles (`clinical_web`, `_worker`, `_auth`, `_app`, `_retention`) are correctly denied UPDATE/DELETE/TRUNCATE — protection is grants-only (`TRIGGERS: []` on `audit_log`).
**Impact:** a DBA or a compromised owner credential can erase evidence of access to genetic data.
**Suggested fix:** `BEFORE UPDATE OR DELETE OR TRUNCATE` trigger that raises for everyone; optional per-row hash chain; ship rows to WORM storage.
**Test:** `test_audit_log_is_tamper_proof_even_for_the_owner` (now a normal test: the trigger refuses the owner's ordinary UPDATE/DELETE). **Status: PARTIALLY FIXED.** A superuser can still disable the trigger; that is *detected* by `clinical/audit_anchor*.py` against external signed anchors, which exist only as tested code (`docs/AUDIT_LOG_INTEGRITY.md`).

## QA-BUG-005 · Protected C3 full-engine tests fail  *(Medium; carried)*
**Steps:** py3.12 venv with CPU torch; `cd geper && pytest -c pytest.ini tests/test_c3_grch37_full_engine.py`.
**Actual:** 17 errors at fixture setup. The real engine finishes (`Successful predictions: 4`, `Failed: 0`) then `signoff.approve()` raises `SignoffError … (sample_identity_missing)` because `geper/tests/c3_grch37_full_engine_driver.py:135` supplies a VCF with no sample column.
**Why it matters:** this is the repo's only real-engine, end-to-end, sign-off-included gate; it is red, so CI cannot be green and the happy path is unproven in CI. The sign-off guard itself is correct.
**Fix options (owner decision, files are protected):** add a sample column to the driver's VCF, or define the rule for sites-only inputs. Already recorded in `docs/review/INFRASTRUCTURE_VERIFICATION_REPORT.md` §6.1.
**Status — FIXED (uncommitted, awaiting review; the owner explicitly approved correcting the protected fixture).** *Why it was first left unchanged:* the driver is byte-pinned (SHA-256 in `test_c3_ci_exclusion_guard.py` and `api/tests/test_c3_grch37_full_engine_platform_identity.py`) and the founder's B1 decision (2026-11-29) protected it, so editing it without authorisation would have changed protected coverage; the replacement harness covered the same ground meanwhile. *What was done once approved:* (1) `geper/tests/c3_grch37_full_engine_driver.py` now writes a VCF with `FORMAT` and exactly one platform-shaped sample column (`C3_SAMPLE_ID`, the D-02 shape), so the engine records `vcf_samples == [<uuid>]` and the **production, unchanged** `signoff.approve` signs it; nothing is patched or bypassed. (2) One assertion in the protected test (`test_sign_off_content_hash_and_determinism`) pinned content-hash version 2, which only a sites-only document has; a document that names a sample is version 3 (the value the replacement harness already asserted, difference D1), so it now says 3. (3) The two SHA pins were re-pinned and the exclusion guard rewritten to the new state (no `--deselect`, the 18 `--deselect` lines and `c3_ci_deselected_ids.txt` removed from the CI job, the tracking document closed). (4) The replacement harness is kept and still proves a sites-only VCF is refused (`--sites-only`), so the gate's refusal remains tested. **Evidence (real CPU torch, Python 3.12):** the protected module `tests/test_c3_grch37_full_engine.py` 49 passed (was 32 passed, 17 errors) with 175 subtests; `test_c3_ci_exclusion_guard.py`, `test_b1_rpt10_gate_characterisation.py` and `test_b1_rpt10_platform_identity_regression.py` pass; the full GEPER suite has no C3 errors (previously 17).

## QA-OBS-004 · No source IP on data-change audit rows  *(Low)*
`patient_created` has `ip_address = NULL`; `login_succeeded` has the IP. Decide whether traceability requirements need the IP (and user agent) on every row.

**Status — FIXED (migration 0034, awaiting review).** Every audit row written while serving an HTTP request now carries the client address (the existing trusted-proxy-aware resolution: `X-Forwarded-For` is honoured only from a peer listed in `CLINICAL_TRUSTED_PROXIES`, so a caller cannot choose the address it is attributed to) and a sanitised, 256-character-bounded User-Agent (new nullable `audit_log.user_agent`). A non-address peer is stored as NULL, never as a 500. The tamper-evidence digest covers the new column in a backward-compatible way (`geper-audit-row/2` only for rows that carry a user agent; every older row hashes exactly as before) and the independent verifier agrees with the SQL function. **Privacy:** address and User-Agent are personal data held only in the append-only audit log; the audit-retention period is still undecided and the rollback refuses while any row carries a user agent. Regression: `clinical/tests/test_qa_obs_004_client_context_on_audit_rows.py` (27 tests).

## QA-OBS-006 · Login latency under concurrency  *(Low)*
10 simultaneous logins on 4 vCPU: p50 1.2–1.6 s, max ≤ 1.7 s (bcrypt + TOTP). Size workers accordingly or move hashing off the event loop's critical path (the repo already runs handlers off-loop — `test_idn08_handlers_run_off_the_event_loop`).

**Status — INVESTIGATED; no bcrypt or code change.** Root cause is CPU, not a lock, thread pool or gate: bcrypt at the preserved cost 12 is ≈ 275 ms of CPU per verification, and a login **without** `org_id` performs exactly three verifications on purpose (`LOGIN_RESOLUTION_BUDGET = 3`, a timing-equalisation security control) ≈ 0.83 s CPU per login; with `org_id` it performs one. Ten org-less logins therefore need ≈ 8 CPU-seconds, which on 4 cores gives the observed p50 ≈ 1.6 s. Connection gates already exist (`CLINICAL_MAX_AUTH_CONNECTIONS` default 16, `CLINICAL_MAX_WEB_CONNECTIONS` 32). Guidance: clients should send `org_id` (3× cheaper); size worker count to the cores; keep `CLINICAL_MAX_AUTH_CONNECTIONS` at or above the expected login burst. Parallelising the three verifications was considered and **not** done (security-sensitive, and no throughput gain under load). Regression: `qa/clinical_api/test_qa_obs_006_login_concurrency.py` (pins cost 12, the 3-vs-1 verification count, a burst bound and the gate default).

**Benchmark (repeatable; bcrypt cost 12 verified on the stored hashes; 4 vCPU, real app, real PostgreSQL, 3 repeats per burst, each login from its own address):** `python -m pytest qa/clinical_api/test_qa_obs_006_login_benchmark.py -s` (knobs `QA_LOGIN_BENCH_BURSTS`, `QA_LOGIN_BENCH_REPEATS`, `QA_LOGIN_BENCH_OUT`).

| Login shape | single | burst 4 p50 / p95 | burst 8 p50 / p95 | burst 10 p50 / p95 | burst 16 p50 / p95 |
|---|---|---|---|---|---|
| organisation-scoped (1 bcrypt verification) | 265 ms | 281 / 292 ms | 499 / 557 ms | 633 / 678 ms | 966 / 1,030 ms |
| organisation-less (3 verifications, by design) | 727 ms | 732 / 776 ms | 1,450 / 1,500 ms | 1,771 / 1,870 ms | 2,953 / 3,016 ms |

Every login in every burst returned 204 (no 429/503 from a gate or the throttle). Wall time tracks `ceil(burst / cores) × single-login time` (e.g. 16 org-less logins: 3,020 ms vs 2,908 ms expected), so nothing serialises the work: the latency is the CPU cost of bcrypt 12, and the original finding (10 simultaneous org-less logins, p50 1.2–1.6 s) is reproduced (1.77 s on this runner). Latency is bought down with cores, or by having clients send the organisation id (1 verification instead of 3); the work factor and the 3-verification equalisation are security controls and were not touched.

## QA-OBS-007 · VCF parser memory  *(Low–Medium)*
1 M records → 540 MB peak; 5 M-record genome VCF ≈ 2.7 GB. Use the streaming `iter_variants()` in the orchestrator or document the RAM requirement.

**Status — FIXED (uncommitted, awaiting review).** Two parts. (1) `Variant` uses `__slots__` and interned strings: ≈ 1,287 → ≈ 805 bytes per record. (2) `GeperPipeline.run()` no longer does `list(parser.iter_variants())`: it makes one scan keeping only the record count and the set of chromosome names (for the assembly preflight), then re-reads the file in chunks of `GEPER_VCF_CHUNK_SIZE` (default 500) for the Ensembl/BLAST/MMSplice batch prefetches and for the per-variant work, so at most one chunk of `Variant` records exists at a time; resume keys are streamed the same way. Measured with `tracemalloc` over 100,000 records: whole-list parse 66.0 MB peak, chunked walk 0.69 MB. **Limit, stated plainly:** the INPUT is bounded; the output document still accumulates one result per analysed variant (that is the report, not the input), and the file is read three times (scan, prefetch, processing) in exchange. Regression: `geper/tests/test_qa_obs_007_streaming_orchestration.py` (11 tests: live-`Variant` count never above the chunk size through the real `run()`, chunk sizes, order, `--max-variants`, preflight sees every chromosome, empty/malformed VCF, resume, memory ratio) and `test_qa_obs_007_vcf_parser_memory.py` (4).

## QA-OBS-009 · Unknown ACMG class is non-reportable  *(Low)*
`reportable_variant_count` was fail-safe for `None` but counted an unexpected string such as `"garbage"` (or `"pathogenic"`, `"VUS"`) as *not* reportable. **FIXED:** only an exact `Benign` / `Likely Benign` is left out; anything else is reportable. Regression: `geper/tests/test_qa_obs_009_unknown_acmg_class_is_reportable.py`.

## QA-ENV-008 · `pip install -e .` missing from the quick-start  *(Info)*
`kim_pipeline/tests/test_offline_mode_and_vep_wiring.py` and `test_vcf_full_pipeline_wiring.py` spawn `main.py`, which imports `shared`. They pass after `pip install -e .` (verified: 25 passed).

**Status — FIXED.** `docs/TEST_ENVIRONMENT.md` and `docs/qa/README.md` now say `pip install -e .` is the required first step, and the Kim CLI checks for the `shared` package at start-up and exits with code 2 and the exact command instead of a traceback. Regression: `kim_pipeline/tests/test_qa_env_008_shared_package_preflight.py`.

## QA-BUG-010 · Failed QC can be silently reversed  *(Medium)*
**Found by:** the end-to-end clinical workflow test `qa/clinical_api/test_qa_e2e_workflow.py` (catalogue → patient → consent → order → place → sample → QC, over HTTP on the real app and a real PostgreSQL).
**Steps:** as a Lab technician, `POST /lab/samples/{id}/qc` with `{"qc_status":"passed"}`; then `{"qc_status":"failed","qc_reason":"re-check"}`; then `{"qc_status":"passed"}` again.
**Expected:** a recorded *failed* verdict is final, or can only be changed by a different person / with a reason and a second approval.
**Actual:** all three calls return `204`; the sample ends as `passed`. `record_qc` (`clinical/data_access.py` ~line 7735) is a plain `UPDATE samples SET qc_status = …`. Each change is audited (3 audit rows), but nothing prevents or flags the reversal and no reason is required to go failed → passed.
**Impact:** "failed QC cannot proceed" is only as strong as the one technician who recorded it.
**Suggested fix:** make a failed verdict terminal (new sample / documented override by a second role), or require `qc_reason` plus a second person for failed → passed.

**Status — FIXED (migration 0035, awaiting review).**
- `record_qc` now refuses to change a sample whose verdict is `failed` (`409`; a database trigger refuses the same UPDATE even for a direct SQL session). `passed → failed` stays allowed (the conservative direction).
- The only route from failed to passed is a **correction**: a Lab technician files a reasoned request (`POST /lab/samples/{id}/qc-corrections`), and a **different** user holding **Approver** — who is also not the person who recorded the failure — approves or rejects it with a reason (`POST /lab/qc-corrections/{id}/decision`). The database enforces the two-person rule independently of the application.
- The original failed verdict (status, reason, author, time) is frozen in the request row, never overwritten; request and decision are audited as separate events (`qc_correction_requested`, `qc_correction_decided`). Rejection changes nothing. One open request per sample.
- **Decision for the owner:** *Approver* is used as the second-approval role because it is the existing clinical sign-off role; if a different role (for example a dedicated QC supervisor) is wanted, it is one constant (`QC_CORRECTION_REVIEWER_ROLE`).
- Regression: `clinical/tests/test_qa_bug_010_failed_qc_is_final.py` (25 tests), `qa/clinical_api/test_qa_e2e_workflow.py` (now asserts the flip is refused).
