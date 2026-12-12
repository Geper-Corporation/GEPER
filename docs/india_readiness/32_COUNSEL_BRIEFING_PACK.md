# 32. Counsel briefing pack (privacy, healthcare data and CDSCO)

Prepared 2026-12-10 for the founder to review **before** anything is sent. **This is a briefing, not a legal position.** It contains no legal conclusion, no statement that GEPER or any entity is compliant, licensed, CDSCO-approved or clinically validated, and no company name, because none has been supplied. Square brackets mark facts only the founder can supply. All documents named below are in this repository and use synthetic data only.

## Part A. Documents needed to establish the proposed legal manufacturer's identity and suitability (F1)

The founder proposes the **existing Indian business entity** as legal manufacturer. Regulatory counsel decides which of these are required for a manufacturing or licensing filing and in what form (the form chain and authorities are summarised in doc 18, rows 6 to 10, and doc 27). This list is what to **assemble and give to counsel**; it is not the statutory list, and counsel may add to it or remove from it.

| # | Document or fact | Why counsel will want it | Held? (founder to mark) |
|---|---|---|---|
| A1 | Legal name, entity type, registration number, date and place of incorporation or registration | Identity of the proposed manufacturer; every filing and contract names it | [ ] |
| A2 | Certificate of incorporation or registration, and the constitutional document (memorandum and articles, partnership deed, LLP agreement or equivalent), as amended | Shows what the entity is and whether its objects cover medical-device software | [ ] |
| A3 | Registered office and every place of business, with proof of the right to use them (ownership, lease or licence) | Licensing and inspection are tied to premises | [ ] |
| A4 | Tax and statutory registrations (PAN, GST and any others the entity holds) | Identity and good standing | [ ] |
| A5 | Directors, partners or office-bearers, and the person authorised to sign regulatory filings and contracts; the board resolution or equivalent authorising the filing and the device activity | Authority to bind the entity | [ ] |
| A6 | Ownership structure, including any foreign ownership or control | May change the regulatory and data-protection analysis | [ ] |
| A7 | Existing licences, registrations or certifications of any kind held by the entity, and any applications pending or refused | Regulatory history | [ ] |
| A8 | Declaration of any past regulatory action, litigation or investigation involving the entity or its principals | Suitability | [ ] |
| A9 | Organisation chart; the technical staff who would design, test and release the software, with their qualifications; the Quality Manager once appointed (F10) | The rules look at technical staff and responsibility for quality | [ ] |
| A10 | Quality-system documents the entity already has, if any | Shows how far the Fifth Schedule requirements (doc 27) are already met; today there is none in this repository | [ ] |
| A11 | **Proof the entity owns or holds the right to use GEPER's software**: assignment or licence from the authors and contributors, and the third-party model, data and package licences GEPER depends on | A manufacturer must be able to supply and support what it makes; third-party terms may limit use (see `MODEL_LICENCE_REVIEW_FOR_LEGAL.md` and the GI-DB licence gate in doc 01) | [ ] |
| A12 | Insurance (professional indemnity, product liability, cyber), if any | Contracts with hospitals and the laboratory | [ ] |
| A13 | Bank and financial standing the counsel asks for (counsel decides; not collected by engineering) | Counsel's own diligence | [ ] |
| A14 | Whether the entity will also be the **Data Processor** for hospitals (F4) and the fiduciary for its own staff-account data (doc 23); if a different entity would run the service, say so | Roles and contracts must name the right entity | [ ] |

Confidentiality: the documents themselves go to counsel directly, not into this repository. Only a dated index (title, issuer, date, held or not held) belongs here.

## Part B. The briefing

### B1. Context in one page (for counsel's first read)

GEPER is software that helps a clinical laboratory interpret genomic variants and produce reports signed by a named clinician. The proposed pilot is one hospital and its genetic testing laboratory in India, supervised, after validation. Engineering has built and tested, on synthetic data: tenant isolation by organisation; an append-only audit trail; consent with notice versions; guardian consent for minors with separate verification; tracked data-principal requests with per-kind periods; a breach ledger that **records** what people did and **sends nothing**; mandatory second factor for staff; encrypted backup and restore. The current verified state, with the CI evidence, is `GEPER_INDIA_ENGINEERING_ACCEPTANCE.md`. The plan and gates are docs 30 and 31. **None of this is a legal conclusion.**

### B2. Founder-approved directions counsel is asked to test (not facts)

