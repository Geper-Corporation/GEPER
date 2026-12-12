# India readiness workstream

A workstream that runs **in parallel with** the six genomic engines. It does not change their scope or block their development.
It reuses existing modules (consent predicate, audit decorators, retention, portal, gnomAD population priority, ACMG rules) rather
than adding parallel ones.

**Nothing here claims accreditation, regulatory approval, clinical validation, complete ACMG/AMP support or DPDP compliance.**

| # | Document | Outcome |
|---|---|---|
| 01 | [GenomeIndia (GI-DB) integration](01_GENOME_INDIA_GI_DB.md) | Licence-gated local provider built; use **blocked** on DBT written permission. IndiGenomes stays off |
| 02 | [ACMG/AMP criteria audit](02_ACMG_CRITERIA_AUDIT.md) | 0 implemented, 17 partial, 11 unavailable; population-priority defect fixed. With PR #61: 9 more evaluable from reviewed lab evidence, 2 unavailable |
| 03 | [Clinical validation programme](03_CLINICAL_VALIDATION_PROGRAMME.md) | Studies V-1 to V-7 planned; none run |
| 04 | [CDSCO MDSW assessment](04_CDSCO_MDSW_ASSESSMENT.md) | Likely IVD Class C; needs counsel and CDSCO |
| 05 | [NABL 112A / ISO 15189 mapping](05_NABL_ISO15189_MAPPING.md) | Map and citation register; one miscitation corrected |
| 06 | [DPDP gap closure](06_DPDP_GAP_CLOSURE.md) | Data-principal summary built; record-time withdrawal option built; rest owned by Legal |
| 07 | [Unified report integration](07_UNIFIED_REPORT_INTEGRATION_VERIFICATION.md) | Not integrated; six gaps |
| 08 | [Commercial-readiness checklist](08_COMMERCIAL_READINESS_CHECKLIST.md) | Done / missing / blocked / external approval, with owners |
| 09 | [Post-installation verification](09_POST_INSTALLATION_VERIFICATION.md) | 12-step V-7 checklist (in PR #63) |
| 10 | [Breach response runbook](10_BREACH_RESPONSE_RUNBOOK.md) | Affected-person query; decisions left to Legal (in the DPDP requests PR) |
| 11 | [Execution plan](11_EXECUTION_PLAN.md) | The stacked PRs and the ranked remaining work |
| 12 | [External dependency tracker](12_EXTERNAL_DEPENDENCY_TRACKER.md) | 40 items held by people outside engineering; none closed |
| 13 | [Deployment readiness checklist](13_DEPLOYMENT_READINESS_CHECKLIST.md) | Security, infrastructure, backups, access, audit, monitoring, incidents, onboarding |
| 14 | [Final acceptance report](14_READINESS_DASHBOARD.md) | Not ready for a supervised pilot or launch; what stops each; founder decision list |
| 15 | [Lab partner shortlist](15_LAB_PARTNER_SHORTLIST.md) | 11 candidates, evaluation matrix, outreach draft (not sent); unverified items marked |
| 16 | [India hosting plan](16_INDIA_HOSTING_PLAN.md) | Options, reference architecture, outbound-lookup review; nothing migrated |
| 17 | [Pipeline and model verification](17_PIPELINE_AND_MODEL_VERIFICATION.md) | No model validated; Evo2 never executed; report outputs |
| 18 | [Regulatory applicability matrix](18_REGULATORY_APPLICABILITY_MATRIX.md) | 33 requirements, sources, applicability; corrections to docs 04 and 06 |
| 19 | [Revised compliance matrix](19_COMPLIANCE_MATRIX.md) | Six lists: current, future DPDP, implemented, missing, legal decisions, external approvals; founder decisions |
| 20 | [Legal timeline and deadlines](20_LEGAL_TIMELINE_AND_DEADLINES.md) | DPDP commencement; CERT-In 6 h vs DPDP 72 h; the 90-day grievance check |
| 21 | [Privacy notice and consent templates](21_PRIVACY_NOTICE_AND_CONSENT_TEMPLATES.md) | DRAFT for Indian counsel; not for use |
| 22 | [Breach simulation record](22_BREACH_SIMULATION_RECORD.md) | Synthetic exercise executed; gaps found |
| 23 | [Fiduciary / processor model](23_FIDUCIARY_PROCESSOR_MODEL.md) | Proposal for counsel |
| 24 | [Operational verification](24_OPERATIONAL_VERIFICATION.md) | TLS, encryption, backups, restore, monitoring: nothing deployed, nothing verified |
| 25 | [Erasure vs retention](25_ERASURE_VS_RETENTION_ANALYSIS.md) | Analysis and options for counsel |
| 26 | [Minors and guardians](26_MINORS_AND_GUARDIANS_VERIFICATION.md) | Verified gap and proposed design |
| 27 | [CDSCO MDSW assessment](27_CDSCO_MDSW_ASSESSMENT.md) | Secondary-source assessment; supersedes doc 04 |
| 28 | [Security readiness](28_SECURITY_READINESS.md) | What was verified locally and what the operator must still show |
| 29 | [Engineering implementation](29_ENGINEERING_IMPLEMENTATION.md) | Guardian consent, per-kind deadlines, breach ledger (migrations 0029-0031) |

Owner legend: see 08 and 12. Status legend (IMPLEMENTED / PARTIAL / BLOCKED / NOT STARTED): see 11.

Documents 09 and 10 arrive with their pull requests (#63 and the DPDP requests PR); the links resolve once those are merged.
