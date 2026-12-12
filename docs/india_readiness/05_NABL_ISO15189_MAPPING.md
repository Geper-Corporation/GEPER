# 05. NABL 112A and ISO 15189:2022 mapped to GEPER workflows

**Status: GEPER is not accredited and cannot be. NABL accredits a laboratory, not software.** This maps the requirements an
accredited laboratory using GEPER must meet onto what GEPER's workflows provide, so the laboratory can see what it inherits and
what it must still do itself.

## 1. Sources and how each was verified

| Source | What was read | Verification |
|---|---|---|
| NABL 112A, *Specific Criteria for Accreditation of Medical Laboratories*, Issue 01, 18-Dec-2024 | Full PDF from nabl-india.org. SHA-256 `f3b8b530…2312992` | **Verified**: clause text quoted below is copied from it |
| ISO 15189:2022 clause titles | DIN-hosted contents preview | **Titles verified**; body text not read |
| ISO 15189:2022 sub-clause text (lettered items such as "7.4.1.6 i)") | Not available (paywalled) | **Unverified**: see the register in §4 |

Rule applied: a citation in GEPER may quote NABL 112A text that was read; it may name an ISO 15189 clause by its verified title;
it may not attribute specific sub-clause wording to ISO 15189 until someone with a licensed copy checks it.

## 2. Requirement-to-workflow map

| NABL 112A (verified text, abridged) | ISO 15189:2022 clause (* = clause number and title not yet checked against ISO text) | GEPER workflow | State | Laboratory must still |
|---|---|---|---|---|
| §6(j)(i): the report identifies the person(s) reviewing and authorising release | 7.4.1 Reporting of results (7.4.1.2 Result review and release) | Release requires an approver with a recorded qualification basis; approver and release events are audited | **Provided** | Maintain the authorisation list of who may release |
| §6(k): LIS functions verified after installation, half-yearly review on ≥ 10 sample types; audit trail | 7.6* Control of data and information management | Append-only audit log; per-request audit for patient and staff reads | **Partly provided**: no scripted verification checklist yet (doc 03 V-7) | Perform and sign the verifications |
| §6(l) Table 2: record retention | 8.4* Control of records | `clinical/retention.py`: VCF floor 5 years, 10 for minors, configurable per organisation; audit log never purged | **Provided**; the age of a "minor" is not yet ruled (the module refuses to guess) | Set its policy; Legal to rule on the minor age |
| §7.8.5(b)(iv): VCF retained ≥ 5 years (minors 5–10), raw data ≥ 5 years | 8.4* | VCF covered. **Raw data (FASTQ/BAM) is not held by the clinical platform** | **Partial** | Retain raw data in its own systems |
| §7.8.5(b): bioinformatics pipeline documented and versioned | 7.3* Examination processes | Pinned versions per run, run document hash bound to the report | **Provided** | Keep the pipeline under its own document control |
| §7.8.5(c)(i): report HGVS nomenclature, reference assembly; "ACMG guidelines should be utilized" | 7.4.1.6* Requirements for reports | HGVS and assembly on the report; ACMG per-criterion accounting, honestly bounded (audit 02) | **Partial**: 11 of 28 ACMG criteria cannot fire | Interpret the unevaluated criteria manually |
| §7.8.5(c)(ii): a policy on incidental/secondary findings | 7.4.1.6* | No incidental-findings policy engine | **Missing** | Write the policy; engineering can enforce a gene list once the lab sets one |
| §7.8.5(c)(iii): documented competence of the interpreter | 6.2* Personnel | Roles and qualification basis on users | **Partly provided** (records the basis, does not assess competence) | Assess and record competence |
| §7.8.5(d): validation with ≥ 20 specimens | 7.3.3 Validation of examination methods | Not done | **Missing**: doc 03 | Run and sign validation |
| Amendments to released reports | 7.4.1.8* (amended reports) | Amendment and retraction workflow, both audited | **Provided** | Notify the requester under its own SOP |
| Nonconforming work | 7.5 Nonconforming work | Exceptions, cancellation and blocked drafts are recorded | **Partly provided** | Run its NC process |
| Automated selection, review and release | 7.4.1.5 | GEPER never auto-releases | **Not used** (by design) | Nothing; keep human release |

## 3. Corrections made in this workstream

* The citation "ISO 15189 7.4.1.5 c)" (identifiability of the person authorising release) was wrong: 7.4.1.5 is *Automated
  selection, review, release and reporting*. It now reads "NABL 112A 6(j)(i) (ISO 15189:2022 Cl. 7.4.1)" in
  `clinical/admin_endpoints.py`, `clinical/data_access.py`, six test files and `GEPER_BACKEND_MASTER_REGISTER.md`.
* NABL 112A §6(l) Table 2 lists one retention period as "1 month" in a context where a longer period would be expected. It is
  quoted as printed; the laboratory should confirm with NABL before relying on it.

## 4. Citation register (ISO 15189 references in the repository)

Counts are from a repository-wide search at this commit.

| Citation as written | Uses | Status |
|---|---|---|
| ISO 15189:2022 Cl. 7.4.1 | 13 | Title verified |
| ISO 15189 7.5 (Nonconforming work) | 13 | Title verified |
| ISO 15189 7.4.1.8 / 7.4.1.8 b) (amendments) | 11 | **Unverified** (number, title and item) |
| ISO 15189:2022 clause 7.3.3 (incl. b), d)) | 9 | Title (Validation) verified; lettered items **unverified** |
| ISO 15189:2022 7.4.1.6 i) / j) | 6 | **Unverified** sub-items |
| ISO 15189 7.4.1.4 d) | 2 | **Unverified** |
| ISO 15189 7.4.1.7 | 2 | **Unverified** |
| ISO 15189:2022 clause 7.3.7.3 | 2 | **Unverified** |
| ISO 15189 7.5 d) | 2 | **Unverified** sub-item |
| ISO 15189 7.4.1.5 d) (rapid suspension) | 1 | Consistent with NABL's title for 7.4.1.5; sub-item **unverified** |
| ISO 15189 7.3.2, 6.8.2 | 1 each | Already marked `[UNVERIFIED-AGAINST-ISO-TEXT]` in the spec |
| ISO 15189 6.6, 5.2, 7.3.1 | 1 each | Titles verified |
| ISO 15189 7.4.1.5 c) | 0 (14 lines changed) | **Corrected** (above) |

**Action (laboratory partner or QA consultant with a licensed ISO 15189:2022 copy):** check every "unverified" row and either
confirm it or give the correct clause. Engineering will then update the code comments.
