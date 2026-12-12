# GEPER: plan to get ready for an Indian hospital (draft, updated 2026-12-10)

**Read this first.** No software, test run or document can make GEPER "follow all law". Compliance is a legal conclusion that counsel, the hospital and the regulators reach, and parts of it are decided by bodies outside this project (CDSCO, NABL, the Data Protection Board). This plan is the shortest honest route to a **supervised pilot in one hospital laboratory**, then a commercial launch, with each step marked as engineering work or as a decision someone else must make. It builds on `docs/india_readiness/11_EXECUTION_PLAN.md`, `12_EXTERNAL_DEPENDENCY_TRACKER.md`, `13_DEPLOYMENT_READINESS_CHECKLIST.md` and `18_REGULATORY_APPLICABILITY_MATRIX.md`, and on the verified state in `GEPER_INDIA_ENGINEERING_ACCEPTANCE.md`. Nothing below is legal advice, and no date or fee here has been checked with a lawyer or a regulator.

**Update 2026-12-10: ten founder decisions (F1 to F10) are recorded in section 3 as founder-approved direction.** Every one of them is still subject to confirmation by counsel, the hospital or laboratory, or hospital security, as stated in its row. **Making these decisions does not make GEPER compliant, CDSCO-approved, clinically validated or ready for deployment.** No legal entity name, provider, person, date, cost or approval is stated anywhere in this plan because none has been supplied or verified; each appears as an explicit open dependency.

## 0. Four separate readiness tracks (kept separate on purpose)

| Track | What closes it | Closed today? |
|---|---|---|
| Engineering readiness | Tests and CI on the production roles, runbooks and templates the hospital can run | **Partly** (sections 1 and 7; see `GEPER_INDIA_ENGINEERING_ACCEPTANCE.md`). Not complete: open items listed there |
| Legal and regulatory readiness | Written opinions from counsel and any permission or licence from CDSCO | **No.** Nothing has been obtained |
| Clinical validation | Pre-set acceptance criteria met on real reference material, with independent review | **No.** Not started; outside engineering |
| Supervised hospital pilot readiness | The other three tracks closed for the pilot's scope, plus the hospital's production controls and sign-offs | **No** |

A decision in section 3 moves a task forward in one track. It never closes a different track.

## 1. Where things stand (verified)