F1 proposed manufacturer; F2 two kinds of counsel; F3 hospital plus its laboratory as partner; F4 hospital or laboratory as fiduciary and GEPER as processor; F5 India-hosted data; F6 managed key management; F7 a GEPER Grievance Officer and the organisation's own contact; F8 the withdrawal approach; F9 mandatory second factor for all staff accounts; F10 a Quality Manager. Each is explained in doc 30 section 3.

### B3. Questions, numbered as in doc 31 section 2

**Privacy and data-protection counsel (PRIV)**

| ID | Question | Where the repository states its current position |
|---|---|---|
| L1 | Does the clinical-establishment exemption (Fourth Schedule) apply, for adults and minors, and how far? | doc 18; doc 06 gap G-10; doc 20 |
| L2 | Age of majority and guardian rules by act | doc 26; `docs/CONSENT_DECISION_BRIEF.md` |
| L3 | Which guardian-verification methods are sufficient? (none is built in) | doc 26; doc 29 |
| L4 | Erasure against retention, per record type | doc 25; B5 register |
| L5 | Withdrawal and erasure semantics: work in flight, derived reports, backups | doc 25; doc 06 gap G-1 |
| L6 | Request periods by kind (grievance is capped at 90 days; the other defaults are engineering defaults, not statutory) | doc 06 gap G-5; doc 29 section 2 |
| L7 | Roles, data-processing agreements, cross-border and sub-processors | doc 23; doc 16 |
| L9 | Notice and consent text, itemised, in English and the pilot site's regional languages | doc 21 (draft) |
| L10 | Breach: reportability, who files with CERT-In and the Board, patient notice, the official form's fields | doc 10; doc 20; doc 22 |
| L13 | What a processor must publish and do about grievances | doc 23 section 1 |
| L14 | Managed cloud key custody and provider access | doc 16 section on key management |
| L11 | Other laws to confirm or rule out | doc 18 section 1 and the plan, section 2 |

**CDSCO and medical-device regulatory counsel (REG)**

| ID | Question | Where the repository states its current position |
|---|---|---|
| L8 | Is the software a medical device; which class (working assumption in doc 27: Class C in vitro diagnostic software); who must hold any licence; is a test licence or a performance-evaluation permission needed for the pilot; what does "new in vitro diagnostic" mean here | docs 18 and 27; doc 04 (superseded where they differ) |
| L12 | Is the proposed entity suitable, and what are its responsibilities as legal manufacturer (part A) | doc 18 row 6 |
| L8a | What does the final CDSCO software guidance (reported as CDSCO/MD/GD/MDSW/01/2026) require? **The text was not retrievable from this environment; counsel should read it directly** | doc 27 header |
| L8b | Does decision-support software have any carve-out? **Not verified** | doc 18 row 5 |
| L8c | What quality-system and risk-management evidence will the route ask for, and in what order relative to the pilot | doc 27 section on quality management |

### B4. What counsel is **not** being asked to take on trust

The repository's legal summaries were read from primary text where doc 18 says so (DPDP Rules 2025, DPDP Act 2023, CERT-In Directions 2022, Medical Devices Rules 2017 from a mirror) and from secondary sources elsewhere, which doc 18 marks. Counsel should verify every citation independently. The CDSCO guidance and the gazette notification text could not be retrieved.

### B5. What the founder will provide on request

Entity facts (part A), the hospital's and laboratory's identities and their own documents, expected patient volumes, the hosting decision when made, and the names of the Grievance Officer and Quality Manager when appointed. Until then they stay open dependencies.

## Part C. Reuse of earlier GEPER legal and decision briefs

Several earlier briefs exist. **I could not tell which one you were thinking of, so I list them; please tell me which to treat as "the" earlier legal review brief.** None has been refreshed in this session; each predates the guardian, request-period and breach-ledger work (migrations 0029 to 0031) and some predate the DPDP Rules text read on 2026-12-08, so each needs a currency check before it goes to counsel.

