# 08. India commercial-readiness checklist

**Overall: NOT ready for commercial clinical use in India.** No accreditation, regulatory approval or clinical validation exists.

Status key: **Done** (in code, with tests or verified sources) · **Missing** (engineering or the business can do it; not yet done)
· **Blocked** (waiting on a decision or permission outside engineering) · **External approval** (only a third party can grant it;
none is held).

Owner key: **ENG** engineering · **LAB** accredited laboratory partner · **CLIN** independent clinical geneticist · **LEGAL**
legal/privacy counsel · **REG** regulatory counsel · **CDSCO** the regulator · **NABL** the accreditation body · **DBT** Department
of Biotechnology (GenomeIndia data owner) · **FOUNDER** business decisions.

## Population data (01)

| Item | Status | Owner |
|---|---|---|
| GI-DB provider: licence-gated, local file only, hash-checked, no network calls | Done | ENG |
| IndiGenomes stays disabled (no licence) | Done (test pins it) | ENG |
| Written DBT permission for commercial clinical use of GenomeIndia frequencies | **Blocked** | FOUNDER + LEGAL → DBT |
| Wire GI-DB into PM2/BA1/BS1 after permission | Missing (deliberately) | ENG, after DBT |
| Fix: a population priority could award PM2 or remove BA1/BS1 against gnomAD | Done (F-1, 5 tests) | ENG |

## ACMG/AMP (02)

| Item | Status | Owner |
|---|---|---|
| Audit of all 28 criteria: 0 implemented, 17 partial, 11 unavailable | Done | ENG |
| Remove "complete ACMG" wording; guard test against reintroducing it | Done | ENG |
| Six code/comment disagreements listed in 02 | Partly done in PR #61 (BP7, PM4 no longer trigger without evidence) | ENG |
| Review of the audit by a clinical geneticist | Missing | CLIN |

## Clinical validation (03)

| Item | Status | Owner |
|---|---|---|
| Programme V-1 to V-7 written | Done (plan only) | ENG |
| Laboratory partner signed | **Blocked** | FOUNDER |
| V-1 GIAB, V-2 precision, V-4 Indian cohort, V-5 EQA, V-6 negatives, V-7 software verification | Missing | LAB |
| V-3 classification concordance, blinded | Missing | CLIN |
| Concordance tooling and scripted V-7 checklist | Done in PR #63 (framework, criteria file empty by design, doc 09) | ENG |
| Validation report signed by laboratory director | **External approval** | LAB |

## CDSCO (04)

| Item | Status | Owner |
|---|---|---|
| Preliminary view: IVD software, likely Class C | Done (not a determination) | ENG |
| Intended use, legal manufacturer, claims | **Blocked** | FOUNDER |
| Counsel opinion and CDSCO classification query | Missing | REG |
| QMS (ISO 13485 / Fifth Schedule), IEC 62304 plan, ISO 14971 risk file | Missing | FOUNDER (QMS owner); ENG drafts |
| MD-12 test licence, MD-24 performance evaluation, MD-7/MD-9 or MD-28/MD-29 | **External approval** | CDSCO |

## NABL / ISO 15189 (05)

| Item | Status | Owner |
|---|---|---|
| Requirement-to-workflow map, NABL 112A text verified | Done | ENG |
| Miscitation "ISO 15189 7.4.1.5 c)" corrected (14 lines) | Done | ENG |
| Unverified ISO sub-clause citations checked against a licensed copy | Missing | LAB or QA consultant |
| Incidental-findings policy | Missing | LAB + CLIN; ENG enforces |
| Raw data (FASTQ/BAM) retention ≥ 5 years | Missing in GEPER (lab system) | LAB |
| Ruling on the age of a "minor" for retention | **Blocked** | LEGAL |
| Laboratory accreditation covering the GEPER-based test | **External approval** | NABL (applied for by LAB) |

## DPDP (06)

| Item | Status | Owner |
|---|---|---|
| G-1 record-time refusal after withdrawal, built as opt-in | Done (code); choice **Blocked** | FOUNDER + LEGAL |
| G-3 data-principal summary (s.11) | Done | ENG; LEGAL confirms content |
| G-2 patient-initiated withdrawal | Request tracked from the portal (DPDP requests PR); direct withdrawal **Blocked** on Legal reading | LEGAL → ENG |
| G-4 correction/erasure workflow vs retention | **Blocked** | LEGAL → ENG |
| G-5 grievance (≤ 90 days) | Tracking done (DPDP requests PR, database-enforced due date); named contact Missing | FOUNDER |
| G-6 versioned notice on each consent | Missing | LEGAL writes; ENG stores |
| G-7 breach runbook (72 h) | Technical runbook done (doc 10); decisions Missing | FOUNDER + LEGAL |
| G-9 processor contracts | Missing | LEGAL |
| G-10 children: confirm exemption | **Blocked** | LEGAL |

## Reporting (07)

| Item | Status | Owner |
|---|---|---|
| Clinical report, approval, release, amendment, retraction | Done (existing, tested) | ENG |
| Unified doctor/patient report integrated with release (U-1 to U-6) | Render gate done (U-1–U-4, platform side, report-gate PR); module merge **Blocked** on PR #58 decision | ENG; CLIN wording |

## Deployment

See doc 13 (41 items) and the dashboard (doc 14).

## Not claimed anywhere

NABL accreditation, ISO 15189 conformity, CDSCO licence or classification, clinical validation, complete ACMG/AMP support, DPDP
compliance, GenomeIndia data use permission.