Engineering done and tested on master `e5afaf4`, with CI green: audit coverage, breach-impact identification, guardian consent for minors, per-kind request deadlines, a breach-reporting ledger (records what people did; never sends anything), role-bound end-to-end tests of the guardian and breach flows (PR #73, in review).

Not done, and not doable by engineering alone: everything in sections 3 to 6.

## 2. The laws and standards to put in front of counsel (confirm each; do not rely on this list)

| Area | What the repository's own matrix (doc 18) says | Who decides |
|---|---|---|
| Personal data: DPDP Act 2023 and DPDP Rules 2025 | Rules 3, 5 to 16, 22, 23 commence **13 May 2027**; Rule 4 (consent managers) is already in force; Rule 14(3) caps a grievance response at 90 days; Fourth Schedule may exempt clinical establishments (counsel must confirm how far) | Indian privacy counsel |
| Security incidents: CERT-In Directions (28 Apr 2022) | 6-hour reporting applies now; 180-day log retention in India | Counsel + hospital CISO |
| Medical-device regulation: Medical Devices Rules 2017, CDSCO software guidance (2026) | Genetic-testing IVD software is likely a regulated device; class, legal manufacturer and whether a test licence or performance-evaluation permission is needed all depend on the **intended-use statement** | Regulatory counsel, then CDSCO |
| Laboratory quality: NABL / ISO 15189 | Needed for the partner lab, not for GEPER itself | NABL-accredited lab partner |
| Research and genetic data ethics: ICMR National Ethical Guidelines 2017 | Applies to any validation using patient samples | Ethics committee |
| To raise with counsel because this plan cannot verify them | IT Act and the older SPDI Rules during the transition; state clinical-establishment rules; professional-conduct rules for clinicians; any prenatal-testing restrictions if the product could be used that way; telemedicine rules if reports are delivered remotely; ABDM (voluntary) | Counsel |

## 3. Founder-decision register (approved direction, not legal conclusions)

"Approved direction" is what the founder decided. "Still to be confirmed" is what must happen before the direction can be relied on. The task list for each is in `31_EXECUTION_BREAKDOWN.md`; the counsel pack is `32_COUNSEL_BRIEFING_PACK.md`.

| ID | Approved direction | Status | Still to be confirmed, and by whom | Open dependencies (not invented here) |
|---|---|---|---|---|
| F1 | The founder's existing Indian business entity is **proposed** as legal manufacturer | Direction approved; **legally pending** | Regulatory counsel confirms the entity's suitability and responsibilities; nobody should treat manufacturer status as confirmed before then | Entity's legal name, type and documents (to come from the founder; see doc 32 part A) |
| F2 | Engage both privacy or data-protection counsel and CDSCO or medical-device regulatory counsel (one firm with both specialists, or two coordinated firms) | Direction approved; engagement **not yet made** | Signed engagement letters; scope covering the doc 32 questions | Choice of firm or firms, scope, budget |
| F3 | Partner with an existing hospital and its genetic testing laboratory | Direction approved; partner **not yet named or agreed** | Signed pilot and data-sharing agreements; the laboratory's accreditation scope checked from its own documents | Identity of hospital and laboratory; their agreement |
| F4 | Proposed roles: hospital or laboratory is Data Fiduciary, GEPER is Data Processor, depending on who actually decides purposes and means | Direction approved; **legally pending** | Privacy counsel confirms per deployment; data-processing agreements | Counsel's opinion; contract text. GEPER stays a fiduciary for its own staff-account data (doc 23) |
| F5 | Patient data hosted in an India-based cloud region | Direction approved; provider and architecture **not selected** | Founder selects and approves; hospital IT reviews; counsel confirms the cross-border position | Provider, region, architecture, cost (doc 16 compares options without prices) |
| F6 | Managed key management with restricted access, key rotation and audit logging; hospital and GEPER access separated appropriately | Direction approved; subject to **hospital IT and security review** | Hospital security reviews the key design; how this meets or replaces the existing two-custodian key design for staff second-factor secrets is an open design question | Hosting choice (F5); hospital security requirements |
| F7 | A designated GEPER Grievance Officer with a published contact channel and a defined response process; the hospital or laboratory keeps its own contact for what it controls | Direction approved; officer **not yet appointed** | Appointment by the founder; counsel confirms what a processor must publish and the response targets | Person appointed, contact channel, response targets |
| F8 | On consent withdrawal: stop processing that relied on it, prevent new analysis, route the case for review, and retain records only where legally required, with the reason documented | Direction approved; exact rules **legally pending** | Counsel confirms erasure, retention and in-flight rules; engineering checks which parts already exist and tests the rest | Counsel's retention schedule; the current default and optional behaviours are described in doc 31 task F8-T2 |
| F9 | MFA for every GEPER staff account, administrators and clinicians included; no routine password-only access | Direction approved; code-level policy exists and must be **verified in the pilot environment** | Scope confirmed (product staff accounts, and GEPER's own operator and engineering accounts); evidence collected | List of GEPER's own systems and accounts |
| F10 | A designated Quality Manager accountable for SOPs, change control, incident tracking, corrective actions, release approvals and audit evidence; may initially be an existing team member | Direction approved; person **not named here** | Appointment by the founder; regulatory counsel confirms what a licence route requires | Person appointed; scope against the medical-device quality-system requirements |

The earlier open decisions on the consent-withdrawal policy, mandatory second factor, grievance contact and quality owner (F-3, F-4, F-7, F-8 in `12_EXTERNAL_DEPENDENCY_TRACKER.md`) are answered in direction by F8, F7, F10 and F9 above, and stay open until their confirmations arrive.

## 4. Legal and privacy counsel work (starts now; the 13 May 2027 date is about five months away)

1. The consent and privacy notice, itemised, in English and the regional languages of the pilot site (engineering already stores the notice version on each consent).
2. Whether the Fourth Schedule exemption covers the hospital's minor and adult patients, and how far.
3. What counts as verifiable guardian consent for a minor, so the organisation can fill in the accepted-methods list (the software ships with none, on purpose).
4. Erasure versus retention for genomic files and reports (NABL retention against DPDP erasure), and the retention periods to configure.
5. Breach: who decides that an event is reportable, who files with CERT-In and the Board, the patient notice text and the official CERT-In form fields (the software has a minimal set only).
6. Data-processing agreements and the cross-border position (data stays in India unless counsel says otherwise).

## 5. Regulatory and clinical validation (owners: regulatory counsel, lab partner, independent clinical geneticist; external clinical validation is outside engineering)

1. Regulatory opinion on class and licence route; decide whether a test licence (Form MD-12) is needed for the pilot.
2. Set acceptance criteria **before** testing (the framework deliberately ships with them empty), then run the validation set with the lab partner: accuracy against reference material, precision, negatives, installation verification, and a blinded concordance review by an independent geneticist.
3. Independent clinical review of the ACMG rule audit and the case-evidence rules.
4. Ethics-committee approval for any use of patient samples.
5. A quality-management owner and a risk file if a licence is needed.

## 6. Production readiness (owner: hospital IT with engineering; none of this is done or claimed)

HTTPS and HSTS at the reverse proxy; encryption at rest; automated encrypted backups with a restore drill (tested locally, not in production); monitoring and alerting; log retention to the legal period; image and host vulnerability scanning; an external penetration test; key custody; a database administrator's review of migrations 0029 to 0031 before they run; named incident-response roles and a drill using the breach runbook. Use `docs/india_readiness/13_DEPLOYMENT_READINESS_CHECKLIST.md` and `28_SECURITY_READINESS.md`.

## 7. Engineering work I can do now, without waiting for the decisions above

1. Close the remaining test gaps: a role-bound end-to-end test of the patient-portal request timelines; investigate the flaky retention test further.
2. Raise the clinical CI job's 60-minute ceiling (it is within 5 to 8 minutes of timing out) after your approval.
3. Make the retention purge operable (scheduled, audited, authorised) once counsel fixes the periods; patient-performed consent withdrawal once the policy is chosen.
4. Staff and patient front-end screens for the guardian, request-timeline and breach features (the API exists; no UI does).
5. Map the CERT-In report content to the official form once counsel confirms the fields.
6. Wire the GenomeIndia frequencies once DBT grants permission.
7. Prepare the technical dossier from the repository (design, risk and traceability records) that the regulatory route will ask for.
8. Processor-side records the F4 direction needs and doc 23 lists as missing: a record of the fiduciary's instructions, a sub-processor list, and a controller-visible export of the audit log.
9. A data-residency check for deployment configuration (F5): a test that fails if patient-data paths point outside an approved India allow-list.
10. A design note on how the existing two-custodian second-factor key design relates to managed key management (F6); no code change until the hospital's security reviewers approve it.
11. A gap matrix and tests for the four elements of the F8 withdrawal direction against what the code already does, with any missing part built behind configuration.
12. Evidence that the mandatory-MFA policy holds in a pilot-like environment (F9), and a checklist of GEPER's own systems that need it.
13. Templates for the quality records a Quality Manager (F10) will own: SOP index, change-control log, incident and corrective-action log, release-approval checklist.

The numbered task list with owners, prerequisites, deliverables and acceptance criteria is `31_EXECUTION_BREAKDOWN.md`.

## 8. Sequence and gates

| Gate | Condition to pass | What it unlocks |
|---|---|---|
| G0 | Counsel engaged (F2); the legal manufacturer entity confirmed in writing by regulatory counsel (F1); laboratory and hospital agreements signed (F3) | Sections 4 and 5 can be scoped; contracts can be finalised. **Not passed today**: the directions are approved but none of these documents exists yet |
| G1 | Counsel's answers in section 4 recorded; hosting chosen; notice published | Engineering configures retention, notice and guardian methods; staging deployment |
| G2 | Production checklist (section 6) passed on staging, including a restore drill and a breach drill | Dry-run with synthetic data in the hospital's environment |
| G3 | Regulatory route confirmed and any required permission granted; ethics approval; validation acceptance criteria signed | Supervised pilot with real patients, clinician sign-off on every report |
| G4 | Validation results reviewed by the independent geneticist and the lab's quality owner; pilot review | Decide on wider launch and any licence application |

DPDP Rule obligations start on **13 May 2027**: the notice, consent, breach and grievance processes should be live and rehearsed before then. CERT-In obligations apply today.

## 9. What I will not do

Claim that GEPER is compliant, certified, licensed or clinically validated; pick a consent-verification method or retention period for you; send any breach notice; deploy; or merge without your approval.