| Document | Dated (as stated in the file) | Use |
|---|---|---|
| `docs/review/external_packages/CLINICAL_AND_LEGAL_PRIVACY_APPROVALS_PACKAGE.md` | 2026-12-03 | Closest to a legal review brief; decisions needed, options, owners and evidence; refresh before sending |
| `docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md` | 2026-11-29 | Object lock, retention, erasure against immutability, patient identifier, legal holds |
| `docs/review/CLINICAL_LEGAL_PRIVACY_APPROVAL_PACKAGES.md` | 2026-11-28 | Six decision packages; older |
| `docs/CONSENT_DECISION_BRIEF.md` | "as of commit 72e706d" | Consent decisions, all pending |
| `docs/review/MODEL_LICENCE_REVIEW_FOR_LEGAL.md` | 2026-11-29 | Third-party model, data and package licences; needed for A11 |
| `docs/review/FOUNDER_DECISION_BRIEFS_FINAL.md` | 2026-11-30 | Founder, DBA and assessor decisions; mostly engineering context |

## Part D. Document checklist for counsel

"Both" means privacy and regulatory counsel. Send only after the founder's review. Nothing here contains real patient data.

| # | Document (path) | For | Currency note |
|---|---|---|---|
| 1 | This pack (`docs/india_readiness/32_COUNSEL_BRIEFING_PACK.md`) and the plan and breakdown (docs 30, 31) | Both | Current |
| 2 | `GEPER_INDIA_ENGINEERING_ACCEPTANCE.md` | Both | Current at its date; states what is verified and what is not |
| 3 | `docs/india_readiness/18_REGULATORY_APPLICABILITY_MATRIX.md` | Both | Verified 2026-12-08; corrects docs 04 to 06 |
| 4 | `docs/india_readiness/27_CDSCO_MDSW_ASSESSMENT.md` (and doc 04 for history) | REG | Secondary sources for CDSCO; flagged inside |
| 5 | `docs/india_readiness/20_LEGAL_TIMELINE_AND_DEADLINES.md` | PRIV | Verified 2026-12-09 |
| 6 | `docs/india_readiness/06_DPDP_GAP_CLOSURE.md` | PRIV | Gap list; read together with doc 29 |
| 7 | `docs/india_readiness/21_PRIVACY_NOTICE_AND_CONSENT_TEMPLATES.md` | PRIV | Draft for counsel, not approved |
| 8 | `docs/india_readiness/23_FIDUCIARY_PROCESSOR_MODEL.md` | PRIV | Proposal |
| 9 | `docs/india_readiness/25_ERASURE_VS_RETENTION_ANALYSIS.md` | PRIV | Engineering analysis |
| 10 | `docs/india_readiness/26_MINORS_AND_GUARDIANS_VERIFICATION.md` | PRIV | **Out of date**: it says the workflow does not exist; it now does (doc 29). Send with doc 29 or refresh first |
| 11 | `docs/india_readiness/29_ENGINEERING_IMPLEMENTATION.md` | PRIV | What the software now does for guardians, periods and breaches |
| 12 | `docs/india_readiness/10_BREACH_RESPONSE_RUNBOOK.md` and `22_BREACH_SIMULATION_RECORD.md` | PRIV | Engineering runbook and drill record |
| 13 | `docs/india_readiness/16_INDIA_HOSTING_PLAN.md` | PRIV, REG | Provider comparison; no prices; no provider chosen |
| 14 | `docs/india_readiness/28_SECURITY_READINESS.md` and `docs/CLINICAL_DEPLOYMENT.md` | Both | What is and is not verified in security |
| 15 | `docs/india_readiness/12_EXTERNAL_DEPENDENCY_TRACKER.md` | Both | Who must act on what |
| 16 | The earlier briefs in part C | Both | Currency check first |
| 17 | The entity evidence set (part A) | REG, PRIV | From the founder; not in the repository |
| 18 | `docs/india_readiness/15_LAB_PARTNER_SHORTLIST.md` | Founder only until a partner is chosen | Desk research; no organisation was contacted |

## Part E. Independent engineering tasks that proceed while counsel works

These do not wait for any legal opinion. Their owners, deliverables and acceptance criteria are in doc 31 section 3. In priority order: **E1** portal bound-role test, **E3** verify the sharded CI, **E10** DBA runbook and rollback rehearsal, **E9** deployment templates, **E11** and **E12** configuration and notice-version checks, **E5** to **E7** mechanisms that fail closed, **E14** the F4, F5, F6, F8 and F9 engineering items, **E8** dossier skeleton and **E13** quality-record templates. Only the **activation** of E4 to E7 and E11 waits for counsel.

## Part F. What this pack does not do

It does not name the entity, appoint anyone, pick a provider, state any cost or date, or say that any step is complete. It does not ask counsel to bless the software; it asks counsel for opinions that the project can then check against its configuration and tests.
