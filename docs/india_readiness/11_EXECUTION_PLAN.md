# 11. Prioritised engineering execution plan

**Goal:** move GEPER from its development state to a **supervised, clinically validated pilot** in one Indian hospital laboratory,
then to commercial launch. Nothing here claims that either has been reached.

Status key (used in every document of this workstream): **IMPLEMENTED** (in code or a verified document, with tests where code) ·
**PARTIAL** (some of it is built; the rest is listed) · **BLOCKED** (needs a decision, permission or data from outside
engineering) · **NOT STARTED**.

## 1. Work delivered as small, separately reviewable pull requests

Each PR is stacked on PR #60 (`claude/geper-india-readiness-39c07c`) and can be reviewed and merged on its own after #60.

| PR | Branch suffix | Phase | What it does | Status |
|---|---|---|---|---|
| #60 | (base) | all | India-readiness audit and documents 01–08; GI-DB licence gate; population-priority fix (F-1); DPDP s.11 data summary; opt-in record-time refusal after consent withdrawal | IMPLEMENTED; CI pending |
| #61 | `-acmg-case-evidence` | 1 ACMG | Case-level criteria PS2/PM6, PM3/BP2, PP1/BS4, BS2, BP5, PS4 from **laboratory-asserted, independently reviewed** evidence; unreviewed evidence is never scored; BP7 and PM4 no longer trigger without the evidence they need | IMPLEMENTED (engineering); clinical review **BLOCKED** on CLIN |
| #62 | `-population-data` | 2 Genomics | Dataset validator for any Indian frequency VCF (GRCh38 contigs, AF = AC/AN, sorting, indexing); manifest required before GI-DB loads; register of Indian population sources and their licence status | IMPLEMENTED; data use **BLOCKED** on DBT |
| #63 | `-validation` | 3 Validation | Executable validation framework: VCF concordance, Wilson intervals, Cohen's kappa, reproducibility, negatives; acceptance criteria file deliberately empty; post-installation verification checklist (doc 09) | IMPLEMENTED (tooling); evidence **BLOCKED** on LAB |
| next | `-dpdp-requests` | 4 DPDP | Tracked Data Principal requests (grievance, correction, erasure, consent withdrawal, nomination, access) with a 90-day database-enforced due date; breach runbook with the affected-person query (doc 10) | IMPLEMENTED (engineering part) |
| next | `-report-gate` | 7 Integration | One render gate for every report renderer, read from the database: state, retraction, consent, supersession; drafts only as marked drafts | IMPLEMENTED (platform side); unified module merge **BLOCKED** on PR #58 |
| next | `-programme` | 8 + all | This plan, the dependency tracker (12), the deployment checklist (13), the dashboard and blockers report (14) | IMPLEMENTED |

## 2. Priority order for what remains

Ranked by what stops a supervised pilot first. "Pilot-critical" means a pilot cannot start without it.

| # | Work | Phase | Owner | Pilot-critical | Status |
|---|---|---|---|---|---|
| 1 | Sign a laboratory partner (NABL-accredited or applying) and agree the pilot protocol | 3, 5 | FOUNDER | Yes | BLOCKED |
| 2 | Fix intended use, legal manufacturer and claims; obtain regulatory counsel's opinion on CDSCO class and whether a test licence (MD-12) is needed for the pilot | 6 | FOUNDER + REG | Yes | BLOCKED |
| 3 | Run V-1 (GIAB accuracy), V-2 (precision), V-6 (negatives), V-7 (installation verification) with the partner, through the framework in PR #63; set acceptance criteria first | 3 | LAB; ENG supports | Yes | BLOCKED on #1 |
| 4 | Independent clinical geneticist reviews the ACMG audit (doc 02) and the case-evidence rules (PR #61); V-3 blinded concordance | 1, 3 | CLIN | Yes | BLOCKED |
| 5 | HTTPS reverse proxy, automated encrypted backups with a tested restore, image vulnerability scan, hashed lock files | 8 | ENG + hospital IT | Yes | NOT STARTED (documented as missing in `docs/CLINICAL_DEPLOYMENT.md`) |
| 6 | Make the retention purge operable (policy, authorisation, scheduled audited run) | 4, 5 | ENG after LEGAL | Yes | BLOCKED on LEGAL (minor age, retention vs erasure) |
| 7 | Store the consent-notice version on each consent (DPDP G-6) | 4 | ENG after LEGAL writes the notice | Yes | BLOCKED on LEGAL |
| 8 | Merge the unified report module behind the render gate (U-5, U-6), or drop it for the pilot and use the existing signed report | 7 | ENG; CLIN wording | No (the existing report suffices) | BLOCKED on PR #58 decision |
| 9 | ISO 15189 sub-clause citations checked against a licensed copy; SOPs and incidental-findings policy | 5 | LAB / QA consultant | Yes | NOT STARTED |
| 10 | Patient-performed consent withdrawal (beyond the tracked request) | 4 | ENG after LEGAL | No | BLOCKED |
| 11 | GenomeIndia frequencies wired into PM2/BA1/BS1 | 2 | ENG after DBT permission | No (gnomAD SAS and 1000 Genomes SAS are in use) | BLOCKED |
| 12 | QMS (ISO 13485 / MDR Fifth Schedule), IEC 62304 software lifecycle, ISO 14971 risk file | 6 | FOUNDER (QMS owner); ENG drafts | For commercial launch | NOT STARTED |
| 13 | V-4 Indian cohort, V-5 EQA participation | 3 | LAB | For commercial launch | BLOCKED on #1 |
| 14 | Capacity measurement and a multi-worker profile | 8 | ENG | For commercial launch | NOT STARTED |

## 3. Rules this plan keeps

* No criterion is forced to trigger; unsupported evidence stays not evaluated (doc 02).
* No dataset is used without written permission (doc 01, PR #62).
* No acceptance criterion is invented by engineering; the criteria file is empty until the laboratory director sets it (PR #63).
* Reports stay drafts until a qualified human approves them; the existing two-person approval and release path is the only way a
  report reaches a patient (doc 07, render gate).
* Nothing is described as accredited, approved, validated or compliant.
