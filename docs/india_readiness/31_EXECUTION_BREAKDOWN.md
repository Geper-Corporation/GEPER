# 31. Prioritised execution breakdown of the hospital readiness plan

Companion to `30_HOSPITAL_READINESS_PLAN.md`; updated 2026-12-10 to record the founder's ten decisions. Counsel's briefing pack is `32_COUNSEL_BRIEFING_PACK.md`.

**Nothing here is legal advice, and nothing here claims that GEPER is legally compliant, CDSCO-approved, licensed or clinically validated.** An acceptance criterion says what evidence closes a task; it never says "compliant". Where a criterion names an outside party's decision (counsel, CDSCO, an ethics committee, an accredited laboratory, hospital security), only that party's written output counts. No legal-entity name, provider, person, date, cost or approval is stated in this file because none has been supplied or verified; each is an open dependency.

Owner key: **FOUNDER** (you) · **ENG** (engineering, this project) · **PRIV** privacy and data-protection counsel · **REG** CDSCO and medical-device regulatory counsel · **LAB** the partner laboratory · **CLIN** an independent clinical geneticist · **ETHICS** an ethics committee · **HOSP-IT** hospital IT, security and DBA · **HOSP-DPO** hospital privacy lead · **HOSP-CLIN** hospital clinicians · **QM** the Quality Manager appointed under F10 · **GO** the GEPER Grievance Officer appointed under F7.

## Rules that keep engineering moving, and rules that do not move

