# 12. External dependency tracker

Everything that engineering cannot finish alone. Each row names who must act, what they must produce, what it unblocks, and the
evidence that will close it. **None of these is closed today.**

Owner key: **FOUNDER** business decisions · **LAB** accredited laboratory partner · **CLIN** independent clinical geneticist ·
**LEGAL** legal/privacy counsel · **REG** regulatory counsel · **CDSCO** the regulator · **NABL** the accreditation body · **DBT**
Department of Biotechnology (GenomeIndia) · **HOSP** the pilot hospital (IT, data protection officer, clinicians).

## 1. Founder decisions

| ID | Decision | Unblocks | Evidence that closes it | Status |
|---|---|---|---|---|
| F-1 | Intended use statement, legal manufacturer, product claims | CDSCO assessment, validation scope, labelling | Signed intended-use document | BLOCKED |
| F-2 | Laboratory partner and pilot hospital | All of V-1–V-7, NABL scope, pilot | Signed agreements | BLOCKED |
| F-3 | Consent-withdrawal recording policy: R-a (refuse) or R-b (blocked draft) | DPDP G-1 configuration | Recorded decision; `CLINICAL_WITHDRAWAL_RECORDING_POLICY` set | BLOCKED |
| F-4 | Named grievance / data protection contact and response SLAs | DPDP G-5 operation (the tracking is built) | Published contact; SLA ≤ 90 days | BLOCKED |
| F-5 | Hosting region and provider | DPDP s.16, deployment checklist | Contract; region recorded | BLOCKED |
| F-6 | Fate of the unified report module (PR #58): merge behind the render gate, or defer | U-5, U-6 | PR decision | BLOCKED |
| F-7 | QMS owner and scope (ISO 13485) | CDSCO licence route | Appointed QMS owner | BLOCKED |
| F-8 | Whether MFA is mandatory for every staff role | Security checklist | Recorded decision | BLOCKED |

## 2. Legal and privacy counsel

| ID | Question | Unblocks | Status |
|---|---|---|---|
| L-1 | Erasure vs retention: does NABL 112A retention ("necessary for compliance with any law", DPDP s.8(7)) override erasure for genomic files and reports? | Erasure act (G-4); retention purge | BLOCKED |
| L-2 | Age of a "minor" for retention, and whether the Fourth Schedule exemption covers clinical establishments | Retention for minors; G-10 | BLOCKED |
| L-3 | Consent notice text (Rule 3), itemised, in English and the regional languages | G-6 (engineering stores the version) | BLOCKED |
| L-4 | Breach: who decides, who notifies the Board, the patient notice template | G-7 (engineering runbook in doc 10) | BLOCKED |
| L-5 | Processor contracts (hosting, software vendor) | G-9 | BLOCKED |
| L-6 | Whether the patient can withdraw consent directly (is the patient the Data Principal who consented here?) | G-2 direct withdrawal | BLOCKED |
| L-7 | Whether indefinite audit-log retention is proportionate | G-8 | BLOCKED |
| L-8 | Cross-border transfer position for the chosen host | G-11 | BLOCKED |

## 3. Regulatory counsel and CDSCO

| ID | Question or act | Status |
|---|---|---|
| R-1 | Is GEPER an IVD (Class C, MDR 2017 First Schedule Part II 2(i)(b)(7)) or software for a device; who is the manufacturer? | BLOCKED on F-1 |
| R-2 | Is a test licence (MD-12) or performance evaluation (MD-24) needed for a supervised pilot? | BLOCKED on F-1 |
| R-3 | Manufacturing licence route (MD-7/MD-9) and QMS audit | BLOCKED on F-1, F-7 |
| R-4 | Classification query to CDSCO, if counsel advises | NOT STARTED |

## 4. Laboratory partner

| ID | Deliverable | Uses | Status |
|---|---|---|---|
| B-1 | Acceptance criteria for V-1, V-2, V-3, V-4, V-6, signed by the laboratory director | `scripts/validation/acceptance_criteria.template.json` (PR #63) | BLOCKED on F-2 |
| B-2 | GIAB reference runs (HG001–HG007 as chosen) on the partner's wet lab | V-1 accuracy | BLOCKED on F-2 |
| B-3 | Replicate runs (intra-run, inter-run, inter-operator) | V-2 precision | BLOCKED on F-2 |
| B-4 | Indian cohort with orthogonal confirmation | V-4 | BLOCKED on F-2 |
| B-5 | EQA scheme enrolment and results | V-5 | BLOCKED on F-2 |
| B-6 | Post-installation verification and half-yearly LIS verification (NABL 112A §6(k)) | Doc 09 checklist | BLOCKED on F-2 |
| B-7 | SOPs, incidental-findings policy, raw data (FASTQ/BAM) retention ≥ 5 years | NABL scope | BLOCKED on F-2 |
| B-8 | Case-level evidence (segregation, de novo, phase, case-control) entered and independently reviewed | PR #61 criteria | BLOCKED on F-2 |
| B-9 | ISO 15189 sub-clause citations checked against a licensed copy | Doc 05 | NOT STARTED |

## 5. Independent clinical geneticist

| ID | Deliverable | Status |
|---|---|---|
| C-1 | Review of the 28-criterion audit (doc 02), including the 9 lab-asserted criteria and the strength rules in PR #61 | NOT STARTED |
| C-2 | Blinded classification concordance (V-3) | BLOCKED on B-1 |
| C-3 | Patient-facing wording of reports | NOT STARTED |
| C-4 | Verification of the ClinGen SVI point tables (de novo, PM3) before any automatic strength modulation is allowed | NOT STARTED |

## 6. Data owners

| ID | Deliverable | Status |
|---|---|---|
| D-1 | DBT written permission for commercial clinical use of GenomeIndia frequencies | BLOCKED |
| D-2 | GenomeAsia 100K controlled-access application (EGA / NBDC), if wanted | NOT STARTED (founder to decide) |
| D-3 | SAGE terms of use | NOT STARTED (no terms found) |

## 7. Pilot hospital

| ID | Deliverable | Status |
|---|---|---|
| H-1 | IT onboarding: network, TLS certificate, reverse proxy, backup target, identity provider (if any) | BLOCKED on F-2 |
| H-2 | Data protection officer contact, DPDP notices displayed, processor list declared (`CLINICAL_DPDP_DECLARED_PROCESSORS`) | BLOCKED on F-2 |
| H-3 | Named users and roles (Orderer, Lab technician, Interpreter, Approver, Administrator, Auditor, Legal and Privacy) | BLOCKED on F-2 |
| H-4 | Incident contacts and the escalation path | BLOCKED on F-2 |
