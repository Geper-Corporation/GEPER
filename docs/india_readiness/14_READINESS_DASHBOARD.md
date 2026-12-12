# 14. Final acceptance report: India readiness (2026-12-08)

**Verdict: GEPER is NOT India-ready. It is not ready for a supervised clinical pilot and not ready for commercial launch.**
Engineering that can be done without outside parties is largely done and in review. Every launch-critical item that remains is held by
a laboratory partner, an independent clinical geneticist, counsel, the regulator, DBT or the founder. **The programme is not complete**:
see section 3 for engineering that is still incomplete. Nothing here claims NABL accreditation, ISO 15189 conformity, a CDSCO
classification or licence, clinical validation, complete ACMG/AMP support, DPDP compliance, GenomeIndia permission or any laboratory
partnership. A feature existing in software is never offered here as evidence of compliance.

**Update 2026-12-09:** privacy/security/device items are now separated in [doc 19](19_COMPLIANCE_MATRIX.md) (current vs future DPDP, implemented vs missing, legal decisions, external approvals), with the corrected timeline in [doc 20](20_LEGAL_TIMELINE_AND_DEADLINES.md). Verdict unchanged.

Status words: **ENG COMPLETE** · **ENG INCOMPLETE** · **EXTERNAL PERMISSION PENDING** · **CLINICAL VALIDATION PENDING** ·
**LEGAL/REGULATORY PENDING** · **PRODUCTION DEPLOYMENT PENDING**.

## 1. Repository and PR status (verified against GitHub, not earlier messages)

All PRs are drafts. None is merged and none may be merged until the items in section 3 and 13 close. Stack order: #60 → #61, #62, #63, #64, #65, #66.

| PR | Content | Clinical pytest (PostgreSQL) | ruff / mypy / pip-audit / kim / shared / geper / deployment | gitleaks |
|---|---|---|---|---|
| #60 | Audit docs 01–08 (base) | pass | pass | **fail** (finding F-A) |
| #61 | ACMG case-level evidence, slim-image fix | pass | pass | **fail** (F-A) |
| #62 | Indian dataset validator, source register (one clean commit `ebac974`) | pass (earlier run), re-run in progress | pass | **fail** (F-A) |
| #63 | Clinical validation framework | pass | pass | **fail** (F-A) |
| #64 | Programme docs 11–18 | pass | pass | **fail** (F-A) |
| #65 | DPDP Data Principal requests (one clean commit `ec73ef3`) | in progress | pass except geper in progress | **fail** (F-A) |
| #66 | Report-render gate | in progress | pass except geper in progress | **fail** (F-A) |
| #58 | Expansion branch (another workstream) | in progress on new head `bbc14d4` | in progress | in progress |