1. **Build the mechanism now, switch it on when the decision arrives.** Anything a legal answer will only configure (a retention period, an accepted guardian-verification method, notice wording, a form's field list) is built as configuration that fails closed, with no value baked into code.
2. **Engineering tasks in section 3 have no external prerequisite.** Only the "activation" of some of them waits for someone else.
3. **Nothing weakens** a security, audit, consent, tenant-isolation or clinical sign-off requirement. Every report in the pilot stays signed by a named clinician.
4. **No task changes clinical interpretation logic.** Any task that would is stopped and brought to the founder with the clinician who must review it.
5. **No merge, no deployment, no real patient data** in any task without the founder's explicit approval.
6. **The four readiness tracks stay separate** (plan, section 0): engineering, legal and regulatory, clinical validation, supervised pilot. Approving a decision advances tasks; it does not close a track.

## 0. Founder-decision register

Recorded 2026-12-10 from the founder's instruction. "Approved" means the founder approved the direction. It does not mean any outside party has confirmed it.

| ID | Approved direction | Status | Confirmed by | Tasks |
|---|---|---|---|---|
| F1 | Existing Indian business entity **proposed** as legal manufacturer | Approved; **legally pending** | REG (suitability and responsibilities) | F1-T1 to F1-T3 |
| F2 | Engage privacy counsel and CDSCO or medical-device regulatory counsel (one firm with both, or two coordinated) | Approved; **not yet engaged** | Signed engagement letters | F2-T1, F2-T2 |
| F3 | Partner with an existing hospital and its genetic testing laboratory | Approved; **partner not yet named or agreed** | Signed agreements; laboratory's own accreditation documents | F3-T1 to F3-T3 |
| F4 | Hospital or laboratory as Data Fiduciary, GEPER as Data Processor, depending on who determines purposes and means | Approved; **legally pending** | PRIV per deployment; contracts | F4-T1 to F4-T3 |
| F5 | Patient data in an India-based cloud region; provider and architecture to be chosen | Approved; **provider and architecture open** | Founder, HOSP-IT; PRIV on cross-border | F5-T1 to F5-T3 |
| F6 | Managed key management, restricted access, rotation, audit logging; hospital and GEPER access separated | Approved; **subject to hospital IT and security review** | HOSP-IT | F6-T1, F6-T2 |
| F7 | Designated GEPER Grievance Officer, published contact, defined response process; hospital or laboratory keeps its own contact | Approved; **officer not yet appointed** | Founder (appointment); PRIV (what must be published and when) | F7-T1 to F7-T3 |
| F8 | On withdrawal: stop dependent processing, prevent new analysis, route for review, retain only where legally required with the reason documented | Approved; **exact rules legally pending** | PRIV; engineering tests | F8-T1, F8-T2 |
| F9 | MFA for every GEPER staff account, administrators and clinicians included; no routine password-only access | Approved; **to be verified in the pilot environment** | Evidence from HOSP-IT and QM | F9-T1 to F9-T3 |
| F10 | Designated Quality Manager (may be an existing team member) for SOPs, change control, incidents, corrective actions, release approvals, audit evidence | Approved; **person not named here** | Founder (appointment); REG on licence-route needs | F10-T1, F10-T2 |
| W1 | Repository housekeeping: merge or close PRs #73 and #75 and delete the redundant branch | Founder's own actions | Founder | none (this project merges nothing) |

## 1. Tasks that follow from the founder decisions

### F1: legal manufacturer (proposed)

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F1-T1 | Assemble the entity evidence set listed in `32_COUNSEL_BRIEFING_PACK.md` part A | FOUNDER | None | The documents, plus an index (title, issuer, date, held or not held) | Every line of part A is either supplied or marked "not held"; nothing is altered; the documents themselves are kept in a confidential store, not in this repository |
| F1-T2 | Counsel confirms the entity's suitability and responsibilities as manufacturer of device software, including whether the entity's constitution permits it and what the licence route requires of it | REG | F2-T1, F1-T1 | Written opinion | Opinion names the entity, the rule and form relied on, and any gap; until it exists every document says "proposed" |
| F1-T3 | Carry the proposal into the intended-use document and labels as a marked placeholder | ENG with FOUNDER | F1-T1 | Intended-use draft with "proposed legal manufacturer: [entity name, supplied by the founder]" | No entity name appears in the repository unless the founder supplies it; the text says "proposed" until F1-T2 is received |

### F2: counsel

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F2-T1 | Select and engage privacy counsel and medical-device regulatory counsel, as one firm with both specialists or two coordinated firms | FOUNDER | None | Signed engagement letters | Each letter names its scope by reference to the numbered questions in doc 32; if there are two firms, one coordinator on GEPER's side is named so that advice is not contradictory |
| F2-T2 | Send the briefing pack | ENG prepares, FOUNDER sends | F2-T1, founder review of doc 32 | Delivery record | Counsel acknowledges receipt of a named version of the pack; each question has an owner and a status in section 2 |

### F3: hospital and laboratory partner

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F3-T1 | Identify the hospital and its genetic testing laboratory and collect the laboratory's own accreditation documents | FOUNDER | None | Partner identity and the laboratory's accreditation certificate and scope as issued to it | Scope checked against the pilot's test list from the laboratory's own document (not from this repository); gaps listed |
| F3-T2 | Pilot and data-sharing agreements | FOUNDER with PRIV | F3-T1, F4-T1 | Signed agreements | Both parties sign; the agreements state the F4 roles and the pilot scope; no real patient data moves before they exist |
| F3-T3 | Name the hospital's privacy lead, IT and security contact, clinical lead and laboratory director | HOSP-DPO and LAB | F3-T2 | Contact register | Every role in section 4 and section 5 has a named person from the partner |

### F4: data roles

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F4-T1 | Confirm the fiduciary and processor allocation for the actual deployment against doc 23 | PRIV | F2-T1, F3-T1 | Written opinion | Opinion states who decides purposes and means for each activity, and records that GEPER is a fiduciary for its own staff-account data |
| F4-T2 | Data-processing agreement | PRIV | F4-T1 | Signed agreement | Covers the headings in doc 23 section 3, as drafted by counsel; engineering supplies facts only |
| F4-T3 | Build the processor-side records doc 23 lists as missing: instruction record, sub-processor list, controller-visible audit export | ENG | None for the build | Mechanisms with tests | Each is per-organisation (a second organisation sees none); export contains no data the fiduciary's own staff could not already read; tested on the production role |

### F5: India hosting

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F5-T1 | Select provider and architecture, using doc 16 as the comparison and a proof of concept for managed PostgreSQL, key management and disaster recovery in India | FOUNDER with HOSP-IT | F3-T1 | Written decision and architecture | Region named in the signed contract; both primary and recovery regions are in India; the founder and HOSP-IT have signed the architecture; cost comes from the provider's own quotation (none is stated here) |
| F5-T2 | Confirm the cross-border position and sub-processors | PRIV | F5-T1 | Written opinion | Opinion covers backups, logs, support tooling, container registries and any provider access to data |
| F5-T3 | Residency check in deployment configuration | ENG | None for the build | A test that fails if any patient-data path points outside an approved India allow-list | Test passes on the reference configuration and fails on a deliberately wrong one; the allow-list holds only values the founder approves |

### F6: key management

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F6-T1 | Key policy: managed key service, one key per data class, restricted administrator versus user access, rotation schedule, audit logging, separation of hospital and GEPER access | HOSP-IT with ENG | F5-T1 | Key policy and a rotation record | Hospital security signs the policy; one rotation is performed and recorded; the key audit log shows who used which key; no single GEPER account can both administer a key and use it unless the hospital's security review accepts that in writing |
| F6-T2 | Reconcile the existing two-custodian design for staff second-factor secrets with managed key management | ENG, HOSP-IT approves | F6-T1 | Design note | The note says whether the two shares map onto the managed service or are replaced, and keeps the readiness checks that refuse to start without a valid key; no code changes until HOSP-IT approves the note |

### F7: grievance

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F7-T1 | Appoint the GEPER Grievance Officer | FOUNDER | None | Appointment record (person's name is not in this repository unless the founder wants it) | A named person or office exists and has accepted the role |
| F7-T2 | Publish the contact channel and the response process; counsel confirms what a processor must publish and the response targets | GO, PRIV | F7-T1 | Published contact and a written process | A test message to the channel is received and logged; the process maps each request kind to the existing request ledger; the grievance cap of 90 days is respected and other targets are those counsel approves |
| F7-T3 | The hospital or laboratory's own contact is held per organisation and shown to patients next to GEPER's | ENG with HOSP-DPO | F3-T3 | Configuration field and display, if missing | A patient screen shows the organisation's own contact; changing it is audited |

### F8: consent withdrawal

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F8-T1 | Counsel confirms erasure, retention and in-flight processing rules after withdrawal | PRIV | F2-T1 | Written rules with their basis | Each rule maps to a test case in F8-T2; the retention reason for each record type is stated |
| F8-T2 | Gap matrix and tests: for each of the four elements (stop dependent processing; prevent new analysis; route the case for review; retain only where required, with the reason recorded), say what the code does today, then add what is missing behind configuration | ENG | None for the matrix; F8-T1 for activation | Matrix in the docs and tests | Today the code has two configured behaviours for a result that finishes after a withdrawal (record it as a blocked draft by default, or refuse), and order creation requires a valid consent; the matrix verifies this, finds the gaps and each element ends with a passing test or a recorded open gap; nothing is erased before F8-T1 |

### F9: second factor

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F9-T1 | Confirm the scope: hospital staff accounts in the product (administrators, clinicians and every other role) and GEPER's own operator, engineering, source-hosting, CI, cloud-console and email accounts | FOUNDER | None | Written scope | List of system names the scope covers; exceptions (for example non-interactive system accounts) named with a reason |
| F9-T2 | Show the product policy holds in a pilot-like environment | ENG with HOSP-IT | F5-T1 for the real environment; scratch environment now | Test and a short evidence record | A staff account with no enrolled factor cannot open a session and a session for such an account is refused on its next request; the evidence is run on the production database roles; the test suite's own switch that turns the policy off for unrelated tests is not used |
| F9-T3 | Collect evidence for GEPER's own accounts | QM with FOUNDER | F9-T1, F10-T1 | Exported account list with MFA status | Zero exceptions, or each exception approved in writing with an end date; reviewed at each release |

### F10: quality management

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| F10-T1 | Appoint the Quality Manager | FOUNDER | None | Appointment record | The role holder and a named deputy exist; responsibilities listed exactly as in the F10 decision |
| F10-T2 | Minimum quality records: SOP index, change control, incident and corrective-action log, release-approval checklist, audit-evidence store | QM, with ENG templates (E13) | F10-T1 | The records, approved and version-controlled | The next release has a completed release-approval record linking its CI results and test counts; change control covers any migration; REG confirms the set against the licence route's quality-system requirements once F1-T2 exists |

## 2. Counsel questions

Each is a written question; the deliverable is counsel's written answer, which then drives a configuration or text. Engineering does not interpret the answers. The questions are packaged in `32_COUNSEL_BRIEFING_PACK.md`.

| ID | Question | Owner | Prerequisite | Deliverable | Acceptance criteria | Feeds |
|---|---|---|---|---|---|---|
| L1 | Does the clinical-establishment exemption in the Fourth Schedule apply to GEPER's processing, for adults and for minors, and how far? | PRIV | F2-T1 | Written opinion | Opinion names the provisions relied on and the processing it covers | L3, E4, E5 |
| L2 | Age of majority and guardian rules for each kind of act (consent, requests, portal login) | PRIV | F2-T1 | Written opinion | Opinion gives the age and the evidence a guardian must show | E11 |
| L3 | Which guardian-verification methods are legally sufficient (the software ships with none accepted) | PRIV | L1, L2 | A list of method codes with a description | Approved in writing; entered as organisation policy with the approval reference | E11 activation, H8 |
| L4 | Erasure against retention: does the accreditation or another law oblige retention of genomic files and reports, and for how long, per record type | PRIV | F2-T1 | Retention schedule | Schedule with the legal basis per row | E5 activation, F8-T1 |
| L5 | Withdrawal and erasure semantics: work in flight, derived reports and backups | PRIV | L4 | Written rules | Approved; each maps to a test case | E6, F8-T1 |
| L6 | Request periods by kind (access, correction, erasure, withdrawal, nomination, grievance) | PRIV | F2-T1 | Period per kind with its basis | Approved table; entered as a new period version with the basis recorded | F7-T2, E11 |
| L7 | Roles in the data flow, data-processing agreements, cross-border and sub-processor position | PRIV | F3-T1 | Agreement templates and opinion | Templates reviewed; signed copies filed | F4-T1, F4-T2, F5-T2 |
| L8 | Is GEPER's software a medical device, in which class, who must hold any licence, and is a test licence or performance-evaluation permission needed for the pilot | REG | F1-T1 | Written opinion and route | Names the rule, form and authority for each step; recorded in doc 27 as "counsel opinion" with its date | P2, P3, F10-T2 |
| L9 | Consent and privacy notice text, itemised, in English and the pilot site's regional languages | PRIV | L1, F3-T1 | Approved text per language, with version ids | Each version approved in writing; loaded as a new notice version | E4, E12 |
| L10 | Breach: who decides reportability, who files with CERT-In and the Board, patient-notice text, the official CERT-In form's field list | PRIV with HOSP-DPO | F3-T1 | Roles, template texts, field list | Roles named; field list matches the official form; drill H10 uses them | E7, H10 |
| L11 | Other laws to confirm or rule out (state clinical-establishment rules, IT Act transition, clinician conduct rules, any prenatal-testing restriction, telemedicine, ABDM) | PRIV, REG | F2-T1 | A checked list: applies, does not apply, conditions | Each item marked with counsel's answer | scope of everything |
| L12 | Is the proposed entity suitable and what are its responsibilities as legal manufacturer (objects, premises, technical staff, quality system, authorised signatory) | REG | F1-T1 | Written opinion | See F1-T2 | F1-T2 |
| L13 | What must a processor publish and do about grievances, and how do its duties sit beside the fiduciary's | PRIV | F4-T1 | Written opinion | States the minimum a processor must publish and the response targets | F7-T2 |
| L14 | Managed cloud key custody: is provider access to keys acceptable for health data, and what must the contract say | PRIV with HOSP-IT | F5-T1 | Written opinion | Opinion states the conditions; HOSP-IT's key policy meets them | F6-T1 |

## 3. Engineering tasks that can start immediately

All owned by ENG. Dependencies are only the ones named. Each lands as a small pull request with tests, kept as a draft until the founder approves.

| ID | Task | Prerequisite | Deliverable | Acceptance criteria | Activation waits for |
|---|---|---|---|---|---|
| E1 | Bound-role end-to-end test of the patient-portal request timelines as `clinical_web` with a real patient session | None | New test module | Passes in CI on the production role; a patient sees only their own requests; a second organisation and a second patient see none; no 5xx | Nothing |
| E2 | Retention flake: capture evidence when it recurs (test log retained on failure, seed and order recorded) without changing the test | None | CI artefact of the failing output; cause stated | Either the cause is identified and fixed with a test that fails first, or the report says "not reproduced" with the number of clean runs | Nothing |
| E3 | Verify the sharded clinical CI on master: every test in exactly one shard, per-shard time has margin | None (the sharded workflow is on master) | Recorded run times for three consecutive runs | The shard-plan check is green; the slowest shard finishes in under 75% of its timeout | Nothing |
| E4 | Staff and patient screens for guardian consent, request timelines and the breach ledger | None for the build | Front-end routes and tests; text read from versioned notice and configuration | Every action reachable over the existing API; accessibility check run; no personal data in URLs or logs; text replaceable without a code change | L9 text |
| E5 | Operable retention purge: scheduled, authorised, audited, default OFF | None for the build | Job, policy table use, dry-run mode, audit entries | Dry run lists what would be removed and removes nothing; a real run needs a recorded authorisation; legal-hold records are skipped; a test proves a run cannot touch another organisation | L4 schedule |
| E6 | Patient-performed consent withdrawal supporting the configured policy options, aligned with F8-T2 | None for the build | Portal route, DAO method, tests | Withdrawal recorded and audited; both configured behaviours tested; default is the stricter one | F8-T1 |
| E7 | CERT-In and Board report content as a mapping layer loaded from configuration | None for the build | Mapping loader, validation, tests | A missing mandatory field blocks "approved"; the field list is data, not code | L10 field list |
| E8 | Technical dossier skeleton: requirements-to-test traceability, hazard log, software description, change history | None (uses "proposed manufacturer" placeholders, F1-T3) | Traceability table generated from tests; hazard log draft | Every requirement row links to at least one test id; hazard log labelled "draft for regulatory review"; no clinical claim | REG review |
| E9 | Deployment templates for the hospital: reverse proxy, security headers, cookie settings, a probe command, restore-drill script | None | Templates plus documentation; proxy tests run in CI where nginx exists | The probe passes on the template in a local stand-in; nginx-dependent tests run in CI | H1 uses them |
| E10 | DBA runbook for migrations 0029 to 0031 with a rollback rehearsal record on a scratch database | None | Runbook; rehearsal log | Forward migration and rollback each run on a scratch database; row counts and checksums reported before and after | H7 |
| E11 | Guardian-verification methods and request periods: confirm the configuration path takes a recorded approval reference and writes it to the audit | None | Small change if missing, plus tests | A policy change without an approval reference is refused; the audit holds the reference | L3, L6 values |
| E12 | Notice versions per language: confirm the model stores language and version per consent and per notice; add if missing | None | Test or small change | A consent records the exact notice version and language shown; an older version stays readable | L9 text |
| E13 | Quality-record templates for the Quality Manager: SOP index, change-control log, incident and corrective-action log, release-approval checklist | None | Templates in the docs | Each template has an owner field, a version and an approval line; none claims a standard is met | F10-T2 adoption |
| E14 | Processor-side records (F4-T3), residency check (F5-T3), key-design note (F6-T2), withdrawal gap matrix (F8-T2), MFA evidence test (F9-T2) | As each task states | As each task states | As each task states | As each task states |
| E15 | Housekeeping from this work: list the stale tasks and the branches for the founder | None | Short list | Nothing deleted without the founder's approval | W1 |

## 4. Tasks requiring a hospital or laboratory partner

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| P1 | Pilot protocol: scope, sample types, who signs reports, escalation | LAB, HOSP-CLIN, CLIN with FOUNDER | F3-T2, F1-T3 | Signed protocol | Every report in the pilot is signed by a named clinician; scope matches the intended-use document |
| P2 | Validation acceptance criteria written before any run (the framework ships with none) | CLIN, LAB | L8, F1-T3 | Criteria file committed and dated | Committed before the first run (the commit date proves it); signed by CLIN |
| P3 | Validation runs: accuracy against reference material, precision, negatives, installation check | LAB with ENG support | P2 | Result records from the framework | Every criterion met, or the miss recorded and escalated; raw outputs archived |
| P4 | Blinded concordance review of results | CLIN (independent) | P3 | Signed review | Reviewer was not involved in building the rules; discordances listed with a decision each |
| P5 | Review of the ACMG rule audit and case-evidence rules | CLIN | None | Signed review | Each finding closed with a fix or a recorded rationale |
| P6 | Ethics approval for any use of patient samples or data in validation | ETHICS | P1 | Approval letter | Letter on file before any real data is used |
| P7 | Laboratory quality procedures and incidental-findings policy | LAB | F3-T2 | SOP set | SOPs approved by the laboratory's quality owner; ISO 15189 clause citations checked against a licensed copy |
| P8 | Quality-management system and risk file, if REG says a licence is needed | QM, REG | L8, F10-T2 | QMS records | Accepted by the licensing route REG named |
| P9 | Clinician acceptance test of reports and the sign-off flow with synthetic cases | HOSP-CLIN | P1 | Signed test record | Defects found are fixed or accepted in writing |

## 5. Production tasks requiring hospital IT

None is done. None is claimed.

| ID | Task | Owner | Prerequisite | Deliverable | Acceptance criteria |
|---|---|---|---|---|---|
| H1 | HTTPS and HSTS at the reverse proxy | HOSP-IT with ENG templates (E9) | F5-T1, E9 | Live endpoint | The probe passes against the real endpoint; certificate chain and renewal recorded |
| H2 | Encryption at rest for database and backups | HOSP-IT | F5-T1 | Configuration record | Evidence from the platform that volumes and backups are encrypted |
| H3 | Automated encrypted backups and a restore drill | HOSP-IT with ENG script | H2 | Drill report | A restore into a clean database reproduces row counts and digests; time to restore recorded |
| H4 | Key custody and rotation per the F6 key policy | HOSP-IT | F6-T1 | Key register | Named custodians; one rotation tested |
| H5 | Monitoring, alerting and log retention to the legal period | HOSP-IT | F5-T1, L10 | Dashboards and alert rules | A test alert reaches a named person; logs retained for the period PRIV states |
| H6 | Host and image vulnerability scanning, then an external penetration test | HOSP-IT, external tester | H1 | Scan and test reports | No unresolved critical or high finding, or each has a signed acceptance |
| H7 | DBA review and run of migrations 0029 to 0031 | HOSP-IT DBA | E10 | Signed run record | The rehearsed steps run in order; checksums match; rollback ready |
| H8 | Organisation setup: policies, notice versions, guardian methods, request periods, grievance contacts (GEPER's and the organisation's own) | HOSP-DPO with ENG | L3, L6, L9, F7-T2 | Configuration record with approval references | Each value traces to counsel's written answer; the audit shows who set it |
| H9 | Staff accounts, roles and second-factor enrolment | HOSP-IT | F9-T2 | Role register | Every user has the least role needed and an enrolled factor; no exceptions without written approval |
| H10 | Incident-response roles and a breach drill using the runbook | HOSP-DPO, HOSP-IT, ENG | L10, H5 | Drill record | Timeline against the CERT-In 6-hour clock recorded; gaps become tasks |

## Dependencies and the critical path

```
F1-T1 ─► F1-T2 (REG) ─► L8 ─► P2 ─► P3 ─► P4
F2-T1 ─► L1,L2,L4,L6,L7,L11,L12,L13,L14 ─► L3,L5,L9 ─► (E4,E5,E6,E11 activation) ─► H8
F3-T1 ─► F3-T2 ─► P1 ─► P6                F4-T1 ─► F4-T2
F5-T1 ─► F6-T1 ─► H1..H5 ─► H6            F5-T2, L14 ─► F6-T1
E9 ─► H1    E10 ─► H7    L10 ─► E7, H10    F9-T2 ─► H9    F10-T1 ─► F10-T2 ─► P8
```

**Critical path:** F1-T1 and F2-T1 (both are in the founder's hands), then counsel's answers, then the validation chain P2 to P4, in parallel with F3 to F5 to the H-series. Engineering (section 3) is off the critical path except for the activation of E4 to E7 and E11, so it runs now.

**Gates** (`30_HOSPITAL_READINESS_PLAN.md` section 8) are unchanged. **G0 is not passed today**: the directions are approved, but counsel is not engaged, the manufacturer entity is not confirmed and no agreement is signed.

## What this breakdown does not do

It does not decide any legal question, choose a guardian-verification method, retention period or provider, name a person, send any notice, treat green CI as clinical or regulatory approval, or merge or deploy anything. Dates and costs are not estimated because none has been checked with counsel, a regulator, a laboratory, a hospital or a provider.