**Finding F-A** is one false positive: `9e775b3:.gitleaksignore:generic-api-key:61`, a comment on PR #58's branch that quotes the line
it allow-lists. CI scans every branch, so it turns every PR red. A full-history scan of a fresh clone (1211 commits, all branches) shows
it as the **only** finding. The earlier findings are gone: `b9c4a74` (removed by the approved rewrite of #62) and `c2dbf53` (my own
false positive, removed by the approved squash of #65; all DPDP work and tests preserved, tree identical). I asked #58's author to fix
F-A on that PR; I did not touch their branch and added no suppression. Evidence: PR comments on #58, #61, #62, #65, #66.

## 2. Engineering completion (ENG COMPLETE only where tests exist and CI/local runs passed)

| Item | Status | Evidence |
|---|---|---|
| Case-level ACMG evidence (PS2, PM6, PM3, BP2, PP1, BS4, BS2, BP5, PS4) behind a two-person-reviewed lab file | ENG COMPLETE; CLINICAL VALIDATION PENDING | #61, `geper/tests/test_case_level_acmg_evidence.py`, doc 02 |
| BP7 and PM4 corrections; population-priority defect F-1 | ENG COMPLETE | #60/#61, doc 02 |
| Indian dataset validator, source register, GI-DB gate | ENG COMPLETE; EXTERNAL PERMISSION PENDING | #62, doc 01 |
| Validation framework (statistics, empty criteria file, checklists) | ENG COMPLETE; CLINICAL VALIDATION PENDING | #63, doc 03, doc 09 |
| DPDP: s.11 summary, tracked requests with 90-day clock, withdrawal handling, breach runbook | ENG COMPLETE for what code can do; LEGAL/REGULATORY PENDING | #60, #65, docs 06, 10 |
| Report-render gate (database-backed: state, retraction, consent, amendments) | ENG COMPLETE | #66, 11 tests, doc 07 |
| Route, permission and migration regression tests | ENG COMPLETE | 43 census files run serially against a private PostgreSQL: DPDP branch 1307 passed, 10 failed, of which 6 are base environment failures (no password for the legacy `clinical_app` login) and 4 were real regressions that are fixed; gate branch 1286 passed, 8 failed (6 base + 2 real, fixed); CI clinical job passes on #60–#64 |
| Unified doctor/patient report wired to the release path | **ENG INCOMPLETE** | the module exists only on #58, no caller (doc 07 U-5, U-6); needs #58 merged or cherry-picked and a clinician to sign the patient wording |
| Re-run of the full 43-file set in one pass after the last two fixes | **ENG INCOMPLETE** | fixed files were re-run individually and pass; CI on #65 and #66 is the arbiter and is still running |
| Evo2 and every AI model | **CLINICAL VALIDATION PENDING** | doc 17: Evo2 never executed; others ran once on synthetic input; none validated |
| Checkpoint/resume behaviour; GRCh37 unhinted gene path; rsID route to ClinVar | **ENG INCOMPLETE (not verified)** | doc 17 §2 |

## 4. ACMG implementation matrix (all 28 criteria; from the code audit in doc 02, re-read at the current commit)

"Fully implemented to the published specification: **0 of 28**." No criterion is forced to fire; each fires only on its own evidence.

| Status | Count | Criteria |
|---|---|---|
| Partial (runs; proxy, default strength or subset of the spec) | 17 | PVS1, PS1, PS3, PM1, PM2, PM4, PM5, PP3, PP4, BA1, BS1, BS3, BP1, BP3, BP4, BP6, BP7 |
| Partial, laboratory-asserted (fires only from a two-person-reviewed case file) | 9 | PS2, PM6, PM3, BP2, PP1, BS4, BS2, BP5, PS4 |
| Never fires | 2 | PP2 (no constraint resource), PP5 (withheld by ClinGen SVI policy) |

Known specification gaps left **unchanged on purpose** because changing classification logic needs a clinical geneticist's sign-off, not
an engineer's: PM2 defaults to Moderate (SVI 2020 recommends Supporting); PP3/BP4 are not Pejaver-2022 calibrated; BS1 uses 0.01 for every
gene; BP6 is applied though SVI advises against it; combination uses the Tavtigian points scale, not the 2015 table. Owner: CLIN (C-1, C-4).

## 5. Indian datasets and GI-DB (doc 01, #62)

GI-DB reader exists and is **gated off** until DBT gives written permission for GEPER's commercial use (D-1): **EXTERNAL PERMISSION PENDING**.
Provenance, checksum and genome-build validation are implemented. gnomAD South Asian and 1000 Genomes SAS are used and are **not** treated
as representative Indian data. IndiGenomes is queried as an online service (`annotation/indigenomes.py`); its licence for commercial use is not established here.

## 6. Clinical validation (doc 03, #63)

Results obtained: **none.** No GIAB comparison, no precision run, no Indian cohort, no concordance study and no independent review has
occurred. The framework and an empty acceptance-criteria file exist; synthetic test data is kept apart from real clinical data. Required:
a laboratory partner (F-2), a laboratory director to set criteria, an independent clinical geneticist (C-1, C-2). **CLINICAL VALIDATION PENDING.**

## 7. DPDP matrix (docs 06, 10, 18; Rules in force: 1, 2, 17–21 since 13 Nov 2025; Rule 4 since 13 Nov 2026; Rules 3, 5–16, 22, 23 from 13 May 2027)

| Obligation | Engineering | Still needs |
|---|---|---|
| Consent records, purpose, withdrawal | IMPLEMENTED in code; withdrawal blocks release and portal view | Policy choice F-3; notice text L-3; version on each consent (G-6, PARTIAL) |
| Access to own data (s.11) | IMPLEMENTED (`/portal/me/data-summary`) | Counsel check of content |
| Grievance and requests (s.13, 90 days) | IMPLEMENTED (#65, migration 0027, 33 tests) | Named contact and SLA (F-4) |
| Correction and erasure | Requests tracked; **the act itself is not automated** | Counsel ruling on erasure vs NABL retention (L-1) |
| Retention, minors | Retention locks and legal holds exist | Age and exemption ruling (L-2) |
| Breach handling | Runbook, affected-person SQL (plans cleanly on the schema) | Decision owner, notice templates, drill (L-4) |
| Audit, roles, isolation | IMPLEMENTED, guard-tested | External penetration test (S-8) |
| Encryption, backups | **NOT STARTED / PARTIAL**, see section 9 | Production deployment |
| Cross-border | Lookups send variant coordinates only, no patient IDs (doc 16 addendum) | Counsel on whether that is a transfer |

## 8. Regulatory applicability matrix

See doc 18 (33 rows, each with source, binding-or-guidance, applicability, action and status). Key points, all **LEGAL/REGULATORY PENDING**:
CDSCO software guidance is final (CDSCO/MD/GD/MDSW/01/2026, known only from summaries); Class C for human genetic testing is plausible and not
established; the manufacturer and intended-use wording are founder decisions (F-1); NABL, ISO 15189, ISO 27001 and ISO 13485 are **not shown to be
mandatory** for the software and are expected through the lab partner or the CDSCO QMS; DISHA is a draft; CERT-In 6-hour reporting and 180-day in-India log
retention are in force. Several points could not be read at the primary source (CDSCO and Gazette pages were unreachable) and are marked UNVERIFIED.

## 9. India hosting readiness (docs 13, 16)

Nothing was migrated or changed. Today: API published on 127.0.0.1 only; non-root user, read-only filesystem, dropped capabilities, Docker
secrets, healthchecks, `pip-audit` in CI (**PARTIAL**). **Not present:** TLS termination (the deployment guide says nothing terminates TLS), scheduled
or encrypted backups with a tested restore, an image vulnerability scan, monitoring and alerting, a database `sslmode` setting, key management,
an India region. No blanket health-data localisation rule was found in the primary sources that could be read; counsel to confirm (doc 16).
**PRODUCTION DEPLOYMENT PENDING; ENG INCOMPLETE for TLS, backups, scanning, monitoring.**

## 10. Doctor and patient reports (doc 17)

Core engine: results JSON, full clinician report, short PDF, with draft banners. Platform: the patient portal serves only released, non-withdrawn,
consented reports; #66 adds the single gate. The separate doctor/patient builder is on #58 only and is not connected: **ENG INCOMPLETE**. Patient wording is not
clinician-reviewed.

## 11. Laboratory partnership shortlist (doc 15)

11 candidates researched from public sources; **no contact made, no partnership exists, willingness unknown for all**. NABL scope covering NGS was
**not confirmed for any**. MedGenome and Strand are likely competitors. An outreach email is drafted and **not sent**. EXTERNAL PERMISSION PENDING.

## 12. Security and CI results

Full-history gitleaks: 1 finding (F-A) across 1211 commits and all branches. CI on #60–#64: clinical PostgreSQL, ruff, mypy, pip-audit, kim_pipeline, shared, geper
and deployment build all pass. Pre-existing failures in the local private database (not regressions): tests that log in as the retired `clinical_app` role
(no password in the private database; they run in CI), plus `geper/tests/test_c3_grch37_full_engine.py` and `test_negative_result_subprocess.py`, whose subprocess cannot start in this container.
No test was skipped, disabled or weakened. Not run: an external penetration test, a capacity test, an image vulnerability scan.

## 13. Remaining approvals and dependencies

Detailed with owners in doc 12 (40 items, 0 closed) and doc 13 (41 items: 5 implemented, 19 partial, 3 blocked, 14 not started).

* **External permission:** DBT permission for GenomeIndia (D-1); laboratory partner and hospital (F-2); IndiGenomes commercial-use terms.
* **Independent clinical validation:** GIAB accuracy, precision, negatives, installation verification, Indian cohort, EQA; clinical-geneticist review of the classification logic and the case-evidence functions; clinician sign-off of patient wording.
* **Legal/regulatory:** CDSCO classification and route; erasure vs retention; minors; consent notice; breach chain; processor contracts; cross-border position.

## 14. Known limitations and risks

* ACMG: zero criteria fully to specification; Moderate PM2 can inflate pathogenic totals relative to SVI 2020.
* No model validated; Evo2 untested; regulatory-effect scores are uncalibrated.
* South Asian reference data is not Indian population data.
* No TLS, backups, scanning or monitoring in the shipped deployment.
* Research documents 15, 16 and 18 were produced from public sources by delegated research; unverified items are marked in them and must be confirmed by counsel or the organisation concerned.

## 15. Final launch-readiness verdict

**NOT READY** for a supervised pilot or for commercial launch. The shortest honest path: appoint a laboratory partner and an independent clinical geneticist; fix the intended use; obtain regulatory and DPDP counsel's rulings; stand up TLS, encrypted backups with a tested restore, scanning and monitoring in an India region; run the validation; then re-assess.

## Founder decision list (only decisions that need you)

1. **F-A:** nothing needed from you beyond making sure #58's author fixes the `.gitleaksignore` comment (or approving a narrowly scoped allow-list entry for the one fingerprint).
2. **Intended use, legal manufacturer and claims** (F-1). Everything regulatory depends on it.
3. **Laboratory partner and pilot hospital** (F-2): approve outreach using doc 15 (nothing has been sent).
4. **Consent-withdrawal recording policy** (F-3) and **named grievance contact with response times** (F-4).
5. **Hosting region and provider** (F-5): approve a provider short-list from doc 16 before any migration.
6. **What to do with #58's unified report module** (F-6): merge it behind the render gate, or defer.
7. **QMS owner** (F-7) and **whether MFA is mandatory for every staff role** (F-8).
8. **Counsel**: authorise engagement of Indian regulatory and privacy counsel for the questions in docs 12 and 18.
